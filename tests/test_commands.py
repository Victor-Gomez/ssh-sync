"""Tests for backend command construction."""

import pytest

from sshsync import commands
from sshsync.commands import (
    DEFAULT_CHECKERS,
    DEFAULT_TRANSFERS,
    GLOBAL_EXCLUDED_DIRNAMES,
    MAX_CHECKERS,
    MAX_TRANSFERS,
    MIN_TRANSFERS,
    build_filters,
    build_job_command,
    build_rclone_command,
    build_robocopy_command,
    compute_rclone_concurrency,
    create_temp_rclone_config,
    merge_excludes,
)


@pytest.fixture(autouse=True)
def fake_executables(monkeypatch):
    """Pretend rclone and robocopy exist, so tests run on any machine."""
    monkeypatch.setattr(
        commands.shutil, "which", lambda name: f"C:/fake/{name}" if name else None
    )


ROBOCOPY_JOB = {
    "name": "Docs",
    "type": "robocopy",
    "source": "C:/Docs",
    "destination": "D:/Backup/Docs",
}

RCLONE_JOB = {
    "name": "Docs",
    "type": "rclone",
    "server": "NAS",
    "source": "C:/Docs",
    "destination": "D:/Backup/Docs",
}


# -- excludes --------------------------------------------------------------


def test_global_excludes_always_apply():
    dirnames, filenames = merge_excludes({})
    assert set(GLOBAL_EXCLUDED_DIRNAMES) <= set(dirnames)
    assert "*.db-wal" in filenames


def test_job_excludes_are_appended_without_duplicates():
    dirnames, _ = merge_excludes({"blacklisted_dirnames": ["node_modules", "obj"]})
    assert dirnames.count("node_modules") == 1
    assert "obj" in dirnames


def test_filters_render_both_root_and_nested_patterns():
    filters = build_filters({"blacklisted_dirnames": ["obj"]})
    pairs = list(zip(filters[::2], filters[1::2], strict=True))

    assert all(flag == "--exclude" for flag, _ in pairs)
    patterns = [pattern for _, pattern in pairs]
    assert "obj/**" in patterns
    assert "**/obj/**" in patterns


# -- rclone ----------------------------------------------------------------


def test_rclone_command_targets_the_generated_remote():
    command = build_rclone_command(RCLONE_JOB, "C:/tmp/rclone.conf")

    assert command[1] == "--config=C:/tmp/rclone.conf"
    assert command[2] == "sync"
    assert command[4] == "syncremote:/D:/Backup/Docs"
    assert "--delete-during" in command


def _flag_value(command, flag):
    for part in command:
        if part.startswith(f"{flag}="):
            return int(part.split("=", 1)[1])
    raise AssertionError(f"{flag} not in command")


def test_rclone_concurrency_defaults_when_not_supplied():
    command = build_rclone_command(RCLONE_JOB, "x.conf")
    assert _flag_value(command, "--transfers") == DEFAULT_TRANSFERS
    assert _flag_value(command, "--checkers") == DEFAULT_CHECKERS


def test_rclone_concurrency_uses_computed_values():
    command = build_rclone_command(RCLONE_JOB, "x.conf", transfers=48, checkers=100)
    assert _flag_value(command, "--transfers") == 48
    assert _flag_value(command, "--checkers") == 100


def test_rclone_concurrency_job_override_beats_default():
    job = {**RCLONE_JOB, "transfers": 12, "checkers": 40}
    command = build_rclone_command(job, "x.conf")
    assert _flag_value(command, "--transfers") == 12
    assert _flag_value(command, "--checkers") == 40


def test_concurrency_empty_tree_falls_back_to_default():
    assert compute_rclone_concurrency(0, 0) == (DEFAULT_TRANSFERS, DEFAULT_CHECKERS)


def test_concurrency_many_tiny_files_over_wan_pushes_high():
    # 50k files averaging ~4 KiB, 60 ms away: the small-file/WAN worst case.
    transfers, checkers = compute_rclone_concurrency(50_000, 50_000 * 4096, 60.0)
    assert transfers == MAX_TRANSFERS
    assert checkers >= transfers


def test_concurrency_large_files_on_lan_stays_modest():
    # A handful of big media files on a sub-millisecond LAN needs little overlap.
    transfers, checkers = compute_rclone_concurrency(6, 6 * 200 * 1024**2, 0.4)
    assert transfers == MIN_TRANSFERS
    assert checkers >= transfers


def test_concurrency_is_bounded():
    transfers, checkers = compute_rclone_concurrency(1_000_000, 1_000_000 * 100, 500.0)
    assert MIN_TRANSFERS <= transfers <= MAX_TRANSFERS
    assert checkers <= MAX_CHECKERS


def test_rclone_dry_run_adds_the_flag():
    assert "--dry-run" in build_rclone_command(RCLONE_JOB, "x.conf", dry_run=True)
    assert "--dry-run" not in build_rclone_command(RCLONE_JOB, "x.conf")


def test_rclone_requires_a_source():
    with pytest.raises(RuntimeError, match="Missing required key 'source'"):
        build_rclone_command({"name": "X", "destination": "/srv"}, "x.conf")


def test_rclone_missing_binary_is_reported(monkeypatch):
    monkeypatch.setattr(commands.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="rclone was not found"):
        build_rclone_command(RCLONE_JOB, "x.conf")


# -- robocopy --------------------------------------------------------------


def test_robocopy_mirrors_by_default():
    command = build_robocopy_command(ROBOCOPY_JOB)
    assert "/MIR" in command
    assert "/E" not in command


def test_robocopy_mirror_can_be_disabled():
    command = build_robocopy_command({**ROBOCOPY_JOB, "robocopy_mirror": False})
    assert "/E" in command
    assert "/MIR" not in command


def test_robocopy_depth_limit_is_passed_through():
    command = build_robocopy_command({**ROBOCOPY_JOB, "robocopy_level": 2})
    assert "/LEV:2" in command


def test_robocopy_dry_run_uses_list_only():
    assert "/L" in build_robocopy_command(ROBOCOPY_JOB, dry_run=True)
    assert "/L" not in build_robocopy_command(ROBOCOPY_JOB)


def test_robocopy_excludes_follow_their_switches():
    command = build_robocopy_command(
        {
            **ROBOCOPY_JOB,
            "blacklisted_dirnames": ["obj"],
            "blacklisted_filenames": ["*.pdb"],
        }
    )
    directories = command[command.index("/XD") + 1 : command.index("/XF")]
    files = command[command.index("/XF") + 1 :]

    assert "obj" in directories
    assert "*.pdb" in files


# -- dispatch --------------------------------------------------------------


def test_build_job_command_picks_the_backend():
    command, mode = build_job_command(ROBOCOPY_JOB)
    assert mode == "robocopy" and "/MIR" in command

    command, mode = build_job_command(RCLONE_JOB, rclone_config_path="x.conf")
    assert mode == "rclone" and command[2] == "sync"


def test_build_job_command_needs_an_rclone_config():
    with pytest.raises(RuntimeError, match="No rclone config"):
        build_job_command(RCLONE_JOB)


def test_build_job_command_rejects_unknown_types():
    with pytest.raises(RuntimeError, match="Unsupported job type"):
        build_job_command({"name": "X", "type": "rsync"})


# -- temp config -----------------------------------------------------------


def test_temp_rclone_config_contains_the_server_details(tmp_path, monkeypatch):
    monkeypatch.setattr(commands.tempfile, "tempdir", str(tmp_path))
    path = create_temp_rclone_config(
        {
            "name": "NAS",
            "host": "192.168.1.10",
            "user": "backup",
            "ssh_key_path": str(tmp_path / "key"),
            "port": 2222,
        }
    )
    content = commands.Path(path).read_text(encoding="utf-8")
    commands.os.remove(path)

    assert "[syncremote]" in content
    assert "type = sftp" in content
    assert "host = 192.168.1.10" in content
    assert "port = 2222" in content
    # Remote hashing is disabled: the Windows OpenSSH (cmd.exe) targets cannot
    # hash paths containing cmd metacharacters, which fails those files as
    # "corrupted on transfer".
    assert "disable_hashcheck = true" in content
    assert "shell_type = none" in content
    assert "chunk_size = 255k" in content
    assert "ciphers = aes128-gcm@openssh.com" in content


def test_temp_rclone_config_rejects_incomplete_servers():
    with pytest.raises(RuntimeError, match="missing host, user, or ssh_key_path"):
        create_temp_rclone_config({"name": "NAS", "host": "", "user": "x"})


def test_check_local_device_access(monkeypatch):
    from sshsync import commands

    # Job without device_id always passes.
    assert commands.check_local_device_access(
        {"name": "Local", "type": "robocopy", "destination": "E:/Backup"}
    ) == (True, "")

    # Unmounted / non-matching drives fail cleanly.
    monkeypatch.setattr(commands, "iter_mounted_drive_roots", lambda: ["C:\\", "D:\\"])
    monkeypatch.setattr(
        commands,
        "get_volume_ids",
        lambda root: ("11112222", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    )
    allowed, reason = commands.check_local_device_access(
        {
            "name": "Ext",
            "type": "robocopy",
            "destination": "G:/Fotos",
            "device_id": "A1B2-C3D4",
        }
    )
    assert not allowed
    assert "No mounted drive matches" in reason

    # Device mounted on another drive letter (H:\) still matches and retargets.
    monkeypatch.setattr(commands, "iter_mounted_drive_roots", lambda: ["C:\\", "H:\\"])
    monkeypatch.setattr(
        commands,
        "get_volume_ids",
        lambda root: (
            ("A1B2C3D4", "12345678-1234-1234-1234-1234567890ab")
            if root == "H:\\"
            else ("11112222", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
        ),
    )

    assert commands.check_local_device_access(
        {
            "name": "Ext",
            "type": "robocopy",
            "destination": "G:/Fotos",
            "device_id": "a1b2-c3d4",
        }
    ) == (True, "")

    assert commands.check_local_device_access(
        {
            "name": "Ext",
            "type": "robocopy",
            "destination": "G:/Fotos",
            "device_id": "{12345678-1234-1234-1234-1234567890AB}",
        }
    ) == (True, "")

    assert (
        commands.resolve_device_destination(
            {
                "name": "Ext",
                "type": "robocopy",
                "destination": "G:/Fotos",
                "device_id": "a1b2-c3d4",
            }
        )
        == "H:/Fotos"
    )

    # UNC destination cannot be verified by local drive letter.
    allowed, reason = commands.check_local_device_access(
        {
            "name": "Unc",
            "type": "robocopy",
            "destination": r"\\nas\share\Backup",
            "device_id": "A1B2-C3D4",
        }
    )
    assert not allowed
    assert "not on a local drive letter" in reason


def test_robocopy_threads_respects_device_id_and_override(monkeypatch):
    monkeypatch.setattr(commands, "_resolve_executable", lambda name: "robocopy")
    monkeypatch.setattr(commands, "resolve_device_destination", lambda job: "D:/dst")

    default_cmd = commands.build_robocopy_command(
        {"name": "Local", "type": "robocopy", "source": "C:/src", "destination": "D:/dst"}
    )
    assert f"/MT:{commands.ROBOCOPY_THREADS}" in default_cmd

    removable_cmd = commands.build_robocopy_command(
        {
            "name": "Ext",
            "type": "robocopy",
            "source": "C:/src",
            "destination": "D:/dst",
            "device_id": "A1B2-C3D4",
        }
    )
    assert f"/MT:{commands.ROBOCOPY_REMOVABLE_THREADS}" in removable_cmd

    override_cmd = commands.build_robocopy_command(
        {
            "name": "Custom",
            "type": "robocopy",
            "source": "C:/src",
            "destination": "D:/dst",
            "device_id": "A1B2-C3D4",
            "robocopy_threads": 2,
        }
    )
    assert "/MT:2" in override_cmd


def test_webdav_root_and_relpath():
    assert commands.webdav_root_and_relpath("D:/Fotos/zTools") == ("D:/", "Fotos/zTools")
    assert commands.webdav_root_and_relpath("/C:/Projects") == ("C:/", "Projects")
    assert commands.webdav_root_and_relpath("/srv/backup/Docs") == (
        "/",
        "srv/backup/Docs",
    )


def test_temp_webdav_rclone_config_and_command(tmp_path, monkeypatch):
    monkeypatch.setattr(commands.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(commands, "_resolve_executable", lambda *a, **kw: "rclone")
    path = commands.create_temp_webdav_rclone_config(
        "http://192.168.1.25:18420", "u1", "OBSCURED"
    )
    content = commands.Path(path).read_text(encoding="utf-8")
    commands.os.remove(path)

    assert "type = webdav" in content
    assert "url = http://192.168.1.25:18420" in content
    assert "vendor = rclone" in content
    assert "user = u1" in content
    assert "pass = OBSCURED" in content

    cmd = commands.build_rclone_command(
        {
            "name": "Fotos",
            "type": "rclone",
            "source": "D:/Fotos",
            "destination": "D:/Fotos",
        },
        "webdav.conf",
        transport="webdav",
    )
    assert "syncremote:Fotos" in cmd
    assert "--no-update-dir-modtime" not in cmd


def test_measure_latency_ms_skips_tunneled_loopback():
    assert commands.measure_latency_ms({"host": "localhost", "port": 2222}) is None
    assert commands.measure_latency_ms({"host": "127.0.0.1", "port": 2222}) is None
