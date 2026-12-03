"""Bridges the thread-based `SyncRunner` to the async web layer.

`SyncRunner` blocks and emits events from worker threads, while FastAPI serves
requests on an event loop. `RunManager` owns that boundary: it runs one sync at
a time in a background thread, keeps the latest state so a browser opening
mid-run sees the whole picture, and hands events to subscribers on the loop.

It also owns the run queue. Only one run happens at a time — two would race
over the same destination trees — so extra run requests are parked in an
in-memory queue and promoted automatically as each run ends. The queue lives
on the server, so it survives a browser reload or a closed tab; every client
sees the same pending list over the WebSocket.
"""

import asyncio
import threading
from collections import deque
from datetime import datetime, timezone

from ..commands import ProbeService, resolve_device_destination
from ..config import ConfigError, job_selector, load_config, select_jobs
from ..locks import RunLock
from ..paths import RUN_LOCK_PATH
from ..planner import job_io_paths, job_lane, paths_overlap
from ..runner import SyncRunner

# Events retained for clients that connect mid-run, so a late browser can
# replay recent activity instead of showing a blank screen.
EVENT_HISTORY_LIMIT = 500
SUBSCRIBER_QUEUE_SIZE = 256


def _enqueue_event(queue, event):
    """Push `event` onto a bounded subscriber queue without raising QueueFull."""
    try:
        queue.put_nowait(event)
    except asyncio.QueueFull:
        if event.get("type") == "job_updated":
            return
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            pass


def _timestamp():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


_UNSET_LOCK = object()


class RunManager:
    """Owns active sync runs and fans their events out to WebSockets."""

    def __init__(self, loop=None, probe_service=None, lock_path=_UNSET_LOCK):
        self._loop = loop
        self._lock = threading.Lock()
        self.probe_service = probe_service or ProbeService()
        self._lock_path = RUN_LOCK_PATH if lock_path is _UNSET_LOCK else lock_path
        self._run_lock = None
        self._runner = None
        self._thread = None
        self._active_runs = {}
        self._run_seq = 0
        self._subscribers = set()
        self._history = deque(maxlen=EVENT_HISTORY_LIMIT)
        # Runs waiting their turn: each is {"id", "selectors", "dry_run"}. The
        # front of the list starts the moment no run is in progress.
        self._queue = []
        self._queue_seq = 0
        # Selectors of the run happening right now, so a job already running
        # cannot also be queued behind itself.
        self._active_selectors = set()
        self._state = {
            "running": False,
            "dry_run": False,
            "started_at": None,
            "finished_at": None,
            "elapsed_seconds": 0.0,
            "jobs": [],
            "result": None,
            "error": None,
        }

    def bind_loop(self, loop):
        """Record the event loop that owns the subscriber queues."""
        self._loop = loop

    # -- subscriptions -----------------------------------------------------

    def subscribe(self):
        """Register a queue receiving future events; returns `(queue, snapshot)`."""
        queue = asyncio.Queue(maxsize=SUBSCRIBER_QUEUE_SIZE)
        device_status = {}
        try:
            config = load_config()
            device_status = self.probe_service.check_devices(config["sync_jobs"])
        except Exception:
            pass
        with self._lock:
            self._subscribers.add(queue)
            state = self._public_state()
            state["device_status"] = device_status
            snapshot = {
                "type": "snapshot",
                "state": state,
                "events": list(self._history),
            }
        return queue, snapshot

    @property
    def has_subscribers(self):
        """Report whether any WebSocket client is currently connected."""
        with self._lock:
            return bool(self._subscribers)

    def unsubscribe(self, queue):
        """Drop a subscriber queue."""
        with self._lock:
            self._subscribers.discard(queue)

    def _publish(self, event):
        """Deliver an event to every subscriber, from any thread.

        Must be called without `self._lock` held: it takes the lock itself, and
        the lock is not reentrant.
        """
        event = {"at": _timestamp(), **event}
        with self._lock:
            if event.get("type") != "job_updated":
                self._history.append(event)
            queues = list(self._subscribers)
            loop = self._loop

        if loop is None:
            return
        for queue in queues:
            # The runner emits from worker threads, so hop back to the loop.
            loop.call_soon_threadsafe(_enqueue_event, queue, event)

    # -- state -------------------------------------------------------------

    def _queue_public(self):
        """A copy of the queue safe to hand outside the lock."""
        return [dict(entry) for entry in self._queue]

    def _public_state(self):
        state = dict(self._state)
        state["queue"] = self._queue_public()
        state["server_status"] = self.probe_service.snapshot_servers()
        if self._active_runs:
            jobs = []
            for active in self._active_runs.values():
                for j in active["runner"].job_states:
                    jobs.append(
                        {**j, "stats": dict(j["stats"])} if "stats" in j else dict(j)
                    )
            state["jobs"] = jobs
            if self._runner is not None:
                state["elapsed"] = self._runner.elapsed_text
                state["elapsed_seconds"] = getattr(self._runner, "elapsed", 0.0)
        elif self._runner is not None:
            state["jobs"] = [
                {**j, "stats": dict(j["stats"])} if "stats" in j else dict(j)
                for j in self._runner.job_states
            ]
            state["elapsed"] = self._runner.elapsed_text
            state["elapsed_seconds"] = getattr(self._runner, "elapsed", 0.0)
        return state

    @property
    def state(self):
        """A JSON-serializable snapshot of the current or last run."""
        with self._lock:
            return self._public_state()

    @property
    def is_running(self):
        """Report whether a run is currently in progress."""
        with self._lock:
            return self._state["running"]

    # -- launching ---------------------------------------------------------

    @staticmethod
    def _candidate_footprint(config, jobs):
        """Compute `(lanes, io_paths)` for a candidate list of jobs."""
        servers_by_name = {
            server.get("name"): server for server in config.get("servers", [])
        }
        lanes = {job_lane(job) for job in jobs}
        io_paths = [
            job_io_paths(
                job, servers_by_name, resolve_destination=resolve_device_destination
            )
            for job in jobs
        ]
        return lanes, io_paths

    def _conflicts_with_active_locked(self, candidate_lanes, candidate_io_paths):
        """Return True if any active run shares a lane or overlaps local I/O paths."""
        for active in self._active_runs.values():
            if candidate_lanes & active["lanes"]:
                return True
            for c_read, c_write in candidate_io_paths:
                for a_read, a_write in active["io_paths"]:
                    if (
                        paths_overlap(a_write, c_read)
                        or paths_overlap(a_write, c_write)
                        or paths_overlap(a_read, c_write)
                    ):
                        return True
        return False

    def _try_acquire_run_lock_locked(self):
        if (
            not self._active_runs
            and self._lock_path is not None
            and self._run_lock is None
        ):
            self._run_lock = RunLock(self._lock_path).acquire()

    def _release_run_lock_locked(self):
        if not self._active_runs and self._run_lock is not None:
            self._run_lock.release()
            self._run_lock = None

    def _build_and_register_locked(self, config, jobs, dry_run):
        """Wire up a runner for `jobs` and register it as an active lane run.

        Returns the not-yet-started thread; the caller starts it once the lock
        is released. Assumes `self._lock` is held.
        """
        self._try_acquire_run_lock_locked()
        self._run_seq += 1
        run_id = self._run_seq
        runner = SyncRunner(
            config,
            jobs,
            dry_run=dry_run,
            on_event=self._publish,
            lock_path=None,
            probe_cache=self.probe_service,
        )
        lanes, io_paths = self._candidate_footprint(config, jobs)
        selectors = {job_selector(job) for job in jobs}
        thread = threading.Thread(
            target=self._run,
            args=(run_id, runner),
            name=f"sync-run-{run_id}",
            daemon=True,
        )
        self._active_runs[run_id] = {
            "id": run_id,
            "runner": runner,
            "thread": thread,
            "lanes": lanes,
            "io_paths": io_paths,
            "selectors": selectors,
        }
        self._runner = runner
        self._thread = thread
        self._active_selectors |= selectors
        self._state.update(
            running=True,
            dry_run=bool(dry_run),
            started_at=self._state["started_at"] or _timestamp(),
            finished_at=None,
            jobs=runner.job_states,
            result=None,
            error=None,
        )
        return thread

    def _launch_ready_locked(self, config):
        """Promote any queued entries whose lane and local paths are now free."""
        threads = []
        remaining = []
        for entry in self._queue:
            try:
                jobs = select_jobs(config, entry["selectors"])
            except ConfigError:
                jobs = []
            if not jobs:
                continue
            lanes, io_paths = self._candidate_footprint(config, jobs)
            if not self._conflicts_with_active_locked(lanes, io_paths):
                threads.append(
                    self._build_and_register_locked(config, list(jobs), entry["dry_run"])
                )
            else:
                remaining.append(entry)
        self._queue = remaining
        return threads

    # -- control -----------------------------------------------------------

    def submit(self, items):
        """Run or queue a batch of run requests with lane-aware concurrency."""
        config = load_config()
        resolved = []
        for item in items:
            selectors = item.get("selectors") or None
            jobs = select_jobs(config, selectors)
            resolved.append((list(jobs), bool(item.get("dry_run", False))))

        threads = []
        with self._lock:
            taken = set(self._active_selectors)
            for entry in self._queue:
                taken.update(entry["selectors"])

            for jobs, dry_run in resolved:
                selectors = [job_selector(job) for job in jobs]
                if any(selector in taken for selector in selectors):
                    continue
                lanes, io_paths = self._candidate_footprint(config, jobs)
                if not self._conflicts_with_active_locked(lanes, io_paths):
                    threads.append(self._build_and_register_locked(config, jobs, dry_run))
                else:
                    self._queue_seq += 1
                    self._queue.append(
                        {
                            "id": self._queue_seq,
                            "selectors": selectors,
                            "dry_run": dry_run,
                        }
                    )
                taken.update(selectors)

            queue_snapshot = self._queue_public()

        self._publish({"type": "queue_updated", "queue": queue_snapshot})
        for thread in threads:
            thread.start()
        return self.state

    def dequeue(self, entry_id):
        """Drop one waiting run from the queue before it starts."""
        with self._lock:
            before = len(self._queue)
            self._queue = [entry for entry in self._queue if entry["id"] != entry_id]
            changed = len(self._queue) != before
            queue_snapshot = self._queue_public()

        if changed:
            self._publish({"type": "queue_updated", "queue": queue_snapshot})
        return self.state

    def _run(self, run_id, runner):
        """Body of one background run thread."""
        error = None
        result = None
        try:
            result = runner.run()
        except Exception as exc:
            error = str(exc)
            self._publish({"type": "log", "level": "error", "message": error})

        # Load the config before taking the lock: promoting the next run needs
        # it, and file IO under the lock would stall every other caller.
        try:
            config = load_config()
        except ConfigError:
            config = None

        threads = []
        queue_snapshot = None
        with self._lock:
            finished = self._active_runs.pop(run_id, None)
            if finished is not None:
                self._active_selectors -= finished["selectors"]
            if config is not None and self._queue:
                threads = self._launch_ready_locked(config)
                if threads:
                    queue_snapshot = self._queue_public()
            if not self._active_runs:
                self._state.update(
                    running=False,
                    started_at=None,
                    finished_at=_timestamp(),
                    result=result.to_dict() if result is not None else None,
                    error=error,
                )
                self._release_run_lock_locked()

        if error is not None:
            # run_finished never fired, so tell clients the run is over anyway.
            self._publish({"type": "run_failed", "error": error})
        if queue_snapshot is not None:
            self._publish({"type": "queue_updated", "queue": queue_snapshot})
        for thread in threads:
            thread.start()

    def wait(self, timeout=None):
        """Block until all active run threads finish; no-op when idle."""
        with self._lock:
            threads = [active["thread"] for active in self._active_runs.values()]
            if not threads and self._thread is not None:
                threads = [self._thread]
        for thread in threads:
            thread.join(timeout)

    def cancel(self):
        """Stop all active runs and clear the queue."""
        with self._lock:
            runners = [active["runner"] for active in self._active_runs.values()]
            had_queued = bool(self._queue)
            self._queue = []
            queue_snapshot = self._queue_public()

        if had_queued:
            self._publish({"type": "queue_updated", "queue": queue_snapshot})
        if not runners:
            raise RuntimeError("No sync run is in progress.")
        for runner in runners:
            runner.cancel()
        return self.state
