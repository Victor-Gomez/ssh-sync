"""The sync engine: plans, executes and reports on a set of jobs.

`SyncRunner` owns everything about running a batch of jobs and knows nothing
about how progress is displayed. It emits plain-dict events instead, which the
CLI renders as a Rich table and the web app forwards over a WebSocket.
"""

import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as wait_for_futures
from contextlib import nullcontext

from .commands import (
    RemoteWebDAVServer,
    build_job_command,
    check_local_device_access,
    check_server_ssh_access,
    compute_rclone_concurrency,
    create_temp_rclone_config,
    create_temp_webdav_rclone_config,
    measure_latency_ms,
    merge_excludes,
    resolve_device_destination,
    server_transport,
    webdav_root_and_relpath,
)
from .config import job_selector
from .executor import new_stats, stream_command
from .locks import RunLock
from .logs import LOG_ERROR_LINES, LOG_TAIL_LINES, write_failure_log
from .paths import RUN_LOCK_PATH
from .planner import build_job_dependencies, build_job_lanes, required_rclone_servers
from .stats import append_job_stats, summarize
from .utils import (
    expand_path,
    format_elapsed,
    is_failed_exit_code,
    profile_directory,
)

# Source trees usually live on different physical drives, so measuring a few at
# once is faster than walking them one after another.
MAX_SIZING_WORKERS = 4

# Cap the pre-sync profiling walk used to tune rclone concurrency. Past this many
# files the tuning is already saturated (see compute_rclone_concurrency), so the
# rest of the walk would only delay the job it is meant to speed up.
CONCURRENCY_FILE_CAP = 25_000

# How often a lane checks whether the job it depends on has finished. Polling
# beats a blocking wait because an untimed lock acquire is not interruptible by
# Ctrl+C on Windows.
DEPENDENCY_POLL_SECONDS = 0.25

# Grace period after process.terminate() before escalating to process.kill().
TERMINATE_GRACE_SECONDS = 5.0

# Throttle repeated RUNNING job_updated events to 4 Hz while always emitting
# status transitions and final updates immediately.
JOB_EMIT_INTERVAL_SECONDS = 0.25

STATUS_PENDING = "PENDING"
STATUS_RUNNING = "RUNNING"
STATUS_OK = "OK"
STATUS_FAIL = "FAIL"
STATUS_SKIPPED = "SKIPPED"
STATUS_CANCELLED = "CANCELLED"


def initial_job_state(index, job):
    """Build the starting display state for one job.

    `index` is the position within this run, not within the config; `selector`
    is the stable identity, which is what the web UI matches its cards against.
    """
    job_type = str(job.get("type", ""))
    return {
        "index": index,
        "selector": job_selector(job),
        "name": str(job.get("name", "default")),
        "type": job_type,
        "server": (
            str(job.get("server", "")) if job_type.lower() == "rclone" else "local"
        ),
        "source": str(job.get("source", "")),
        "destination": str(job.get("destination", "")),
        # Filled in by the background sizing pass; None renders as "...".
        "source_bytes": None,
        "status": STATUS_PENDING,
        "stats": new_stats(),
    }


class RunResult:
    """Outcome of a completed run."""

    def __init__(
        self,
        job_states,
        failures,
        lane_errors,
        offline_servers,
        log_paths,
        unavailable_devices=None,
    ):
        self.job_states = job_states
        self.failures = failures
        self.lane_errors = lane_errors
        self.offline_servers = offline_servers
        self.log_paths = log_paths
        self.unavailable_devices = list(unavailable_devices or [])

    @property
    def ok(self):
        """Report whether every job that ran succeeded."""
        return not self.failures and not self.lane_errors

    def summary(self):
        """Build a one-line human summary of the run."""
        if self.lane_errors:
            details = "; ".join(str(error) for error in self.lane_errors)
            return f"{len(self.lane_errors)} sync lane(s) errored: {details}"
        if self.failures:
            details = ", ".join(f"{name} (exit {code})" for name, code in self.failures)
            return f"{len(self.failures)} sync job(s) failed: {details}"
        return f"{len(self.job_states)} job(s) completed successfully."

    def to_dict(self):
        """Render the result as JSON-serializable data."""
        return {
            "ok": self.ok,
            "summary": self.summary(),
            "jobs": self.job_states,
            "failures": [
                {"name": name, "exit_code": code} for name, code in self.failures
            ],
            "lane_errors": [str(error) for error in self.lane_errors],
            "offline_servers": self.offline_servers,
            "unavailable_devices": [
                {"name": name, "reason": reason}
                for name, reason in self.unavailable_devices
            ],
            "log_paths": sorted(self.log_paths),
        }


_UNSET_LOCK = object()


class SyncRunner:
    """Run a selection of sync jobs with lane parallelism and live events."""

    def __init__(
        self,
        config,
        jobs,
        dry_run=False,
        on_event=None,
        lock_path=_UNSET_LOCK,
        probe_cache=None,
    ):
        self.config = config
        self.jobs = list(jobs)
        self.dry_run = bool(dry_run)
        self._on_event = on_event
        self._lock_path = RUN_LOCK_PATH if lock_path is _UNSET_LOCK else lock_path
        self._probe_cache = probe_cache

        self.servers_by_name = {
            server.get("name"): server for server in config.get("servers", [])
        }
        self.job_states = [
            initial_job_state(index, job) for index, job in enumerate(self.jobs)
        ]

        self.started_at = None
        self._cancel_event = threading.Event()
        self._active_processes = set()
        self._process_lock = threading.Lock()
        self._failures = []
        self._log_paths = set()
        self._failures_lock = threading.Lock()
        # Latency is a per-server property, so probe each server once and reuse
        # the reading across all of its jobs.
        self._latency_ms = {}
        self._latency_lock = threading.Lock()
        self._emit_lock = threading.Lock()
        self._last_job_emit = {}
        self._last_job_status = {}
        self._webdav_servers = []

    # -- events ------------------------------------------------------------

    def set_listener(self, callback):
        """Attach (or clear, with None) the callback receiving run events."""
        self._on_event = callback

    def emit(self, event_type, **payload):
        """Send an event to the listener, if any.

        Listener failures are swallowed: a broken UI must not abort a sync that
        is midway through writing files.
        """
        if self._on_event is None:
            return
        try:
            self._on_event({"type": event_type, **payload})
        except Exception:
            pass

    def _emit_job(self, index):
        state = self.job_states[index]
        status = state["status"]
        now = time.monotonic()
        with self._emit_lock:
            prev_status = self._last_job_status.get(index)
            last_emit = self._last_job_emit.get(index)
            if (
                status == STATUS_RUNNING
                and prev_status == STATUS_RUNNING
                and last_emit is not None
                and (now - last_emit) < JOB_EMIT_INTERVAL_SECONDS
            ):
                return
            self._last_job_status[index] = status
            self._last_job_emit[index] = now
            job_copy = {**state, "stats": dict(state["stats"])}
        self.emit("job_updated", index=index, job=job_copy)

    @property
    def elapsed(self):
        """Seconds since the run started, or 0 before it does."""
        if self.started_at is None:
            return 0.0
        return time.monotonic() - self.started_at

    @property
    def elapsed_text(self):
        """Formatted total run time."""
        return format_elapsed(self.elapsed)

    # -- cancellation ------------------------------------------------------

    def cancel(self):
        """Stop the run and terminate any backend processes still executing."""
        self._cancel_event.set()
        with self._process_lock:
            processes = list(self._active_processes)
        for process in processes:
            self._terminate(process)
        if processes:
            self._schedule_kill(processes)
        self.emit("cancelled")

    @property
    def cancelled(self):
        """Report whether cancellation has been requested."""
        return self._cancel_event.is_set()

    @staticmethod
    def _terminate(process):
        try:
            process.terminate()
        except OSError:
            pass

    @staticmethod
    def _kill_lingering(processes):
        for process in processes:
            try:
                poll = getattr(process, "poll", None)
                if poll is None or poll() is None:
                    process.kill()
            except (OSError, AttributeError):
                pass

    def _schedule_kill(self, processes):
        timer = threading.Timer(
            TERMINATE_GRACE_SECONDS, self._kill_lingering, args=(list(processes),)
        )
        timer.daemon = True
        timer.start()

    def _track_process(self, process, running):
        with self._process_lock:
            if not running:
                self._active_processes.discard(process)
                return
            self._active_processes.add(process)
            cancelled = self._cancel_event.is_set()
        if cancelled:
            # Cancellation raced the process start; stop it immediately.
            self._terminate(process)
            self._schedule_kill([process])

    # -- run ---------------------------------------------------------------

    def run(self):
        """Execute every selected job and return a `RunResult`."""
        lock_ctx = (
            RunLock(self._lock_path) if self._lock_path is not None else nullcontext()
        )
        with lock_ctx:
            return self._run_locked()

    def _run_locked(self):
        """Execute every selected job while holding the cross-process run lock."""
        self.started_at = time.monotonic()
        self.emit(
            "run_started",
            jobs=[{**s, "stats": dict(s["stats"])} for s in self.job_states],
            dry_run=self.dry_run,
            elapsed_seconds=self.elapsed,
        )

        offline_servers = self._check_servers()
        unavailable_devices = self._check_local_devices()
        runnable = self._mark_offline_jobs(offline_servers, unavailable_devices)

        if not runnable:
            return self._finish(offline_servers, unavailable_devices=unavailable_devices)

        rclone_configs = {}
        try:
            rclone_configs = self._create_rclone_configs(runnable)
        except BaseException:
            self._cleanup_rclone_configs(rclone_configs)
            raise
        size_executor, size_futures = self._start_source_sizing()

        lanes = build_job_lanes(self.jobs)
        dependencies = build_job_dependencies(
            self.jobs,
            lanes,
            self.servers_by_name,
            resolve_destination=resolve_device_destination,
        )
        done_events = [threading.Event() for _ in self.jobs]
        lane_errors = []

        lane_executor = ThreadPoolExecutor(
            max_workers=max(1, len(lanes)), thread_name_prefix="lane"
        )
        try:
            pending = {
                lane_executor.submit(
                    self._run_lane,
                    indexes,
                    dependencies,
                    done_events,
                    rclone_configs,
                    size_futures,
                    set(runnable),
                )
                for indexes in lanes.values()
            }
            # Poll rather than block indefinitely so Ctrl+C is delivered
            # promptly on Windows.
            while pending:
                done, pending = wait_for_futures(pending, timeout=DEPENDENCY_POLL_SECONDS)
                for future in done:
                    error = future.exception()
                    if error is not None:
                        lane_errors.append(error)
        except BaseException:
            self.cancel()
            raise
        finally:
            lane_executor.shutdown(wait=True)
            size_executor.shutdown(wait=False, cancel_futures=True)
            self._cleanup_rclone_configs(rclone_configs)

        return self._finish(
            offline_servers, lane_errors, unavailable_devices=unavailable_devices
        )

    def _finish(self, offline_servers, lane_errors=None, unavailable_devices=None):
        device_reasons = [
            (str(self.jobs[index].get("name", "default")), reason)
            for index, reason in sorted((unavailable_devices or {}).items())
        ]
        result = RunResult(
            self.job_states,
            list(self._failures),
            list(lane_errors or []),
            offline_servers,
            set(self._log_paths),
            unavailable_devices=device_reasons,
        )
        self.emit("run_finished", result=result.to_dict(), elapsed=self.elapsed_text)
        return result

    # -- setup phases ------------------------------------------------------

    def _check_servers(self):
        """Probe every server the selected rclone jobs need, in parallel."""
        server_names = required_rclone_servers(self.jobs)
        for name in server_names:
            if name not in self.servers_by_name:
                raise RuntimeError(f"Unknown server '{name}' referenced by rclone jobs.")

        if not server_names:
            return {}

        self.emit("checking_servers", servers=server_names)

        offline = {}
        if self._probe_cache is not None:
            results = self._probe_cache.probe_servers(
                [self.servers_by_name[name] for name in server_names],
                max_age=30.0,
            )
            for res in results:
                name = res["name"]
                if res["online"]:
                    with self._latency_lock:
                        self._latency_ms[name] = res["latency_ms"]
                else:
                    offline[name] = res["reason"]
                    self.emit(
                        "log",
                        level="warning",
                        message=f"Server '{name}' is offline: {res['reason']}",
                    )
            return offline

        with ThreadPoolExecutor(
            max_workers=len(server_names), thread_name_prefix="ssh-check"
        ) as pool:
            futures = {
                name: pool.submit(self._probe_server, self.servers_by_name[name])
                for name in server_names
            }
            for name, future in futures.items():
                reachable, reason, latency = future.result()
                if reachable:
                    # Cache latency now, alongside the reachability check, so no
                    # job pays a probe on its own critical path.
                    with self._latency_lock:
                        self._latency_ms[name] = latency
                else:
                    offline[name] = reason
                    self.emit(
                        "log",
                        level="warning",
                        message=f"Server '{name}' is offline: {reason}",
                    )

        return offline

    @staticmethod
    def _probe_server(server):
        """Check reachability and, if up, measure latency in one pooled task.

        Returns `(reachable, reason, latency_ms)`; latency is `None` when the
        server is offline (nothing to probe) or the reading fails.
        """
        reachable, reason = check_server_ssh_access(server)
        latency = measure_latency_ms(server) if reachable else None
        return reachable, reason, latency

    def _check_local_devices(self):
        """Verify device_id-pinned robocopy jobs against their mounted target drive."""
        unavailable = {}
        for index, job in enumerate(self.jobs):
            if str(job.get("type", "")).lower() != "robocopy":
                continue
            if not str(job.get("device_id") or "").strip():
                continue
            allowed, reason = check_local_device_access(job)
            if not allowed:
                unavailable[index] = reason
                job_name = str(job.get("name", "default"))
                self.emit(
                    "log",
                    level="warning",
                    message=f"Job '{job_name}' skipped: {reason}",
                )
        return unavailable

    def _mark_offline_jobs(self, offline_servers, unavailable_devices=None):
        """Mark jobs on unreachable servers or mismatched devices as skipped."""
        unavailable = unavailable_devices or {}
        runnable = []
        for index, job in enumerate(self.jobs):
            is_offline = (
                str(job.get("type", "")).lower() == "rclone"
                and str(job.get("server", "")) in offline_servers
            )
            if is_offline:
                state = self.job_states[index]
                state["status"] = STATUS_SKIPPED
                state["stats"]["last_error"] = offline_servers[str(job.get("server"))]
                self._emit_job(index)
            elif index in unavailable:
                state = self.job_states[index]
                state["status"] = STATUS_SKIPPED
                state["stats"]["last_error"] = unavailable[index]
                self._emit_job(index)
            else:
                runnable.append(index)
        return runnable

    def _create_rclone_configs(self, runnable_indexes):
        """Write one temporary rclone config per server (or WebDAV root) used."""
        configs = {}
        failed_webdav = set()
        for index in runnable_indexes:
            job = self.jobs[index]
            if str(job.get("type", "")).lower() != "rclone":
                continue
            server_name = job.get("server")
            server = self.servers_by_name.get(server_name)
            if not server:
                raise RuntimeError(
                    f"Job '{job.get('name')}' references unknown server '{server_name}'."
                )
            if server_transport(server, job) == "webdav":
                serve_root, _ = webdav_root_and_relpath(job.get("destination", ""))
                key = (server_name, serve_root)
                if key in failed_webdav or key in configs:
                    continue
                webdav = RemoteWebDAVServer(
                    server, serve_root, port_offset=len(self._webdav_servers)
                )
                try:
                    url, user, obscured = webdav.start()
                except Exception as exc:
                    failed_webdav.add(key)
                    self.emit(
                        "log",
                        level="warning",
                        message=(
                            f"{exc} Falling back to SFTP for "
                            f"'{server_name}' ({serve_root})."
                        ),
                    )
                    if server_name not in configs:
                        configs[server_name] = create_temp_rclone_config(server)
                    continue
                self._webdav_servers.append(webdav)
                self.emit(
                    "log",
                    level="info",
                    message=(
                        f"Started ephemeral WebDAV for '{server_name}' ({serve_root}) "
                        f"at {url}"
                    ),
                )
                configs[key] = create_temp_webdav_rclone_config(url, user, obscured)
            else:
                if server_name in configs:
                    continue
                configs[server_name] = create_temp_rclone_config(server)
        return configs

    def _cleanup_rclone_configs(self, configs):
        """Delete generated rclone configs and stop any ephemeral WebDAV servers."""
        for path in configs.values():
            try:
                os.remove(path)
            except OSError:
                pass
        for webdav in self._webdav_servers:
            try:
                webdav.stop()
            except Exception:
                pass
        self._webdav_servers.clear()

    def _start_source_sizing(self):
        """Measure rclone source tree sizes in the background.

        Robocopy reports its own total bytes directly, so only rclone jobs
        need a background walk. The figure is advisory, so jobs never wait on it.
        """
        executor = ThreadPoolExecutor(
            max_workers=MAX_SIZING_WORKERS, thread_name_prefix="sizer"
        )
        futures = {}

        def on_ready(source, future):
            try:
                value = int(future.result())
            except Exception:
                value = 0
            for state in self.job_states:
                if state["type"] != "robocopy" and state["source"] == source:
                    state["source_bytes"] = value
                    self._emit_job(state["index"])

        for index, state in enumerate(self.job_states):
            if state["type"] == "robocopy":
                continue
            source = state["source"]
            if source in futures:
                continue
            dirnames, filenames = merge_excludes(self.jobs[index])
            future = executor.submit(
                lambda path=source, dn=dirnames, fn=filenames: profile_directory(
                    expand_path(path),
                    exclude_dirnames=dn,
                    exclude_filenames=fn,
                    cancel_event=self._cancel_event,
                )[1]
            )
            future.add_done_callback(lambda done, source=source: on_ready(source, done))
            futures[source] = future

        return executor, futures

    @staticmethod
    def _resolve_source_bytes(futures, source, stats=None, fallback=0):
        """Return source bytes without blocking on an unfinished walk."""
        if stats and stats.get("total_bytes"):
            return int(stats["total_bytes"])
        future = futures.get(source)
        if future is None or not future.done():
            return int(fallback or 0)
        try:
            return int(future.result())
        except Exception:
            return int(fallback or 0)

    # -- execution ---------------------------------------------------------

    def _run_lane(
        self, indexes, dependencies, done_events, rclone_configs, size_futures, runnable
    ):
        """Run one lane's jobs sequentially, honouring cross-lane dependencies."""
        try:
            for index in indexes:
                if index not in runnable:
                    done_events[index].set()
                    continue
                ok, reason = self._wait_for_dependencies(dependencies[index], done_events)
                if self.cancelled:
                    return
                if not ok:
                    state = self.job_states[index]
                    state["status"] = STATUS_SKIPPED
                    state["stats"]["last_error"] = reason
                    self._emit_job(index)
                    self.emit(
                        "log",
                        level="warning",
                        message=f"Skipping job '{state['name']}': {reason}",
                    )
                    done_events[index].set()
                    continue
                try:
                    self._run_job(index, rclone_configs, size_futures)
                finally:
                    done_events[index].set()
        finally:
            # Never leave another lane waiting on a job this lane will not reach.
            for index in indexes:
                done_events[index].set()

    def _wait_for_dependencies(self, dependency_indexes, done_events):
        """Block until prerequisites finish; return `(ok, reason)`."""
        for index in dependency_indexes:
            while not done_events[index].wait(DEPENDENCY_POLL_SECONDS):
                if self.cancelled:
                    return False, "cancelled"
            dep_state = self.job_states[index]
            dep_status = dep_state["status"]
            if dep_status in (STATUS_FAIL, STATUS_CANCELLED, STATUS_SKIPPED):
                dep_name = dep_state.get("name", str(index))
                return (
                    False,
                    f"Prerequisite job '{dep_name}' did not succeed ({dep_status}).",
                )
        return True, ""

    def _server_latency_ms(self, server_name):
        """Round-trip time to a server, probed once and cached for the run."""
        with self._latency_lock:
            if server_name in self._latency_ms:
                return self._latency_ms[server_name]

        server = self.servers_by_name.get(server_name)
        latency = measure_latency_ms(server) if server else None

        with self._latency_lock:
            self._latency_ms[server_name] = latency
        return latency

    def _rclone_concurrency(self, job):
        """Compute `(transfers, checkers)` for an rclone job at run time.

        Returns `(None, None)` for non-rclone jobs so the builder keeps its own
        defaults. A job may pin explicit `transfers`/`checkers` in config, which
        skips profiling entirely.
        """
        if str(job.get("type", "")).lower() != "rclone":
            return None, None
        if job.get("transfers") or job.get("checkers"):
            return job.get("transfers"), job.get("checkers")

        file_count = None
        total_bytes = None
        job_key = (
            str(job.get("name", "")),
            "rclone",
            str(job.get("server", "")),
        )
        try:
            summary = summarize()
            for entry in summary.get("jobs", []):
                if (
                    entry.get("name"),
                    entry.get("type"),
                    entry.get("server"),
                ) == job_key:
                    if (
                        entry.get("last_checks_total", 0) > 0
                        and entry.get("last_source_bytes", 0) > 0
                    ):
                        file_count = int(entry["last_checks_total"])
                        total_bytes = int(entry["last_source_bytes"])
                    break
        except Exception:
            pass

        if file_count is None or total_bytes is None:
            source = expand_path(str(job.get("source", "")))
            dirnames, filenames = merge_excludes(job)
            file_count, total_bytes = profile_directory(
                source,
                file_cap=CONCURRENCY_FILE_CAP,
                exclude_dirnames=dirnames,
                exclude_filenames=filenames,
                cancel_event=self._cancel_event,
            )
        latency = self._server_latency_ms(job.get("server"))
        transfers, checkers = compute_rclone_concurrency(file_count, total_bytes, latency)

        capped = "+" if file_count >= CONCURRENCY_FILE_CAP else ""
        latency_text = f"{latency:.0f}ms" if latency is not None else "unknown"
        self.emit(
            "log",
            level="info",
            message=(
                f"Job '{job.get('name')}' tuned rclone: {file_count}{capped} files, "
                f"{latency_text} latency -> --transfers={transfers} "
                f"--checkers={checkers}"
            ),
        )
        return transfers, checkers

    def _run_job(self, index, rclone_configs, size_futures):
        """Execute a single job and record its outcome."""
        job = self.jobs[index]
        state = self.job_states[index]
        job_name = state["name"]

        state["status"] = STATUS_RUNNING
        self._emit_job(index)

        transfers, checkers = self._rclone_concurrency(job)
        server_name = job.get("server")
        server = self.servers_by_name.get(server_name)
        transport = server_transport(server, job) if server else "sftp"
        if transport == "webdav":
            serve_root, _ = webdav_root_and_relpath(job.get("destination", ""))
            rclone_cfg = rclone_configs.get((server_name, serve_root))
            if rclone_cfg is None:
                transport = "sftp"
                rclone_cfg = rclone_configs.get(server_name)
        else:
            rclone_cfg = rclone_configs.get(server_name)

        extra_kwargs = {"transport": transport} if transport != "sftp" else {}
        command, parser_mode = build_job_command(
            job,
            rclone_config_path=rclone_cfg,
            dry_run=self.dry_run,
            transfers=transfers,
            checkers=checkers,
            **extra_kwargs,
        )

        def on_update(current_stats):
            state["stats"] = current_stats
            self._emit_job(index)

        tail_lines = deque(maxlen=LOG_TAIL_LINES)
        error_lines = deque(maxlen=LOG_ERROR_LINES)
        exit_code, stats = stream_command(
            command,
            on_update=on_update,
            parser_mode=parser_mode,
            on_process=self._track_process,
            line_buffer=tail_lines,
            error_buffer=error_lines,
        )
        state["stats"] = stats
        if stats.get("total_bytes"):
            state["source_bytes"] = int(stats["total_bytes"])

        if self.cancelled:
            state["status"] = STATUS_CANCELLED
            self._emit_job(index)
            return

        if is_failed_exit_code(parser_mode, exit_code):
            state["status"] = STATUS_FAIL
            if self._probe_cache is not None and parser_mode == "rclone":
                self._probe_cache.invalidate(job.get("server"))
            log_path = write_failure_log(
                job_name,
                state["server"],
                command,
                exit_code,
                stats,
                list(tail_lines),
                list(error_lines),
            )
            with self._failures_lock:
                self._failures.append((job_name, exit_code))
                if log_path is not None:
                    self._log_paths.add(str(log_path))
        else:
            state["status"] = STATUS_OK

        append_job_stats(
            job=job,
            stats=stats,
            status=state["status"],
            exit_code=exit_code,
            source_bytes=self._resolve_source_bytes(
                size_futures,
                state["source"],
                stats=stats,
                fallback=state.get("source_bytes", 0),
            ),
            dry_run=self.dry_run,
        )

        self._emit_job(index)
