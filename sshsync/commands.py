"""Command builders and connectivity checks for the sync backends."""

import base64
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .paths import PROJECT_ROOT
from .utils import (
    expand_path,
    normalize_remote_path,
    parse_device_id,
    require_job_value,
)

# Fallback rclone concurrency, used when the tree cannot be profiled (empty or
# unreadable source) or when no override is supplied.
DEFAULT_TRANSFERS = 8
DEFAULT_CHECKERS = 16

# Bounds for the dynamically computed values. The ceilings keep a pathological
# tree (huge, tiny-file) from spawning so many SFTP requests that OpenSSH's
# MaxSessions/MaxStartups or the local FD limit becomes the bottleneck.
MIN_TRANSFERS, MAX_TRANSFERS = 4, 16
MIN_CHECKERS, MAX_CHECKERS = 8, 32

# Round-trip time assumed when a server cannot be probed, so tuning still leans
# on file structure rather than collapsing to the minimum.
ASSUMED_LATENCY_MS = 20.0

# Robocopy copies with a single thread unless told otherwise. On large trees the
# scan dominates, and 16 threads cut the Projects job's listing pass from 6.9s to
# 0.8s. Beyond 16 there was no further gain. Incompatible with /IPG and /EFSRAW,
# neither of which this tool uses.
ROBOCOPY_THREADS = 16
ROBOCOPY_REMOVABLE_THREADS = 4

# Volatile paths excluded from every job on both backends. Keep these as plain
# names/globs: each builder renders them into its own syntax (rclone --exclude
# patterns, robocopy /XD and /XF), so the two cannot drift out of sync.
GLOBAL_EXCLUDED_DIRNAMES = (".vs", ".sync", "node_modules")
GLOBAL_EXCLUDED_FILENAMES = ("*.db-wal", "*.db-shm")

# The remote name written into every generated rclone config.
RCLONE_REMOTE = "syncremote"

SERVER_TRANSPORTS = ("sftp", "webdav")
DEFAULT_WEBDAV_PORT_RANGE = (18420, 18450)

# Loopback aliases, tried in order when a server is configured as "localhost",
# so a host that only listens on one address family still resolves.
LOOPBACK_ALIASES = ("localhost", "127.0.0.1", "::1")


def no_window_flags():
    """Return creation flags that keep child consoles hidden on Windows."""
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return subprocess.CREATE_NO_WINDOW
    return 0


_JOB_LOCK = threading.Lock()
_JOB_HANDLE = None


def _get_kill_on_close_job():
    """Return a Windows Job Object handle with KILL_ON_JOB_CLOSE, or None."""
    global _JOB_HANDLE
    if os.name != "nt":
        return None
    with _JOB_LOCK:
        if _JOB_HANDLE is not None:
            return _JOB_HANDLE
        try:
            import ctypes
            from ctypes import wintypes

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [("v", ctypes.c_uint64 * 6)]

            class _BASIC(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _EXTENDED(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BASIC),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            k32 = ctypes.windll.kernel32
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            job = k32.CreateJobObjectW(None, None)
            if not job:
                return None
            info = _EXTENDED()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                job, 9, ctypes.byref(info), ctypes.sizeof(info)
            )
            if not ok:
                k32.CloseHandle(job)
                return None
            _JOB_HANDLE = job
            return _JOB_HANDLE
        except Exception:
            return None


def assign_kill_on_close(process):
    """Bind a child Popen process to the process-wide kill-on-close Job Object."""
    handle = getattr(process, "_handle", None)
    if handle is None or os.name != "nt":
        return
    job = _get_kill_on_close_job()
    if not job:
        return
    try:
        import ctypes

        ctypes.windll.kernel32.AssignProcessToJobObject(job, int(handle))
    except Exception:
        pass


def merge_excludes(job):
    """Combine the global exclude lists with a job's own blacklists."""
    dirnames = list(GLOBAL_EXCLUDED_DIRNAMES)
    for dirname in job.get("blacklisted_dirnames") or []:
        name = str(dirname)
        if name and name not in dirnames:
            dirnames.append(name)

    filenames = list(GLOBAL_EXCLUDED_FILENAMES)
    for filename in job.get("blacklisted_filenames") or []:
        name = str(filename)
        if name and name not in filenames:
            filenames.append(name)

    return dirnames, filenames


def build_filters(job):
    """Render a job's excludes as rclone `--exclude` argument pairs."""
    dirnames, filenames = merge_excludes(job)

    patterns = []
    for dirname in dirnames:
        patterns.extend([f"{dirname}/**", f"**/{dirname}/**"])
    for filename in filenames:
        patterns.extend([filename, f"**/{filename}"])

    return [part for pattern in patterns for part in ("--exclude", pattern)]


def _resolve_executable(*names, fallback=None):
    """Find a backend executable on PATH, optionally falling back to a bundled copy."""
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    if fallback is not None and Path(fallback).is_file():
        return str(fallback)
    return None


def _ssh_candidate_hosts(host):
    """List hosts to try for an SSH check, preserving the configured value first."""
    host_value = str(host or "").strip()
    if not host_value:
        return []
    if host_value.lower() != "localhost":
        return [host_value]
    return list(LOOPBACK_ALIASES)


def check_server_ssh_access(server, timeout_seconds=4):
    """Probe a server over SSH, returning `(reachable, reason)`.

    Run before any job starts so an unplugged NAS skips its jobs cleanly rather
    than failing each one slowly through rclone's own retries.
    """
    server_name = str(server.get("name", "<unknown>"))
    host = str(server.get("host", "")).strip()
    user = str(server.get("user", "")).strip()
    key_file = expand_path(str(server.get("ssh_key_path", ""))).strip()
    port = str(server.get("port", 22)).strip()

    if not host:
        return False, f"Server '{server_name}' has empty host."
    if not user:
        return False, f"Server '{server_name}' has empty user."
    if not key_file:
        return False, f"Server '{server_name}' has empty ssh_key_path."
    if not Path(key_file).is_file():
        return False, f"Server '{server_name}' key file not found: {key_file}"

    ssh_exe = _resolve_executable("ssh", "ssh.exe")
    if not ssh_exe:
        return False, "OpenSSH client (ssh) not found on PATH."

    last_error = "SSH failed"
    for candidate_host in _ssh_candidate_hosts(host):
        command = [
            ssh_exe,
            f"-i{key_file}",
            f"-p{port}",
            "-oBatchMode=yes",
            "-oConnectTimeout=3",
            "-oStrictHostKeyChecking=accept-new",
            f"{user}@{candidate_host}",
            "exit",
        ]

        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                creationflags=no_window_flags(),
                check=False,
            )
        except subprocess.TimeoutExpired:
            last_error = "SSH check timed out"
            continue
        except OSError as exc:
            return False, f"Server '{server_name}' SSH check failed: {exc}"

        if completed.returncode == 0:
            return True, ""

        details = (completed.stderr or completed.stdout or "SSH failed").strip()
        last_error = " ".join(details.split())

    return False, f"Server '{server_name}' is not reachable via SSH: {last_error}"


def get_volume_ids(root_path):
    """Return `(serial_hex, guid)` for a Windows volume root like `'E:\\'`.

    `serial_hex` is 8 uppercase hex digits without a hyphen (e.g. `'A1B2C3D4'`),
    and `guid` is a lowercase UUID string without braces or `\\\\?\\Volume{...}\\`
    wrappers. Either or both may be `None` if unavailable or on non-Windows hosts.
    """
    if os.name != "nt":
        return None, None

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    serial = wintypes.DWORD(0)
    ok_info = kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(root_path),
        None,
        0,
        ctypes.byref(serial),
        None,
        None,
        None,
        0,
    )
    serial_hex = f"{serial.value:08X}" if ok_info else None

    guid_buf = ctypes.create_unicode_buffer(64)
    ok_guid = kernel32.GetVolumeNameForVolumeMountPointW(
        ctypes.c_wchar_p(root_path),
        guid_buf,
        len(guid_buf),
    )
    parsed_guid = parse_device_id(guid_buf.value) if ok_guid else None
    guid = parsed_guid[1] if parsed_guid and parsed_guid[0] == "guid" else None

    return serial_hex, guid


def iter_mounted_drive_roots():
    """Yield mounted Windows drive roots like `'C:\\'`, `'G:\\'`."""
    if os.name != "nt":
        return []
    import ctypes

    mask = ctypes.WinDLL("kernel32", use_last_error=True).GetLogicalDrives()
    return [f"{chr(65 + i)}:\\" for i in range(26) if mask & (1 << i)]


def find_drive_for_device_id(device_id):
    """Return the mounted drive root (e.g. `'G:\\'`) matching `device_id`, or `None`."""
    parsed = parse_device_id(device_id)
    if parsed is None:
        return None
    kind, expected = parsed

    for root_path in iter_mounted_drive_roots():
        serial_hex, guid = get_volume_ids(root_path)
        if kind == "serial" and serial_hex == expected:
            return root_path
        if kind == "guid" and guid == expected:
            return root_path
    return None


def resolve_device_destination(job):
    """Resolve a robocopy job's destination, retargeting drive letter if mounted."""
    destination = require_job_value(job, "destination", "robocopy")
    expanded = expand_path(destination)

    device_id = str(job.get("device_id") or "").strip()
    if not device_id:
        return expanded

    matched_root = find_drive_for_device_id(device_id)
    if not matched_root:
        return expanded

    drive, tail = os.path.splitdrive(expanded)
    if not drive or drive.startswith("\\\\"):
        return expanded

    matched_drive = matched_root.rstrip("\\/")
    return f"{matched_drive}{tail}"


def check_local_device_access(job):
    """Verify a robocopy job's `device_id` is currently mounted on a local drive.

    Returns `(allowed, reason)`. Jobs without `device_id` always pass.
    """
    raw_device_id = job.get("device_id")
    device_id = str(raw_device_id or "").strip()
    if not device_id:
        return True, ""

    job_name = str(job.get("name", "default"))
    if parse_device_id(device_id) is None:
        return False, f"Invalid device_id '{device_id}' for job '{job_name}'."

    destination = str(job.get("destination", "")).strip()
    expanded = os.path.abspath(os.path.expandvars(os.path.expanduser(destination)))
    drive, _ = os.path.splitdrive(expanded)
    if not drive or drive.startswith("\\\\"):
        return (
            False,
            f"Destination '{destination}' is not on a local drive letter; "
            f"cannot verify device_id '{device_id}'.",
        )

    matched_root = find_drive_for_device_id(device_id)
    if matched_root is None:
        return (
            False,
            f"No mounted drive matches device_id '{device_id}'.",
        )

    return True, ""


def measure_latency_ms(server, samples=3, timeout_seconds=2.0):
    """Estimate round-trip time to a server, or `None` if it cannot be reached.

    A TCP connect to the SSH port costs roughly one round trip (SYN/SYN-ACK),
    which is all we need as a topology signal: a LAN NAS answers in well under a
    millisecond, a WAN host in tens. We take the best of a few samples so a
    single scheduling hiccup does not inflate the reading.
    """
    host = str(server.get("host", "")).strip()
    if not host:
        return None
    try:
        port = int(str(server.get("port", 22)).strip() or 22)
    except ValueError:
        port = 22

    # A loopback host on a non-default port is an SSH tunnel endpoint; TCP
    # connect measures local loopback (<1 ms) rather than the remote host's RTT.
    if host.lower() in LOOPBACK_ALIASES and port != 22:
        return None

    for candidate_host in _ssh_candidate_hosts(host):
        best = None
        reached = False
        for _ in range(max(1, samples)):
            start = time.perf_counter()
            try:
                with socket.create_connection(
                    (candidate_host, port), timeout=timeout_seconds
                ):
                    pass
            except OSError:
                break
            reached = True
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            best = elapsed_ms if best is None else min(best, elapsed_ms)
        if reached:
            return best
    return None


def compute_rclone_concurrency(file_count, total_bytes, latency_ms=None):
    """Derive `(transfers, checkers)` from tree shape and network latency.

    The reasoning, not the exact constants, is what matters here:

    * Average file size sets the base parallelism. Tiny files are latency-bound
      -- throughput is capped by per-file round trips, which overlap well, so
      more transfers help. Large files are bandwidth-bound, so a handful is
      plenty and piling on more just adds contention.
    * Latency scales that base. The higher the round-trip time, the more each
      transfer stalls waiting on the wire, so more of them are needed to keep
      the link busy. On a LAN the reverse holds and a smaller pool suffices.
    * File *count* (not size) drives the checker pool, since the compare pass is
      one stat round trip per file. Checkers never drop below transfers.

    The numbers are deliberately coarse buckets -- this is a heuristic, and
    over-precision would be false confidence.
    """
    if not file_count or file_count <= 0:
        return DEFAULT_TRANSFERS, DEFAULT_CHECKERS

    avg_bytes = (total_bytes / file_count) if total_bytes else 0
    latency = ASSUMED_LATENCY_MS if latency_ms is None else max(float(latency_ms), 0.1)

    if avg_bytes < 64 * 1024:
        base_transfers = 32
    elif avg_bytes < 1024 * 1024:
        base_transfers = 16
    elif avg_bytes < 16 * 1024 * 1024:
        base_transfers = 8
    else:
        base_transfers = 4

    if latency < 2:
        latency_factor = 0.5  # LAN
    elif latency < 10:
        latency_factor = 1.0
    elif latency < 40:
        latency_factor = 1.5
    else:
        latency_factor = 2.0  # WAN

    transfers = _clamp(
        round(base_transfers * latency_factor), MIN_TRANSFERS, MAX_TRANSFERS
    )

    if file_count < 1_000:
        base_checkers = 16
    elif file_count < 10_000:
        base_checkers = 32
    elif file_count < 100_000:
        base_checkers = 64
    else:
        base_checkers = 96

    checkers = _clamp(round(base_checkers * latency_factor), MIN_CHECKERS, MAX_CHECKERS)
    # A checker pool smaller than the transfer pool would bottleneck the compare
    # pass that gates the transfers.
    checkers = max(checkers, transfers)

    return transfers, checkers


def _clamp(value, low, high):
    return max(low, min(high, int(value)))


def create_temp_rclone_config(server):
    """Write a throwaway rclone config for one server and return its path.

    Credentials are never persisted to the repo: the caller deletes this file
    once the run finishes.
    """
    host = str(server.get("host", ""))
    user = str(server.get("user", ""))
    key_file = expand_path(str(server.get("ssh_key_path", "")))
    port = str(server.get("port", 22))

    if not host or not user or not key_file:
        raise RuntimeError("Server config missing host, user, or ssh_key_path.")

    content = "\n".join(
        [
            f"[{RCLONE_REMOTE}]",
            "type = sftp",
            f"host = {host}",
            f"user = {user}",
            f"key_file = {key_file}",
            f"port = {port}",
            "set_modtime = true",
            # These servers run Windows OpenSSH, whose default shell is cmd.exe.
            # To verify a transfer rclone hashes the file on the remote by running
            # a shell command, but it refuses to pass a path containing cmd
            # metacharacters such as "!" ("path is not valid in shell type cmd").
            # The dst hash then comes back empty, mismatches the source, and every
            # such file fails as "corrupted on transfer" despite uploading fine.
            # cmd has no md5sum/sha1sum anyway, so disable remote hashing and
            # skip the startup shell-detection exec probe altogether.
            "disable_hashcheck = true",
            "shell_type = none",
            # OpenSSH supports up to 256 KiB SFTP packets; 255k avoids the 32 KiB
            # default's packet/crypto overhead on LAN and WAN uploads.
            "chunk_size = 255k",
            # Prefer hardware-accelerated AES-GCM on x86-64 CPUs with AES-NI.
            "ciphers = aes128-gcm@openssh.com aes256-gcm@openssh.com "
            "chacha20-poly1305@openssh.com",
            "",
        ]
    )

    handle, path = tempfile.mkstemp(prefix="rclone-sync-", suffix=".conf")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(content)
    except BaseException:
        try:
            os.remove(path)
        except OSError:
            pass
        raise

    return path


def server_transport(server, job=None):
    """Return the normalized transport ('sftp' or 'webdav') for a job/server."""
    job_raw = str((job or {}).get("transport") or "").strip().lower()
    if job_raw in SERVER_TRANSPORTS:
        return job_raw
    raw = str((server or {}).get("transport") or "sftp").strip().lower()
    return raw if raw in SERVER_TRANSPORTS else "sftp"


def webdav_root_and_relpath(destination):
    """Split a remote destination into `(serve_root, relative_path)` for WebDAV.

    Examples:
        'D:/Fotos/zTools' -> ('D:/', 'Fotos/zTools')
        '/C:/Projects'    -> ('C:/', 'Projects')
        '/srv/backup'     -> ('/', 'srv/backup')
    """
    normalized = normalize_remote_path(destination)
    if len(normalized) >= 3 and normalized[0] == "/" and normalized[2] == ":":
        drive = normalized[1:3]
        rest = normalized[3:].lstrip("/")
        return f"{drive}/", rest
    return "/", normalized.lstrip("/")


def obscure_rclone_password(password):
    """Obscure a plaintext password using `rclone obscure`."""
    rclone_exe = _resolve_executable(
        "rclone", "rclone.exe", fallback=PROJECT_ROOT / "rclone.exe"
    )
    if not rclone_exe:
        raise RuntimeError("rclone was not found on PATH. Install rclone first.")
    completed = subprocess.run(
        [rclone_exe, "obscure", password],
        capture_output=True,
        text=True,
        creationflags=no_window_flags(),
        check=True,
    )
    return completed.stdout.strip()


def create_temp_webdav_rclone_config(url, user, obscured_pass):
    """Write a throwaway WebDAV rclone config and return its path."""
    content = "\n".join(
        [
            f"[{RCLONE_REMOTE}]",
            "type = webdav",
            f"url = {url}",
            "vendor = rclone",
            f"user = {user}",
            f"pass = {obscured_pass}",
            "",
        ]
    )
    handle, path = tempfile.mkstemp(prefix="rclone-webdav-", suffix=".conf")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(content)
    except BaseException:
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    return path


def _ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _find_free_local_port():
    """Return an ephemeral unused TCP port on 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RemoteWebDAVServer:
    """Ephemeral `rclone serve webdav` launched on a remote host over SSH.

    Keeps an SSH stdin pipe open; closing stdin (or process crash) causes the
    remote wrapper to terminate its child `rclone.exe` cleanly.
    """

    def __init__(
        self, server, serve_root, port_range=DEFAULT_WEBDAV_PORT_RANGE, port_offset=0
    ):
        self.server = server
        self.serve_root = serve_root
        self.port_range = (port_range[0] + port_offset, port_range[1])
        self.port = None
        self.url = None
        self.user = secrets.token_urlsafe(12)
        self.password = secrets.token_urlsafe(18)
        self._process = None
        self._wd_sock = None

    def start(self, timeout_seconds=10.0):
        """Start the remote WebDAV server and return `(url, user, obscured_pass)`."""
        ssh_exe = _resolve_executable("ssh", "ssh.exe")
        if not ssh_exe:
            raise RuntimeError("OpenSSH client (ssh) not found on PATH.")

        host = str(self.server.get("host", "")).strip()
        user = str(self.server.get("user", "")).strip()
        key_file = expand_path(str(self.server.get("ssh_key_path", ""))).strip()
        ssh_port = str(self.server.get("port", 22)).strip()
        start_port, _end_port = self.port_range
        local_port = _find_free_local_port()
        local_wd_port = _find_free_local_port()
        remote_wd_port = start_port + 100

        ps_script = "\n".join(
            [
                "$ErrorActionPreference='Stop'",
                "Add-Type @'",
                "using System;",
                "using System.Runtime.InteropServices;",
                "public static class JK{",
                '[DllImport("kernel32.dll")]static extern IntPtr CreateJobObject(IntPtr a,string n);',
                '[DllImport("kernel32.dll")]static extern bool SetInformationJobObject(IntPtr j,int c,ref X i,int l);',
                '[DllImport("kernel32.dll")]static extern bool AssignProcessToJobObject(IntPtr j,IntPtr p);',
                "[StructLayout(LayoutKind.Sequential)]struct IO{public ulong a,b,c,d,e,f;}",
                "[StructLayout(LayoutKind.Sequential)]struct B{public long a,b;public int F;public UIntPtr c,d;public int e;public UIntPtr f;public int g,h;}",
                "[StructLayout(LayoutKind.Sequential)]struct X{public B B;public IO I;public UIntPtr a,b,c,d;}",
                "public static IntPtr Bind(IntPtr h){",
                "var j=CreateJobObject(IntPtr.Zero,null);if(j==IntPtr.Zero)return j;",
                "var i=new X();i.B.F=0x2000;",
                "SetInformationJobObject(j,9,ref i,Marshal.SizeOf(i));",
                "AssignProcessToJobObject(j,h);return j;",
                "}}",
                "'@",
                "$rc=(Get-Command rclone -EA 0).Source",
                "if(-not $rc -or $rc -like '*\\WinGet\\Links\\*'){$p=Get-ChildItem \"$env:LOCALAPPDATA\\Microsoft\\WinGet\\Packages\\Rclone.Rclone*\\*\\rclone.exe\" -EA 0|Select -First 1 -Expand FullName;if($p){$rc=$p}}",
                "if(-not $rc){$rc='rclone'}",
                "$used=@([System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()|%{$_.Port})",
                "$port=$null",
                f"for($p={start_port};$p -le {start_port};$p++){{if($used -notcontains $p){{$port=$p;break}}}}",
                "if(-not $port){throw 'No free WebDAV port available'}",
                (
                    "$proc=Start-Process $rc -ArgumentList @("
                    f"'serve','webdav',{_ps_quote(self.serve_root)},"
                    "'--addr',\"127.0.0.1:$port\","
                    f"'--user',{_ps_quote(self.user)},"
                    f"'--pass',{_ps_quote(self.password)},"
                    "'--log-level','ERROR') -PassThru -NoNewWindow"
                ),
                "try{$script:job=[JK]::Bind($proc.Handle)}catch{}",
                "$dl=(Get-Date).AddSeconds(8);$ok=$false",
                "while((Get-Date) -lt $dl){",
                'if($proc.HasExited){throw "rclone exited early ($($proc.ExitCode))"}',
                "try{$c=[Net.Sockets.TcpClient]::new();$c.Connect('127.0.0.1',$port);$c.Close();$ok=$true;break}catch{Start-Sleep -Milliseconds 100}",
                "}",
                'if(-not $ok){if(-not $proc.HasExited){Stop-Process $proc.Id -Force -EA 0};throw \'WebDAV server timed out waiting to listen\'}',
                f"$l=[Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback,{remote_wd_port});$l.Start()",
                'Write-Output "WEBDAV_READY $port $($proc.Id)"',
                "[Console]::Out.Flush()",
                "try{$at=$l.AcceptTcpClientAsync();if($at.Wait(10000)){$c=$at.Result;$b=[byte[]]::new(1);while(-not $proc.HasExited){if($c.Client.Receive($b) -eq 0){break}};$c.Close()}}catch{}finally{try{$l.Stop()}catch{}}",
                "if(-not $proc.HasExited){Stop-Process $proc.Id -Force -EA 0}",
            ]
        )
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")

        for candidate_host in _ssh_candidate_hosts(host):
            command = [
                ssh_exe,
                f"-i{key_file}",
                f"-p{ssh_port}",
                "-oBatchMode=yes",
                "-oConnectTimeout=4",
                "-oStrictHostKeyChecking=accept-new",
                "-oExitOnForwardFailure=yes",
                "-L",
                f"127.0.0.1:{local_port}:127.0.0.1:{start_port}",
                "-L",
                f"127.0.0.1:{local_wd_port}:127.0.0.1:{remote_wd_port}",
                f"{user}@{candidate_host}",
                f"powershell -NoProfile -EncodedCommand {encoded}",
            ]
            proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=no_window_flags(),
            )
            assign_kill_on_close(proc)
            self._process = proc

            ready_line = self._read_ready_line(proc, timeout_seconds)
            if ready_line and ready_line.startswith("WEBDAV_READY "):
                parts = ready_line.split()
                self.port = int(parts[1])
                self.url = f"http://127.0.0.1:{local_port}"
                try:
                    self._wd_sock = socket.create_connection(
                        ("127.0.0.1", local_wd_port), timeout=5.0
                    )
                except OSError as exc:
                    self.stop()
                    last_err = f"WebDAV watchdog connection failed: {exc}"
                    continue
                obscured = obscure_rclone_password(self.password)
                return self.url, self.user, obscured

            stderr_text = ""
            try:
                stderr_text = proc.stderr.read().strip() if proc.stderr else ""
            except OSError:
                pass
            self.stop()
            last_err = stderr_text or ready_line or "failed to start remote WebDAV server"

        raise RuntimeError(
            f"Could not start ephemeral WebDAV on '{self.server.get('name')}': {last_err}"
        )

    @staticmethod
    def _read_ready_line(proc, timeout_seconds):
        result = [None]

        def _reader():
            try:
                result[0] = proc.stdout.readline().strip()
            except OSError:
                pass

        thread = threading.Thread(target=_reader, daemon=True)
        thread.start()
        thread.join(timeout=timeout_seconds)
        return result[0]

    def stop(self):
        """Signal the remote WebDAV server to exit and tear down SSH."""
        sock = self._wd_sock
        self._wd_sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        proc = self._process
        self._process = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass


def _resolve_concurrency(job, transfers, checkers):
    """Pick the transfers/checkers to use: explicit arg, then job override, then
    the static fallback. A caller passing computed values wins; a job may still
    pin its own via `transfers`/`checkers` config keys."""
    transfers = transfers if transfers is not None else job.get("transfers")
    checkers = checkers if checkers is not None else job.get("checkers")
    transfers = int(transfers) if transfers else DEFAULT_TRANSFERS
    checkers = int(checkers) if checkers else DEFAULT_CHECKERS
    return transfers, checkers


def build_rclone_command(
    job,
    rclone_config_path,
    dry_run=False,
    transfers=None,
    checkers=None,
    transport="sftp",
):
    """Build the rclone sync command for a job.

    `transfers`/`checkers` override the concurrency; when omitted they fall back
    to a job-level config value and then to the static default. The runner
    normally computes them per run from tree shape and network latency (see
    `compute_rclone_concurrency`).
    """
    rclone_exe = _resolve_executable(
        "rclone", "rclone.exe", fallback=PROJECT_ROOT / "rclone.exe"
    )
    if not rclone_exe:
        raise RuntimeError("rclone was not found on PATH. Install rclone first.")

    source_dir = expand_path(require_job_value(job, "source", "rclone"))
    raw_destination = require_job_value(job, "destination", "rclone")
    if transport == "webdav":
        _, destination = webdav_root_and_relpath(raw_destination)
    else:
        destination = normalize_remote_path(raw_destination)
    transfers, checkers = _resolve_concurrency(job, transfers, checkers)

    command = [
        rclone_exe,
        f"--config={rclone_config_path}",
        "sync",
        source_dir,
        f"{RCLONE_REMOTE}:{destination}",
        "--delete-during",
        # No --fast-list: neither SFTP nor WebDAV implements ListR.
        "--create-empty-src-dirs",
        f"--transfers={transfers}",
        f"--checkers={checkers}",
        "--log-level=NOTICE",
        "--stats=1s",
        "--stats-log-level=NOTICE",
    ]

    if transport != "webdav":
        # Windows OpenSSH rejects setstat on directories with SSH_FX_FAILURE,
        # which fails the whole job. Directory mtimes are not used for syncing.
        command.append("--no-update-dir-modtime")

    # Tolerate timestamp precision differences between local and remote.
    command.append("--modify-window=2s")

    if dry_run:
        command.append("--dry-run")

    command.extend(build_filters(job))
    return command


def build_robocopy_command(job, dry_run=False):
    """Build the robocopy sync command for a job."""
    robocopy_exe = _resolve_executable("robocopy")
    if not robocopy_exe:
        raise RuntimeError("robocopy was not found on PATH.")

    source = expand_path(require_job_value(job, "source", "robocopy"))
    destination = resolve_device_destination(job)

    command = [robocopy_exe, source, destination]

    # /MIR deletes destination files missing from the source; /E only adds.
    command.append("/MIR" if job.get("robocopy_mirror", True) else "/E")

    level = job.get("robocopy_level")
    if level is not None:
        command.append(f"/LEV:{int(level)}")

    threads = job.get("robocopy_threads")
    if threads is None:
        threads = (
            ROBOCOPY_REMOVABLE_THREADS
            if str(job.get("device_id") or "").strip()
            else ROBOCOPY_THREADS
        )

    command.extend(
        [
            f"/MT:{int(threads)}",
            "/r:3",  # Retry a failed file 3 times...
            "/w:3",  # ...waiting 3 seconds between attempts.
            "/NFL",  # Suppress per-file and per-directory listings so the
            "/NDL",  # output stays small enough to parse line by line.
            "/nc",
            "/ns",
            "/np",
        ]
    )

    dirnames, filenames = merge_excludes(job)
    command.extend(["/XD"] + dirnames)
    command.extend(["/XF"] + filenames)

    if dry_run:
        command.append("/L")

    return command


def build_job_command(
    job,
    rclone_config_path=None,
    dry_run=False,
    transfers=None,
    checkers=None,
    transport="sftp",
):
    """Build the command for any job, returning `(command, parser_mode)`."""
    job_type = str(job.get("type", "")).lower()

    if job_type == "robocopy":
        return build_robocopy_command(job, dry_run=dry_run), "robocopy"

    if job_type == "rclone":
        if not rclone_config_path:
            raise RuntimeError(
                f"No rclone config available for job '{job.get('name', 'default')}'."
            )
        return (
            build_rclone_command(
                job,
                rclone_config_path,
                dry_run=dry_run,
                transfers=transfers,
                checkers=checkers,
                transport=transport,
            ),
            "rclone",
        )

    raise RuntimeError(f"Unsupported job type '{job_type}'.")


DEFAULT_PROBE_TTL = 45.0


class ProbeService:
    """Thread-safe parallel SSH and device-mount probe service with TTL caching."""

    def __init__(self, ttl_seconds=DEFAULT_PROBE_TTL):
        self.ttl_seconds = float(ttl_seconds)
        self._lock = threading.Lock()
        self._cache = {}
        self._inflight = {}

    def get_cached(self, name, max_age=None):
        """Return a fresh cached probe dict for `name`, or None if missing/stale."""
        ttl = self.ttl_seconds if max_age is None else float(max_age)
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(name)
            if entry is not None and (now - entry["checked_at"]) <= ttl:
                return dict(entry)
        return None

    def snapshot_servers(self):
        """Return cached `{name: {online, reason, latency_ms}}` without probing."""
        with self._lock:
            return {
                name: {
                    "online": entry["online"],
                    "reason": entry["reason"],
                    "latency_ms": entry["latency_ms"],
                }
                for name, entry in self._cache.items()
            }

    def invalidate(self, server_name):
        """Drop any cached probe entry for `server_name`."""
        with self._lock:
            self._cache.pop(server_name, None)

    def probe_server(self, server, force=False, max_age=None, probe_fn=None):
        """Probe one server with TTL cache and single-flight deduplication."""
        name = str(server.get("name", ""))
        ttl = self.ttl_seconds if max_age is None else float(max_age)

        while True:
            with self._lock:
                if not force:
                    entry = self._cache.get(name)
                    if (
                        entry is not None
                        and (time.monotonic() - entry["checked_at"]) <= ttl
                    ):
                        return dict(entry)
                wait_event = self._inflight.get(name)
                if wait_event is None:
                    event = threading.Event()
                    self._inflight[name] = event
                    break
            wait_event.wait()
            force = False

        try:
            checker = probe_fn or check_server_ssh_access
            reachable, reason = checker(server)
            latency = measure_latency_ms(server) if reachable else None
            entry = {
                "online": reachable,
                "reason": reason,
                "latency_ms": latency,
                "checked_at": time.monotonic(),
            }
            with self._lock:
                self._cache[name] = entry
            return dict(entry)
        finally:
            with self._lock:
                done = self._inflight.pop(name, None)
                if done is not None:
                    done.set()

    def probe_servers(self, servers, force=False, max_age=None, probe_fn=None):
        """Probe all `servers` in parallel and return ordered status dicts."""
        server_list = list(servers)
        if not server_list:
            return []

        with ThreadPoolExecutor(
            max_workers=len(server_list), thread_name_prefix="probe"
        ) as pool:
            futures = [
                (
                    server,
                    pool.submit(
                        self.probe_server,
                        server,
                        force=force,
                        max_age=max_age,
                        probe_fn=probe_fn,
                    ),
                )
                for server in server_list
            ]
            results = []
            for server, future in futures:
                res = future.result()
                results.append(
                    {
                        "name": server.get("name"),
                        "host": server.get("host"),
                        "online": res["online"],
                        "reason": res["reason"],
                        "latency_ms": res["latency_ms"],
                    }
                )
        return results

    @staticmethod
    def check_devices(jobs):
        """Return `{device_id: {mounted, drive, reason}}` for device-pinned jobs."""
        statuses = {}
        for job in jobs:
            if str(job.get("type", "")).lower() != "robocopy":
                continue
            raw_id = str(job.get("device_id") or "").strip()
            if not raw_id or raw_id in statuses:
                continue
            allowed, reason = check_local_device_access(job)
            drive = ""
            if allowed:
                parsed = parse_device_id(raw_id)
                if parsed is not None:
                    drive = find_drive_for_device_id(parsed) or ""
            statuses[raw_id] = {
                "mounted": allowed,
                "drive": drive,
                "reason": reason,
            }
        return statuses
