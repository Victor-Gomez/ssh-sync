"""FastAPI application exposing config editing, job control and live progress.

The server is meant to be bound to localhost: config.json holds SSH key paths
and the run endpoints execute local backends, so there is no authentication
layer and none should be assumed.
"""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import (
    Body,
    FastAPI,
    Header,
    HTTPException,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..commands import build_job_command, check_server_ssh_access, server_transport
from ..config import (
    ConfigConflictError,
    ConfigError,
    config_version,
    is_enabled,
    job_selector,
    known_server_names,
    load_config,
    save_config,
    validate_job,
)
from ..logs import (
    LOG_NAME_PREFIX,
    available_log_dates,
    log_path_for_date,
    log_path_for_today,
    today_text,
)
from ..paths import CONFIG_PATH, get_config_path
from ..stats import load_entries, summarize
from ..utils import read_tail_lines
from .manager import RunManager

_DEFAULT_CONFIG_PATH = CONFIG_PATH


def _effective_config_path() -> Path:
    """Return the active config path, honoring test monkeypatches on CONFIG_PATH."""
    if CONFIG_PATH != _DEFAULT_CONFIG_PATH:
        return CONFIG_PATH
    return get_config_path()


STATIC_DIR = Path(__file__).resolve().parent / "static"

# Lines of the failure log returned to the browser. Enough to diagnose a run
# without shipping a multi-megabyte file into a <pre>.
LOG_TAIL_LIMIT = 500

# Default page size for the run history endpoint.
HISTORY_LIMIT = 200


def _job_summary(job, index):
    """Describe a configured job for the browser.

    `index` is the job's position in config.json — the handle the editor uses
    to write an edit back to the right entry.
    """
    return {
        "index": index,
        "name": str(job.get("name", "default")),
        "type": str(job.get("type", "")),
        "server": str(job.get("server", "")) if job.get("type") == "rclone" else "local",
        "source": str(job.get("source", "")),
        "destination": str(job.get("destination", "")),
        "enabled": is_enabled(job),
        "selector": job_selector(job),
        "blacklisted_dirnames": list(job.get("blacklisted_dirnames") or []),
        "blacklisted_filenames": list(job.get("blacklisted_filenames") or []),
        "device_id": str(job.get("device_id") or ""),
    }


def create_app():
    """Build the FastAPI application."""
    manager = RunManager()

    @asynccontextmanager
    async def lifespan(_app):
        # Subscriber queues belong to the serving loop, so capture it on startup.
        manager.bind_loop(asyncio.get_running_loop())

        async def _probe_loop():
            while True:
                await asyncio.sleep(60)
                if not manager.has_subscribers or manager.is_running:
                    continue
                try:
                    config = load_config(_effective_config_path())
                except ConfigError:
                    continue
                try:
                    results = await asyncio.to_thread(
                        manager.probe_service.probe_servers,
                        config["servers"],
                        probe_fn=lambda s: check_server_ssh_access(s),
                    )
                    devices = await asyncio.to_thread(
                        manager.probe_service.check_devices,
                        config["sync_jobs"],
                    )
                    manager._publish(
                        {
                            "type": "server_status_updated",
                            "servers": results,
                            "devices": devices,
                        }
                    )
                except Exception:
                    pass

        probe_task = asyncio.create_task(_probe_loop())
        try:
            yield
        finally:
            probe_task.cancel()
            try:
                await probe_task
            except asyncio.CancelledError:
                pass
            try:
                if manager.is_running:
                    manager.cancel()
                    manager.wait(timeout=15)
            except Exception:
                pass

    app = FastAPI(title="SSH-Sync", version=__version__, lifespan=lifespan)
    app.state.manager = manager

    # -- config ------------------------------------------------------------

    @app.get("/api/config")
    def get_config(response: Response):
        """Return the raw config plus derived per-job summaries."""
        config_path = _effective_config_path()
        try:
            config = load_config(config_path)
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        version = config_version(config_path)
        response.headers["ETag"] = version
        return {
            "path": str(config_path),
            "version": version,
            "config": config,
            "jobs": [
                _job_summary(job, index) for index, job in enumerate(config["sync_jobs"])
            ],
            "servers": config["servers"],
        }

    @app.put("/api/config")
    def put_config(
        response: Response,
        config=Body(...),
        if_match: str | None = Header(default=None),
        x_config_version: str | None = Header(default=None),
    ):
        """Validate and persist a replacement config."""
        expected = if_match if if_match is not None else x_config_version
        if expected is not None:
            expected = expected.strip().strip('"')
        config_path = _effective_config_path()
        try:
            save_config(config, path=config_path, expected_version=expected)
        except ConfigConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return get_config(response)

    @app.post("/api/config/validate")
    def validate(config=Body(...)):
        """Check a config without saving it, so the editor can warn as you type."""
        from ..config import validate_config

        try:
            validate_config(config)
        except ConfigError as exc:
            return {"valid": False, "error": str(exc)}
        return {"valid": True, "error": None}

    @app.post("/api/jobs/preview")
    def preview_command(payload=Body(...)):
        """Show the exact backend command a job would run.

        Takes either a `selector` naming a saved job, or a whole `job` object --
        the editor sends the latter so the preview reflects unsaved edits.
        """
        try:
            config = load_config()
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        draft = payload.get("job")
        if isinstance(draft, dict):
            try:
                validate_job(draft, known_server_names(config))
            except ConfigError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            job = draft
        else:
            selector = str(payload.get("selector", ""))
            job = next(
                (item for item in config["sync_jobs"] if job_selector(item) == selector),
                None,
            )
            if job is None:
                raise HTTPException(status_code=404, detail=f"Unknown job '{selector}'.")

        servers_by_name = {s.get("name"): s for s in config.get("servers", [])}
        server = servers_by_name.get(job.get("server"))
        transport = (
            server_transport(server, job)
            if str(job.get("type", "")).lower() == "rclone"
            else "sftp"
        )

        try:
            command, mode = build_job_command(
                job,
                rclone_config_path="<generated at run time>",
                dry_run=bool(payload.get("dry_run", False)),
                transport=transport,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"selector": job_selector(job), "parser": mode, "command": command}

    # -- servers -----------------------------------------------------------

    @app.post("/api/servers/check")
    def check_servers(payload=Body(default=None)):
        """Probe servers over SSH — all of them, or only those in `names`."""
        try:
            config = load_config()
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        servers = config["servers"]
        wanted = (payload or {}).get("names")
        if wanted:
            wanted = {str(name) for name in wanted}
            servers = [server for server in servers if server.get("name") in wanted]
            if not servers:
                raise HTTPException(
                    status_code=404, detail="No configured server matched that name."
                )

        results = manager.probe_service.probe_servers(
            servers,
            force=True,
            probe_fn=lambda s: check_server_ssh_access(s),
        )
        devices = manager.probe_service.check_devices(config["sync_jobs"])
        manager._publish(
            {
                "type": "server_status_updated",
                "servers": results,
                "devices": devices,
            }
        )
        return {"servers": results, "devices": devices}

    # -- runs --------------------------------------------------------------

    @app.get("/api/status")
    def status():
        """Return the state of the current or most recent run."""
        return manager.state

    @app.post("/api/run")
    def start_run(payload=Body(default=None)):
        """Run or queue jobs.

        Each request runs when no other run is in progress and otherwise joins
        the server-side queue, to start automatically as earlier runs finish.
        The body is either a single request (`selectors`, `dry_run`) or a batch
        of them (`items`), each of which becomes its own queued run.
        """
        payload = payload or {}
        raw_items = payload.get("items")
        if raw_items is None:
            raw_items = [payload]
        items = [
            {
                "selectors": item.get("selectors") or None,
                "dry_run": bool(item.get("dry_run", False)),
            }
            for item in raw_items
        ]
        try:
            return manager.submit(items)
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/queue/remove")
    def remove_queued(payload=Body(...)):
        """Drop one waiting run from the queue by its id."""
        entry_id = (payload or {}).get("id")
        if not isinstance(entry_id, int):
            raise HTTPException(status_code=400, detail="A queue entry id is required.")
        return manager.dequeue(entry_id)

    @app.post("/api/cancel")
    def cancel_run():
        """Stop the active run and clear the queue."""
        try:
            return manager.cancel()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # -- history and logs --------------------------------------------------

    @app.get("/api/history")
    def history(limit: int = HISTORY_LIMIT):
        """Return recent run records, newest first."""
        entries = load_entries(limit=max(1, min(limit, 5000)))
        return {"entries": list(reversed(entries))}

    @app.get("/api/history/summary")
    def history_summary():
        """Return aggregated totals across the whole run history."""
        return summarize()

    @app.get("/api/logs/dates")
    def failure_log_dates():
        """List the dates that have a failure log, newest first."""
        return {"dates": available_log_dates(), "today": today_text()}

    @app.get("/api/logs")
    def failure_log(date: str | None = None):
        """Return the tail of one day's failure log, defaulting to today's."""
        if date:
            try:
                path = log_path_for_date(date)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            path = log_path_for_today()

        day = path.stem[len(LOG_NAME_PREFIX) :]
        if not path.is_file():
            return {"path": str(path), "date": day, "exists": False, "lines": []}
        try:
            lines = read_tail_lines(path, LOG_TAIL_LIMIT)[-LOG_TAIL_LIMIT:]
        except OSError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {
            "path": str(path),
            "date": day,
            "exists": True,
            "lines": lines[-LOG_TAIL_LIMIT:],
        }

    # -- live feed ---------------------------------------------------------

    @app.websocket("/ws")
    async def live_feed(websocket: WebSocket):
        """Stream run events, starting with a snapshot of current state."""
        await websocket.accept()
        queue, snapshot = manager.subscribe()
        try:
            await websocket.send_json(snapshot)
            while True:
                event = await queue.get()
                await websocket.send_json(event)
        except WebSocketDisconnect:
            pass
        finally:
            manager.unsubscribe(queue)

    # -- static ------------------------------------------------------------

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/")
    def index():
        """Serve the single-page interface.

        Sent with `no-cache` so the browser revalidates the shell on every
        load: a stale index paired with fresh /static assets renders a page
        whose markup and script disagree.
        """
        return FileResponse(
            STATIC_DIR / "index.html",
            headers={"Cache-Control": "no-cache"},
        )

    return app
