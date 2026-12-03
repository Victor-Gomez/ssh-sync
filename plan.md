# SSH-Sync Architectural Refactor Plan

This plan breaks the system-wide architectural review of **SSH-Sync** into **10 self-contained, independently executable tasks** (`T1`–`T10`). Each task is scoped so an agent can implement, test, and verify it without needing to hold the entire codebase in context.

---

## Global Rules for Implementing Agents

1. **Test & Lint before finishing any task:**
   ```bash
   pytest
   ruff check .
   ruff format --check .
   ```
   All existing tests (204+) must continue to pass, and every task must add focused unit/integration tests covering its new behavior and edge cases.
2. **Do not touch Tailwind CSS unless required:** `sshsync/web/static/tailwind.css` is precompiled and committed. Avoid introducing new utility classes in `index.html` or `app.js` that are not already present in `tailwind.css` (or rebuild via `npm run build:css` if unavoidable).
3. **Preserve backend-agnostic boundaries:** `sshsync/runner.py` must never import `rich` or `fastapi`. `sshsync/planner.py` must remain pure (accepting resolved paths or a resolver callback rather than doing network I/O).
4. **Windows-first compatibility:** `robocopy` and `msvcrt`/`ctypes` are Windows-specific; guard Windows-only calls with `os.name == "nt"` so the test suite stays runnable on Linux/macOS.

---

## Task Dependency Table

| Task | Title | Theme | Depends On | Blocks | Parallel Wave | Primary Files |
| :--- | :--- | :--- | :--- | :--- | :---: | :--- |
| **T1** | Dynamic Config Path & Optimistic Concurrency (ETag) | Resilience | — | — | Wave 1 | `paths.py`, `config.py`, `web/app.py`, `app.js`, `serve.py`, `tray.py` |
| **T2** | Dependency Failure Gating & Subprocess Kill Escalation | Resilience | — | T3, T10 | Wave 1 | `runner.py`, `executor.py` |
| **T3** | Graceful Web Shutdown, Cross-Process Lock & Single-Instance Tray | Resilience | **T2** | — | Wave 2 | `runner.py`, `web/app.py`, `tray.py`, `paths.py` |
| **T4** | Incremental `summarize()` Roll-ups & Dry-Run Separation | Storage | — | T6 | Wave 1 | `stats.py`, `ui.py` |
| **T5** | Tail-Read Failure Logs & Log Retention Pruning | Storage | — | — | Wave 1 | `utils.py`, `stats.py`, `logs.py`, `web/app.py` |
| **T6** | Eliminate Redundant Tree Walks & Decouple Sizing from Critical Path | I/O & Tuning | **T4** | — | Wave 2 | `executor.py`, `utils.py`, `runner.py`, `commands.py` |
| **T7** | Throttled Immutable Events & Bounded WebSocket Queues | Events | — | T8, T9, T10 | Wave 1 | `executor.py`, `runner.py`, `web/manager.py` |
| **T8** | Event-Driven Dashboard State, Local Elapsed Clock & Filtered-Card Fix | UI & Events | **T7** | — | Wave 2 | `web/manager.py`, `app.js` |
| **T9** | Server-Side Cached Parallel Probe Service (SSH + `device_id`) | Probing | **T7** | T10 | Wave 2 | `commands.py`, `runner.py`, `web/app.py`, `web/manager.py`, `app.js` |
| **T10** | Lane-Aware Batch & Dynamic Job Scheduler | Scheduling | **T2, T7, T9** | — | Wave 3 | `planner.py`, `web/manager.py`, `web/app.py`, `app.js` |

### Merge-Conflict Notes for Parallel Execution
- **Wave 1** (`T1`, `T2`, `T4`, `T5`, `T7`) has zero logical dependencies. However, `T2` and `T7` both edit `sshsync/runner.py` and `sshsync/executor.py`, and `T4` and `T5` both edit `sshsync/stats.py`. If running Wave 1 concurrently, put `T2`/`T7` and `T4`/`T5` on separate branches or run them sequentially within each pair.
- **Wave 2** (`T3`, `T6`, `T8`, `T9`) can run after their Wave 1 prerequisites merge.
- **Wave 3** (`T10`) integrates on top of `T2`, `T7`, and `T9`.

---

## Detailed Task Specifications

---

### [x] T1: Dynamic Config Path & Optimistic Concurrency (ETag)
- **Depends on:** None
- **Files to modify:**
  - `sshsync/paths.py`
  - `sshsync/config.py`
  - `sshsync/web/app.py`
  - `sshsync/web/static/app.js`
  - `serve.py`, `tray.py`
  - `tests/test_config.py`, `tests/test_web.py`
- **Problem:**
  1. `sshsync/paths.py:15` evaluates `os.environ.get("SSH_SYNC_CONFIG")` once at import time, forcing fragile lazy imports in `tray.py:44-48, 107` and `serve.py:48-51`.
  2. `PUT /api/config` (`sshsync/web/app.py:99-108`) overwrites `config.json` blindly without checking if the file changed on disk since the browser loaded it, causing silent lost updates across tabs or manual edits.
- **Implementation steps:**
  1. In `sshsync/paths.py`, add `get_config_path() -> Path` that reads `os.environ.get("SSH_SYNC_CONFIG")` dynamically (falling back to `PROJECT_ROOT / "config.json"`). Keep `CONFIG_PATH = get_config_path()` at module level for backward compatibility with existing callers/tests.
  2. In `sshsync/config.py`:
     - Update `load_config(path=None)` and `save_config(config, path=None, expected_version=None)` to resolve `path or get_config_path()` (note: check if tests monkeypatch `sshsync.config.CONFIG_PATH` — if `CONFIG_PATH != _DEFAULT_CONFIG_PATH`, honor the monkeypatched value so existing tests do not break).
     - Add `config_version(path=None) -> str` returning a stable version token from `stat()` (e.g. `f"{st.st_mtime_ns}:{st.st_size}"`).
     - Raise a new `ConfigConflictError(ConfigError)` if `expected_version` is passed to `save_config` and does not match the current `config_version`.
  3. In `sshsync/web/app.py`:
     - Include `"version": config_version()` in `GET /api/config` response (and `ETag` header).
     - In `PUT /api/config`, read optional `If-Match` header (or `X-Config-Version`); if provided and `save_config` raises `ConfigConflictError`, return `HTTP 409 Conflict` with a clear message (`"Config changed on disk. Reload and try again."`).
  4. In `sshsync/web/static/app.js`:
     - Store `state.configVersion = payload.version` in `applyConfig`.
     - Send `If-Match: state.configVersion` header in `persistConfig`.
  5. Remove the lazy-import workaround comments/hacks in `tray.py` where appropriate (still set `os.environ["SSH_SYNC_CONFIG"]` before calling `create_app()`).
- **Acceptance criteria:**
  - Concurrent `PUT /api/config` with a stale `If-Match` returns `409 Conflict` and does not overwrite the file.
  - `PUT /api/config` without `If-Match` still succeeds (backward compatible with existing tests/API callers).
  - Unit tests cover `ConfigConflictError` and `409` response.

---

### [x] T2: Dependency Failure Gating & Subprocess Kill Escalation
- **Depends on:** None
- **Files to modify:**
  - `sshsync/runner.py`
  - `sshsync/executor.py`
  - `tests/test_runner.py`
  - `tests/test_executor.py`
- **Problem:**
  1. In `sshsync/runner.py:472-499`, `_run_lane` sets `done_events[index].set()` in `finally` regardless of whether the job succeeded or failed, and `_wait_for_dependencies` never checks the prerequisite's final status. If a `robocopy` mirror fails halfway, a dependent `rclone --delete-during` job still runs and uploads a partial/broken tree to the remote server.
  2. `SyncRunner._terminate` (`sshsync/runner.py:214-218`) only calls `process.terminate()`. On Windows or hung network sockets, a backend that ignores `terminate()` blocks `stream_command`'s `for raw_line in process.stdout:` loop indefinitely.
- **Implementation steps:**
  1. In `sshsync/runner.py`:
     - Change `_wait_for_dependencies(self, dependency_indexes, done_events)` to return `(ok, reason)`:
       - Wait for each `dep_idx` in `dependency_indexes` (polling every `DEPENDENCY_POLL_SECONDS` and returning `(False, "cancelled")` if `self.cancelled`).
       - After `done_events[dep_idx]` is set, inspect `self.job_states[dep_idx]["status"]`.
       - If any dependency finished with `STATUS_FAIL`, `STATUS_CANCELLED`, or `STATUS_SKIPPED`, return `(False, f"Prerequisite job '{dep_name}' did not succeed ({dep_status}).")`.
     - In `_run_lane`, if `_wait_for_dependencies` returns `(False, reason)` and `not self.cancelled`:
       - Mark `self.job_states[index]["status"] = STATUS_SKIPPED`, set `stats["last_error"] = reason`, emit `job_updated` and a `warning` log event, set `done_events[index].set()`, and continue to the next job in the lane (so unrelated later jobs in the same lane still run, while downstream dependents of this skipped job are also skipped).
  2. In `sshsync/runner.py` (`_terminate` / `cancel`):
     - Track a kill-escalation grace period (e.g. `TERMINATE_GRACE_SECONDS = 5.0`).
     - In `cancel()`, call `process.terminate()` on all active processes, then spawn a lightweight daemon timer/thread (or wait helper) that calls `process.kill()` on any tracked process still alive (`process.poll() is None`) after `TERMINATE_GRACE_SECONDS`.
- **Edge cases:**
  - A robocopy job returning exit code `< 8` (e.g. `1`, `2`, `3`) has `STATUS_OK` and MUST allow downstream jobs to run.
  - If a prerequisite was `STATUS_SKIPPED` because its external `device_id` drive was unplugged, downstream jobs depending on that destination MUST also be skipped rather than uploading an empty/missing path.
- **Acceptance criteria:**
  - New test in `tests/test_runner.py`: robocopy job fails (`exit_code=16`) -> dependent rclone job is marked `STATUS_SKIPPED` and never invokes `stream_command`.
  - New test in `tests/test_runner.py`: cancelled process that ignores `terminate()` gets `kill()` called after grace period.

---

### [x] T3: Graceful Web Shutdown, Cross-Process Lock & Single-Instance Tray
- **Depends on:** **T2**
- **Files to modify:**
  - `sshsync/paths.py`
  - `sshsync/runner.py`
  - `sshsync/web/app.py`
  - `tray.py`
  - `tests/test_runner.py`, `tests/test_web.py`
- **Problem:**
  1. FastAPI `lifespan` (`sshsync/web/app.py:72-77`) has no shutdown hook; stopping `serve.py` with Ctrl+C/SIGTERM orphans live `rclone`/`robocopy` subprocesses and leaks temp rclone config files (which contain SSH key paths).
  2. Exclusivity is only enforced in-process (`RunManager._lock`). Running `python sync.py` while `serve.py`/`tray.py` is running a sync allows two processes to mirror/delete the same destination tree concurrently.
  3. `tray.py` has no single-instance guard and runs `uvicorn` in a daemon thread (`tray.py:123-124`), so launching `SSH-Sync.bat` twice silently fails port-binding under `pythonw.exe` and leaves a zombie tray icon.
- **Implementation steps:**
  1. Add a small cross-process file lock context manager `RunLock(lock_path)` (e.g. in `sshsync/paths.py` or a new `sshsync/locks.py`):
     - Default lock file path: `%LOCALAPPDATA%/SSH-Sync/sync.lock` (or `LOG_DIR.parent / "sync.lock"`).
     - Use non-blocking OS lock (`msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)` on Windows; `fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)` on POSIX). OS automatically releases the lock on process crash.
     - Raise a clear `RuntimeError("Another SSH-Sync run is already in progress.")` if already locked.
  2. In `SyncRunner.run()` (`sshsync/runner.py`):
     - Acquire `RunLock` around the run (accept an optional `lock=True` param or lock path override so unit tests can run concurrently without contending on the host's lock file).
  3. In `sshsync/web/app.py` (`lifespan`):
     - After `yield`, if `manager.is_running`, call `manager.cancel()` and `manager.wait(timeout=15)` inside a `try/except`.
  4. In `tray.py`:
     - Acquire a separate tray instance lock (`LOG_DIR.parent / f"tray-{args.port}.lock"`). If already locked, open `webbrowser.open(url)` and exit cleanly (`return 0`) instead of spawning a second tray icon.
     - Verify the server actually started (wait briefly on a startup event / `server.started` flag; if `server_thread` dies before `server.started`, exit with an error rather than showing a dead icon).
- **Acceptance criteria:**
  - Attempting to start a second `SyncRunner` in another process (or holding the same `RunLock`) raises `RuntimeError` cleanly.
  - FastAPI shutdown (`TestClient` context exit) cancels any running `RunManager` run.
  - Existing tests do not contend on a global lock file (use `tmp_path` or `lock_path=None` in tests).

---

### [x] T4: Incremental `summarize()` Roll-ups & Dry-Run Separation
- **Depends on:** None
- **Files to modify:**
  - `sshsync/stats.py`
  - `sshsync/ui.py` (only if display needs a minor tweak; keep existing table columns intact)
  - `tests/test_stats.py`
- **Problem:**
  1. `summarize()` (`sshsync/stats.py:226-279`) invalidates `_SUMMARY_CACHE` on every append, forcing a full-file read and JSON parse of all $N$ lines of `sync-stats.jsonl` after every job completion ($O(N^2)$ cumulative cost), plus two `copy.deepcopy()` calls.
  2. `_accumulate()` (`sshsync/stats.py:203-223`) folds `dry_run: true` entries into lifetime `runs`, `uploaded_files`, `uploaded_bytes`, `deleted_files`, `deleted_bytes`, and `last_ended_at` — making a dry run distort analytics and make a never-synced job look freshly backed up.
- **Implementation steps:**
  1. In `sshsync/stats.py`, update `_accumulate` / `_summarize_entries`:
     - Skip entries where `bool(entry.get("dry_run", False))` is `True` when accumulating lifetime totals (`totals`, `jobs`, `servers`) and `last_ended_at` (optionally track `dry_runs` count on `totals`, or simply ignore dry runs in aggregates while keeping them in `load_entries()` for the recent-runs log).
     - Also store `"last_source_bytes"` and `"last_checks_total"` on each per-job aggregate (from the most recent `OK` non-dry-run entry) so **T6** can use them directly for O(1) concurrency tuning!
  2. Upgrade `_SUMMARY_CACHE` in `sshsync/stats.py` to support **incremental byte-offset folding**:
     - Store `{"path", "ino", "offset", "mtime_ns", "prefix", "totals", "jobs", "servers"}` (where `prefix` is the first 128 bytes of the file to detect in-place rewrites).
     - On `summarize()` (when `entries is None`):
       - `stat()` the file. If `path`, `ino`, `size == offset`, and `mtime_ns` match: return a shallow/serialized copy of the cached summary.
       - If `path`, `ino`, and `prefix` match AND `st_size > offset`: open in `"rb"`, `seek(offset)`, read only the new bytes, decode & parse new lines, and fold them into the cached `totals`/`jobs`/`servers` buckets in $O(\text{new lines})$! Update `offset` to the byte position after the last complete `\n`.
       - Otherwise (cold start, file shrank, replaced, or prefix changed): do a full streaming line-by-line pass (no `readlines()` loading all lines into memory at once) and populate the cache.
- **Edge cases:**
  - A partial/unterminated trailing line (no trailing `\n`) must not advance `offset` past the incomplete line.
  - Existing tests that write/overwrite `STATS_PATH` in `tmp_path` must cleanly miss the cache (checking `path`, `st_ino`, `st_size`, `prefix` handles this).
- **Acceptance criteria:**
  - Dry-run entries appear in `load_entries()` but do NOT increment `runs`, `uploaded_bytes`, `deleted_bytes`, or `last_ended_at` in `summarize()`.
  - Appending 1 entry to a 1,000-line `sync-stats.jsonl` only reads the newly appended bytes (verified in a unit test via spy/mock or byte-offset assertion).
  - Per-job summary includes `last_checks_total` and `last_source_bytes`.

---

### [x] T5: Tail-Read Failure Logs & Log Retention Pruning
- **Depends on:** None
- **Files to modify:**
  - `sshsync/utils.py`
  - `sshsync/stats.py`
  - `sshsync/logs.py`
  - `sshsync/web/app.py`
  - `tests/test_logs.py`, `tests/test_web.py`
- **Problem:**
  1. `GET /api/logs` (`sshsync/web/app.py:258-281`) calls `path.read_text(...).splitlines()` and slices `lines[-500:]`, loading arbitrarily large failure logs into RAM on every request.
  2. `sshsync/logs.py` never prunes old `sync-YYYY-MM-DD.log` files, causing unbounded disk growth in `%LOCALAPPDATA%\SSH-Sync\logs`.
- **Implementation steps:**
  1. Move `_read_tail_lines(path, line_count, chunk_bytes=65536)` from `sshsync/stats.py` to `sshsync/utils.py` as `read_tail_lines(...)` and import it in `sshsync/stats.py`.
  2. In `sshsync/web/app.py` (`failure_log`), replace `path.read_text(...).splitlines()[-LOG_TAIL_LIMIT:]` with `read_tail_lines(path, LOG_TAIL_LIMIT)[-LOG_TAIL_LIMIT:]`.
  3. In `sshsync/logs.py`, add `LOG_RETENTION_DAYS = 60` and `prune_old_logs(retention_days=LOG_RETENTION_DAYS)`:
     - Parse dates from `available_log_dates()`; unlink any `sync-YYYY-MM-DD.log` strictly older than `today - timedelta(days=retention_days)` (ignoring `OSError`).
     - Call `prune_old_logs()` at most once per day (or inside `write_failure_log` under `_WRITE_LOCK`).
- **Acceptance criteria:**
  - `GET /api/logs` returns the exact last `LOG_TAIL_LIMIT` lines without reading the entire file.
  - `prune_old_logs` removes logs older than `retention_days` and preserves recent ones.

---

### [x] T6: Eliminate Redundant Tree Walks & Decouple Sizing from Critical Path
- **Depends on:** **T4** (uses `last_checks_total` and `last_source_bytes` from per-job stats summary)
- **Files to modify:**
  - `sshsync/executor.py`
  - `sshsync/utils.py`
  - `sshsync/commands.py`
  - `sshsync/runner.py`
  - `tests/test_executor.py`, `tests/test_utils.py`, `tests/test_runner.py`, `tests/test_commands.py`
- **Problem:**
  1. Every rclone job walks its source directory **3 times**: uncapped exclude-blind `_start_source_sizing`, synchronous capped exclude-blind `profile_directory` in `_rclone_concurrency`, and `rclone` itself.
  2. `_run_job` (`sshsync/runner.py:610`) calls `self._resolve_source_bytes(size_futures, state["source"])` synchronously (`future.result()`), stalling lane release and `done_events.set()` behind Python's single-threaded walk even after `robocopy`/`rclone` finishes.
  3. `RobocopyParser._BYTES` (`sshsync/executor.py:170-173`) discards `match.group(1)` (Total bytes), which robocopy already computes while honoring `/XD` and `/XF`.
  4. `ROBOCOPY_THREADS = 16` (`sshsync/commands.py:38`) is hardcoded even for `device_id`-pinned removable/USB drives, where 16 threads thrash spinning disks.
- **Implementation steps:**
  1. **Robocopy total bytes (`sshsync/executor.py`):**
     - Add `"source_bytes"` (or `"total_bytes"`) to `RobocopyParser.feed`: parse `match.group(1)` from `_BYTES` via `parse_robocopy_size(match.group(1))`.
  2. **Exclude-aware, cancellable `profile_directory` (`sshsync/utils.py`):**
     - Add optional `exclude_dirnames=None`, `exclude_filenames=None`, and `cancel_event=None` parameters to `profile_directory`.
     - Skip descending into directories whose name is in `exclude_dirnames` (case-insensitive on Windows), skip files matching `fnmatch` against `exclude_filenames`, and abort early returning `(file_count, total_size)` if `cancel_event and cancel_event.is_set()`.
  3. **History-seeded rclone concurrency & non-blocking sizing (`sshsync/runner.py`):**
     - In `_rclone_concurrency(job)`: first check `summarize()`'s per-job entry for `(name, "rclone", server)`. If `last_checks_total > 0` and `last_source_bytes > 0`, compute `(transfers, checkers)` directly from those in $O(1)$ without walking disk! Only call `profile_directory(..., exclude_dirnames=..., exclude_filenames=..., cancel_event=self._cancel_event)` on cold start (no prior history).
     - In `_start_source_sizing()`: skip submitting sizing walks for `robocopy` jobs (robocopy reports its own total bytes) and pass each job's `merge_excludes(job)` + `self._cancel_event` to `profile_directory`.
     - In `_resolve_source_bytes()`: NEVER block indefinitely (`if not future.done(): return last_known_or_0`). If `stats.get("total_bytes")` is present (from `RobocopyParser`), prefer it.
  4. **Context-aware robocopy threads (`sshsync/commands.py`):**
     - Allow per-job `"robocopy_threads"` override. Default to `ROBOCOPY_REMOVABLE_THREADS = 4` (or `8`) when `job.get("device_id")` is set, and `ROBOCOPY_THREADS = 16` otherwise.
- **Acceptance criteria:**
  - `profile_directory` skips `node_modules` and other excluded dirs and exits immediately when `cancel_event` is set.
  - `RobocopyParser` extracts total bytes from `Bytes : <Total> ...`.
  - `_run_job` never blocks on an unfinished `size_futures` walk.
  - Rclone job with prior history tunes concurrency without calling `profile_directory`.

---

### [x] T7: Throttled Immutable Events & Bounded WebSocket Queues
- **Depends on:** None
- **Files to modify:**
  - `sshsync/executor.py`
  - `sshsync/runner.py`
  - `sshsync/web/manager.py`
  - `tests/test_executor.py`, `tests/test_runner.py`, `tests/test_web.py`
- **Problem:**
  1. `stream_command` (`sshsync/executor.py:258-268`) calls `on_update` on every stdout line (6–10× per second per rclone lane), flooding `RunManager._publish` with unthrottled WebSocket frames.
  2. `_emit_job` (`sshsync/runner.py:182-183`) emits the live mutable `self.job_states[index]` dict across threads into FastAPI's event loop, risking concurrent-mutation races during JSON serialization.
  3. `RunManager._history` (`deque(maxlen=500)`) is flooded by `job_updated` events within ~60s, evicting all `log` / `run_started` / `checking_servers` events needed for late-join replay.
  4. Subscriber `asyncio.Queue()` in `RunManager.subscribe()` is unbounded.
- **Implementation steps:**
  1. In `sshsync/executor.py`:
     - Have `RcloneParser.feed` and `RobocopyParser.feed` return `True` if any stat field changed, `False` otherwise.
     - In `stream_command`, only invoke `on_update(dict(stats))` when `changed` is `True` (or `elapsed` changed by >= 1s).
  2. In `sshsync/runner.py`:
     - Snapshot an immutable copy in `_emit_job(index)`: `job_copy = {**state, "stats": dict(state["stats"])}`.
     - Coalesce/throttle `job_updated` emissions when `state["status"] == STATUS_RUNNING` to at most once every `0.25s` per job index (4 Hz), while ALWAYS emitting immediately on status transitions or final updates.
  3. In `sshsync/web/manager.py`:
     - Only append non-progress lifecycle/log events (`run_started`, `checking_servers`, `log`, `cancelled`, `run_finished`, `run_failed`, `queue_updated`) to `self._history` — never `job_updated` (since `snapshot.state.jobs` already carries the latest job states).
     - Use bounded subscriber queues: `asyncio.Queue(maxsize=256)`. On `asyncio.QueueFull` in `_publish`: if the incoming event is `job_updated`, drop it silently; if it is a lifecycle event, pop one oldest item and enqueue the lifecycle event.
     - Include `"elapsed_seconds": self._runner.elapsed` in `_public_state()` and `run_started` so **T8** can tick the clock locally.
- **Acceptance criteria:**
  - `RunManager._history` retains `log` and lifecycle events even after 1,000+ `job_updated` events.
  - Emitted `job_updated` dicts are detached copies (mutating `runner.job_states[0]["stats"]` after emit does not mutate previously emitted events).
  - Slow/unconsumed subscriber queues do not raise unhandled `QueueFull` or grow past `maxsize`.

---

### [x] T8: Event-Driven Dashboard State, Local Elapsed Clock & Filtered-Card Fix
- **Depends on:** **T7**
- **Files to modify:**
  - `sshsync/web/static/app.js`
  - `sshsync/web/manager.py` (if any small payload field is needed in `run_finished`)
- **Problem:**
  1. `app.js:1511-1520` polls `GET /api/status` every 1 second over HTTP during a run solely to update `#run-elapsed`.
  2. `run_finished` (`app.js:1455`) and `retireResult` (`app.js:369`) call `loadHistory()` for every single job in a run — firing `2 × (N + 1)` HTTP requests and rebuilding hidden History DOM tables even while the user is on the Dashboard tab.
  3. `updateJobCardFooter` (`app.js:1469-1480`) locates the DOM card by array index in unfiltered `state.jobs`, repainting the **wrong** job card whenever a device or status filter is active.
- **Implementation steps:**
  1. **Local elapsed clock (`app.js`):**
     - Remove the `setInterval(async () => { await api("/api/status"); ... }, 1000)` loop completely.
     - Track `state.runStartedPerfMs = performance.now() - (elapsedSeconds * 1000)` on `snapshot` (when `running`) and `run_started`.
     - Format elapsed locally in a pure 1-second `setInterval` (no network call) updating `#run-elapsed` and `[data-total=elapsed]` while `state.running` is `true`.
  2. **Eliminate history fetch storm (`app.js`):**
     - Mark `state.historyDirty = true` on `run_finished` instead of unconditionally fetching `/api/history?limit=200`.
     - Update `state.jobHistory[key]` in place on terminal `job_updated` / `run_finished` (for non-dry-run jobs: increment `runs`, `failures` if `FAIL`, update `last_ended_at = event.at`), so `retireResult` just deletes `state.live[selector]` and calls `renderJobs()` with **zero HTTP calls**.
     - Only call `loadHistory()` immediately if the History tab (`#view-history.is-active`) is currently open; otherwise load it lazily when the user clicks the History tab.
  3. **Fix filtered-card footer targeting (`app.js`):**
     - In `renderJobs()`, set `card.dataset.selector = job.selector`.
     - In `updateJobCardFooter(liveJob)`, find the card via `$(`#job-cards [data-card="job"][data-selector="${CSS.escape(liveJob.selector)}"]`)` instead of array index.
- **Acceptance criteria:**
  - Zero `GET /api/status` calls occur during a run (check browser Network tab / code inspection).
  - Finishing a 10-job run on the Dashboard tab triggers 0 `/api/history` requests until the user switches to the History tab.
  - With a device or status filter active, live progress updates repaint the matching job card's footer.

---

### [x] T9: Server-Side Cached Parallel Probe Service (SSH + `device_id`)
- **Depends on:** **T7**
- **Files to modify:**
  - `sshsync/commands.py`
  - `sshsync/runner.py`
  - `sshsync/web/app.py`
  - `sshsync/web/manager.py`
  - `sshsync/web/static/app.js`
  - `tests/test_web.py`, `tests/test_runner.py`
- **Problem:**
  1. `POST /api/servers/check` (`sshsync/web/app.py:161-190`) probes servers sequentially in a `for` loop (blocking up to `N × timeout`).
  2. Every open browser tab independently polls `POST /api/servers/check` every 60s (`app.js:1369-1375`), spawning redundant `ssh.exe` processes, and probe results are never cached on the server or reused by `SyncRunner`.
  3. Local `device_id`-pinned robocopy drives are never checked by the UI, so unplugged USB backup drives appear "Online" until a run skips them.
- **Implementation steps:**
  1. Create a lightweight `ProbeCache` / `ProbeService` (in `sshsync/commands.py` or `sshsync/web/manager.py`):
     - Probes requested servers **in parallel** using `ThreadPoolExecutor` (`check_server_ssh_access` + `measure_latency_ms` when reachable).
     - Caches `(online, reason, latency_ms, checked_at)` per server with a configurable TTL (default `45s`) and single-flight deduplication (concurrent callers for the same server await the in-flight probe).
     - Also provides `check_devices(jobs)` returning `device_id -> {mounted, drive, reason}` using `find_drive_for_device_id`.
     - Provides `invalidate(server_name)` so `SyncRunner` can immediately clear a cached "online" entry if an rclone transfer fails with a connection error.
  2. Wire into `sshsync/web/app.py` & `sshsync/web/manager.py`:
     - `POST /api/servers/check` uses `ProbeService` (with `force=True` when user clicks Check / Re-check, and broadcasts a `server_status_updated` event over WebSocket).
     - Include cached `server_status` (and `device_status`) in the WebSocket `snapshot` payload.
     - Run a single server-side background refresh task in FastAPI `lifespan` (only while at least 1 WebSocket subscriber is connected and no run is active, every 60s) that probes and broadcasts `server_status_updated`.
  3. Wire into `sshsync/runner.py`:
     - Accept an optional `probe_cache` argument on `SyncRunner.__init__`. In `_check_servers()`, reuse cached results younger than TTL (e.g. 30s) instead of re-spawning `ssh.exe`.
  4. Update `sshsync/web/static/app.js`:
     - Remove the client-side `AUTO_RECHECK_MS` `setInterval` loop.
     - Apply `server_status` from `snapshot` and `server_status_updated` WebSocket events.
     - Show an "Offline / Unplugged" badge on `device_id`-pinned robocopy job cards when their drive is not mounted.
- **Acceptance criteria:**
  - `POST /api/servers/check` with 3 servers runs probes concurrently (verified with a timing or concurrency test).
  - Multiple open tabs do not multiply `ssh.exe` invocations.
  - `SyncRunner` reuses fresh probe cache entries and skips redundant SSH checks.

---

### [x] T10: Lane-Aware Batch & Dynamic Job Scheduler
- **Depends on:** **T2, T7, T9**
- **Files to modify:**
  - `sshsync/planner.py`
  - `sshsync/web/manager.py`
  - `sshsync/web/app.py`
  - `sshsync/web/static/app.js`
  - `tests/test_planner.py`, `tests/test_web.py`
- **Problem:**
  1. `requestRunAll` (`sshsync/web/static/app.js:1256`) converts "Run all enabled" into `N` separate 1-job items (`pending.map(s => ({ selectors: [s], dry_run }))`), forcing `RunManager` to execute every job **strictly serially** — completely negating `SyncRunner`'s parallel lanes, cross-lane dependency ordering, and shared rclone configs.
  2. Clicking Play on two disjoint jobs (e.g. one `robocopy` job and one `rclone:NAS` job) queues the second job behind the first instead of running it in its own lane.
  3. `planner._job_io_paths` (`sshsync/planner.py:62-79`) uses raw `job.get("destination")` instead of `resolve_device_destination(job)`, missing path overlaps when a `device_id` drive mounts on a different letter.
- **Implementation steps:**
  1. **Device-resolved planning (`sshsync/planner.py`):**
     - Accept an optional `resolve_destination=None` callable in `build_job_dependencies(jobs, lanes, servers_by_name, resolve_destination=None)` (defaulting to raw `job.get("destination")` so `planner.py` stays pure/IO-free in unit tests).
     - Pass `resolve_device_destination` from `SyncRunner` when computing dependencies.
  2. **Batch "Run all" (`sshsync/web/static/app.js`):**
     - In `requestRunAll()`, submit a **single** run item `{ selectors: pending, dry_run: dryRun }` (instead of `N` single-job items) when idle, so `SyncRunner` schedules the entire wave across parallel lanes with dependency ordering.
  3. **Lane-aware concurrent scheduling in `RunManager` (`sshsync/web/manager.py`):**
     - Refactor `RunManager` so that when a run is already active and new job(s) are submitted:
       - Compute each incoming job's lane (`("robocopy", "")` or `("rclone", server)`) and normalized `(read, write)` local I/O paths via `planner`.
       - If an incoming job's lane is idle AND its local I/O paths do not overlap any currently active job, start it immediately in its own lane worker; otherwise park it in the pending queue with its conflict dependencies and promote it as soon as the conflicting lane/job finishes.
     - Keep `POST /api/cancel` stopping all active lane workers and clearing the pending queue.
- **Edge cases:**
  - Submitting a job that is already active or queued must still be deduplicated (no double-execution).
  - If a `robocopy` job writing `D:/Backup/Docs` is running and the user clicks Play on an `rclone` job reading `D:/Backup/Docs`, `paths_overlap` must hold the `rclone` job in the queue until the `robocopy` job finishes (and skip it if `robocopy` fails, per **T2**).
- **Acceptance criteria:**
  - Clicking "Run all" in the web UI runs `robocopy`, `rclone:NAS`, and `rclone:Laptop` lanes concurrently in a single run.
  - Clicking Play on a `robocopy` job and an unrelated `rclone` job runs both concurrently; clicking Play on a conflicting `rclone` job waits for the `robocopy` job to finish.
  - `tests/test_planner.py` verifies `resolve_destination` detects overlap when a `device_id` remaps drive letters.
