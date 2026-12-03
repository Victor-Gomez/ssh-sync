"""Persistent run history, stored as an append-only JSONL log."""

import json
import threading
from datetime import datetime, timezone

from .paths import LEGACY_STATS_PATH, STATS_PATH
from .utils import format_elapsed, parse_elapsed_seconds, read_tail_lines

# Appends run from job lanes in parallel, so serialize writes to the log.
_WRITE_LOCK = threading.Lock()

# summarize() has to read the whole history, and the dashboard asks for it on
# every visit. Cache the folded buckets along with the file identity, prefix,
# and byte offset so appends only parse and fold the newly added bytes.
_PREFIX_BYTES = 128
_SUMMARY_CACHE = {
    "path": None,
    "ino": None,
    "offset": 0,
    "mtime_ns": None,
    "prefix": b"",
    "totals": None,
    "jobs": {},
    "servers": {},
}
_SUMMARY_LOCK = threading.Lock()


# Bytes pulled per backwards step when reading the tail of the log. One step
# covers a few hundred runs, so a limited read almost never needs a second.
TAIL_CHUNK_BYTES = 65536

# Extra lines read beyond the requested limit, so a handful of malformed ones
# in the tail cannot shrink the result below what the caller asked for.
TAIL_MARGIN_LINES = 32

_AGGREGATE_FIELDS = (
    "uploaded_files",
    "uploaded_bytes",
    "deleted_files",
    "deleted_bytes",
    "files_total",
    "files_total_bytes",
    "error_count",
)


def _encode_entry(entry):
    return json.dumps(entry, ensure_ascii=False, separators=(",", ":"))


def _migrate_legacy_store():
    """Convert an old single-object sync-stats.json into the append-only log.

    The original file is kept alongside as sync-stats.json.migrated rather than
    deleted, so no history is lost if the conversion needs to be revisited.
    """
    if STATS_PATH.exists() or not LEGACY_STATS_PATH.is_file():
        return

    try:
        data = json.loads(LEGACY_STATS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None

    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        jobs = []

    temp_path = STATS_PATH.with_name(STATS_PATH.name + ".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        for item in jobs:
            if isinstance(item, dict):
                handle.write(_encode_entry(item) + "\n")
    temp_path.replace(STATS_PATH)

    LEGACY_STATS_PATH.replace(
        LEGACY_STATS_PATH.with_name(LEGACY_STATS_PATH.name + ".migrated")
    )


def _parse_entries(lines):
    """Turn raw log lines into entry dicts, skipping ones that do not parse.

    Malformed lines are dropped rather than raised: a truncated final write
    must not make the whole history unreadable.
    """
    entries = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


def load_entries(limit=None):
    """Read stored runs from the log, newest last.

    With a `limit`, only the tail of the file is touched.
    """
    _migrate_legacy_store()

    if not STATS_PATH.is_file():
        return []

    tailing = limit is not None and limit >= 0
    if tailing and limit == 0:
        return []

    try:
        if tailing:
            lines = read_tail_lines(
                STATS_PATH, limit + TAIL_MARGIN_LINES, chunk_bytes=TAIL_CHUNK_BYTES
            )
        else:
            with STATS_PATH.open(encoding="utf-8") as handle:
                lines = handle.readlines()
    except OSError:
        return []

    entries = _parse_entries(lines)
    return entries[-limit:] if tailing else entries


def append_job_stats(job, stats, status, exit_code, source_bytes=0, dry_run=False):
    """Append one completed job result to the history.

    One line per run means the cost of recording a result stays constant no
    matter how long the history gets.
    """
    entry = {
        "ended_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "name": str(job.get("name", "default")),
        "type": str(job.get("type", "")),
        "server": (
            str(job.get("server", "local")) if job.get("type") == "rclone" else "local"
        ),
        "source": str(job.get("source", "")),
        "destination": str(job.get("destination", "")),
        "source_bytes": int(source_bytes),
        "status": str(status),
        "exit_code": int(exit_code),
        "dry_run": bool(dry_run),
        "stats": {
            "uploaded_files": int(stats.get("uploaded_files", 0)),
            "uploaded_bytes": int(stats.get("uploaded_bytes", 0)),
            "deleted_files": int(stats.get("deleted_files", 0)),
            "deleted_bytes": int(stats.get("deleted_bytes", 0)),
            "checks_done": int(stats.get("checks_done", 0)),
            "checks_total": int(stats.get("checks_total", 0)),
            "elapsed": str(stats.get("elapsed", "0s")),
            "error_count": int(stats.get("error_count", 0)),
            "last_error": str(stats.get("last_error", "")),
        },
    }

    with _WRITE_LOCK:
        _migrate_legacy_store()
        STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with STATS_PATH.open("a", encoding="utf-8") as handle:
            handle.write(_encode_entry(entry) + "\n")

    return entry


def _new_aggregate(**extra):
    aggregate = dict.fromkeys(_AGGREGATE_FIELDS, 0)
    aggregate.update(
        runs=0,
        failures=0,
        elapsed_seconds=0,
        last_ended_at="",
        last_source_bytes=0,
        last_checks_total=0,
    )
    aggregate.update(extra)
    return aggregate


def _accumulate(target, entry):
    """Fold one history entry into an aggregate bucket."""
    stats = entry.get("stats", {})
    target["runs"] += 1
    target["uploaded_files"] += int(stats.get("uploaded_files", 0))
    target["uploaded_bytes"] += int(stats.get("uploaded_bytes", 0))
    target["deleted_files"] += int(stats.get("deleted_files", 0))
    target["deleted_bytes"] += int(stats.get("deleted_bytes", 0))
    target["files_total"] += int(stats.get("checks_total", 0))
    target["files_total_bytes"] += int(entry.get("source_bytes", 0))
    target["error_count"] += int(stats.get("error_count", 0))
    target["elapsed_seconds"] += parse_elapsed_seconds(stats.get("elapsed", "0s"))

    ended_at = str(entry.get("ended_at", ""))
    if ended_at > target["last_ended_at"]:
        target["last_ended_at"] = ended_at

    if str(entry.get("status", "")).upper() != "OK":
        target["failures"] += 1
    else:
        target["last_source_bytes"] = int(entry.get("source_bytes", 0))
        target["last_checks_total"] = int(stats.get("checks_total", 0))

    return target


def _fold_entry(totals, jobs, servers, entry):
    """Fold one parsed entry into totals, jobs, and servers (skipping dry runs)."""
    if bool(entry.get("dry_run", False)):
        return

    _accumulate(totals, entry)

    job_key = (
        str(entry.get("name", "")),
        str(entry.get("type", "")),
        str(entry.get("server", "")),
    )
    if job_key not in jobs:
        jobs[job_key] = _new_aggregate(
            name=job_key[0], type=job_key[1], server=job_key[2]
        )
    _accumulate(jobs[job_key], entry)

    server_key = str(entry.get("server", "")) or "unknown"
    if server_key not in servers:
        servers[server_key] = _new_aggregate(server=server_key)
    _accumulate(servers[server_key], entry)


def _format_summary(totals, jobs, servers):
    """Build a detached summary response dict from folded aggregate buckets."""
    return {
        "totals": dict(totals),
        "jobs": [
            dict(jobs[key]) for key in sorted(jobs, key=lambda k: (k[1], k[2], k[0]))
        ],
        "servers": [dict(servers[key]) for key in sorted(servers)],
        "stats_path": str(STATS_PATH),
    }


def _parse_entry_line(raw_line):
    line = raw_line.strip()
    if not line:
        return None
    try:
        item = json.loads(line)
    except ValueError:
        return None
    return item if isinstance(item, dict) else None


def summarize(entries=None):
    """Roll the history up into overall, per-job and per-server totals.

    Uses incremental byte-offset folding when reading from `STATS_PATH`, so
    appending new entries only parses and folds the newly added lines.
    """
    if entries is not None:
        return _summarize_entries(entries)

    _migrate_legacy_store()
    try:
        st = STATS_PATH.stat()
    except OSError:
        return _summarize_entries([])

    if st.st_size == 0:
        return _summarize_entries([])

    path_str = str(STATS_PATH)
    with _SUMMARY_LOCK:
        cache = _SUMMARY_CACHE
        if (
            cache["totals"] is not None
            and cache["path"] == path_str
            and cache["ino"] == st.st_ino
        ):
            if cache["offset"] == st.st_size and cache["mtime_ns"] == st.st_mtime_ns:
                return _format_summary(cache["totals"], cache["jobs"], cache["servers"])

            if st.st_size > cache["offset"]:
                try:
                    with STATS_PATH.open("rb") as handle:
                        prefix_len = len(cache["prefix"])
                        prefix = handle.read(prefix_len) if prefix_len else b""
                        if prefix == cache["prefix"]:
                            handle.seek(cache["offset"])
                            new_bytes = handle.read()
                            last_nl = new_bytes.rfind(b"\n")
                            if last_nl != -1:
                                complete = new_bytes[: last_nl + 1]
                                for raw_line in complete.decode(
                                    "utf-8", errors="replace"
                                ).splitlines():
                                    entry = _parse_entry_line(raw_line)
                                    if entry is not None:
                                        _fold_entry(
                                            cache["totals"],
                                            cache["jobs"],
                                            cache["servers"],
                                            entry,
                                        )
                                cache["offset"] += last_nl + 1
                            cache["mtime_ns"] = st.st_mtime_ns
                            return _format_summary(
                                cache["totals"], cache["jobs"], cache["servers"]
                            )
                except OSError:
                    pass

        # Cold start, file shrank, or file was rewritten: stream line-by-line.
        totals = _new_aggregate()
        jobs = {}
        servers = {}
        offset = 0
        prefix = b""
        try:
            with STATS_PATH.open("rb") as handle:
                prefix = handle.read(_PREFIX_BYTES)
                handle.seek(0)
                for raw_bytes in handle:
                    if not raw_bytes.endswith(b"\n"):
                        break
                    offset += len(raw_bytes)
                    entry = _parse_entry_line(raw_bytes.decode("utf-8", errors="replace"))
                    if entry is not None:
                        _fold_entry(totals, jobs, servers, entry)
        except OSError:
            return _summarize_entries([])

        _SUMMARY_CACHE.update(
            {
                "path": path_str,
                "ino": st.st_ino,
                "offset": offset,
                "mtime_ns": st.st_mtime_ns,
                "prefix": prefix,
                "totals": totals,
                "jobs": jobs,
                "servers": servers,
            }
        )
        return _format_summary(totals, jobs, servers)


def _summarize_entries(entries):
    """Fold history entries into the overall, per-job and per-server views."""
    totals = _new_aggregate()
    jobs = {}
    servers = {}

    for entry in entries:
        _fold_entry(totals, jobs, servers, entry)

    return _format_summary(totals, jobs, servers)


def format_ended_at(ended_at_value):
    """Format a stored ISO timestamp as `yyyy-MM-dd HH:mm:ss` for display."""
    raw_text = str(ended_at_value or "").strip()
    if not raw_text:
        return ""

    normalized = raw_text[:-1] + "+00:00" if raw_text.endswith("Z") else raw_text
    try:
        return datetime.fromisoformat(normalized).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return raw_text


def format_aggregate_elapsed(aggregate):
    """Format an aggregate's accumulated runtime."""
    return format_elapsed(aggregate["elapsed_seconds"])
