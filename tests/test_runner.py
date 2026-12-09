"""Tests for the sync engine.

No backend ever runs here: `stream_command` is replaced with a stub, so these
tests cover orchestration - ordering, skipping, cancellation, event emission -
rather than rclone or robocopy behaviour.
"""

import pytest

from sshsync import runner as runner_module
from sshsync.executor import new_stats
from sshsync.runner import SyncRunner

CONFIG = {
    "servers": [
        {"name": "NAS", "host": "192.168.1.10", "user": "u", "ssh_key_path": "k"},
        {"name": "Local", "host": "localhost", "user": "u", "ssh_key_path": "k"},
    ],
    "sync_jobs": [],
}


def robocopy(name, source="C:/src", destination="D:/dst"):
    return {
        "name": name,
        "type": "robocopy",
        "source": source,
        "destination": destination,
    }


def rclone(name, server="NAS", source="C:/src", destination="/srv/dst"):
    return {
        "name": name,
        "type": "rclone",
        "server": server,
        "source": source,
        "destination": destination,
    }


@pytest.fixture
def stubs(monkeypatch, tmp_path):
    """Replace every side-effecting dependency and record what ran."""
    monkeypatch.setattr(runner_module, "RUN_LOCK_PATH", tmp_path / "sync.lock")
    calls = {"commands": [], "stats": [], "exit_codes": {}}

    def fake_stream(
        command,
        on_update=None,
        parser_mode="rclone",
        on_process=None,
        line_buffer=None,
        error_buffer=None,
    ):
        name = command[-1]
        calls["commands"].append(name)
        stats = new_stats()
        stats["uploaded_files"] = 3
        stats["uploaded_bytes"] = 300
        if parser_mode == "robocopy":
            stats["total_bytes"] = 4096
        if on_update is not None:
            on_update(dict(stats))
        return calls["exit_codes"].get(name, 0), stats

    def fake_build(
        job,
        rclone_config_path=None,
        dry_run=False,
        transfers=None,
        checkers=None,
        **kwargs,
    ):
        mode = "robocopy" if job["type"] == "robocopy" else "rclone"
        calls.setdefault("concurrency", []).append((transfers, checkers))
        return ["backend", "--dry" if dry_run else "--go", job["name"]], mode

    monkeypatch.setattr(runner_module, "stream_command", fake_stream)
    monkeypatch.setattr(runner_module, "build_job_command", fake_build)
    monkeypatch.setattr(runner_module, "create_temp_rclone_config", lambda s: "cfg")
    monkeypatch.setattr(runner_module, "check_server_ssh_access", lambda s: (True, ""))
    # Keep tuning off the network and off the disk so orchestration tests stay
    # fast and deterministic.
    monkeypatch.setattr(runner_module, "measure_latency_ms", lambda s: 5.0)
    monkeypatch.setattr(runner_module, "profile_directory", lambda p, **kw: (3, 300))
    monkeypatch.setattr(runner_module, "summarize", lambda: {"jobs": []})
    monkeypatch.setattr(runner_module, "write_failure_log", lambda *a: "C:/log.txt")
    monkeypatch.setattr(
        runner_module,
        "append_job_stats",
        lambda **kwargs: calls["stats"].append((kwargs["job"]["name"], kwargs["status"])),
    )
    monkeypatch.setattr(runner_module.os, "remove", lambda path: None)
    return calls


# -- happy path ------------------------------------------------------------


def test_all_jobs_run_and_succeed(stubs):
    jobs = [robocopy("A"), rclone("B")]
    result = SyncRunner(CONFIG, jobs).run()

    assert result.ok
    assert sorted(stubs["commands"]) == ["A", "B"]
    assert [state["status"] for state in result.job_states] == ["OK", "OK"]
    assert sorted(stubs["stats"]) == [("A", "OK"), ("B", "OK")]


def test_source_size_is_measured_and_recorded(stubs):
    result = SyncRunner(CONFIG, [robocopy("A")]).run()
    assert result.job_states[0]["source_bytes"] == 4096


def test_latency_is_probed_once_per_server_during_the_check(stubs, monkeypatch):
    # Two rclone jobs share the NAS: latency belongs to the reachability phase,
    # so it must be measured once up front, not once per job.
    probes = []
    monkeypatch.setattr(
        runner_module,
        "measure_latency_ms",
        lambda server: probes.append(server["name"]) or 5.0,
    )
    jobs = [rclone("A", server="NAS"), rclone("B", server="NAS")]
    SyncRunner(CONFIG, jobs).run()

    assert probes == ["NAS"]
    # Both jobs were tuned with the cached reading (5 ms -> LAN factor 1.0),
    # clamped to MAX_TRANSFERS=16.
    assert stubs["concurrency"] == [(16, 16), (16, 16)]


def test_offline_server_is_not_latency_probed(stubs, monkeypatch):
    monkeypatch.setattr(
        runner_module, "check_server_ssh_access", lambda s: (False, "down")
    )
    probed = []
    monkeypatch.setattr(
        runner_module, "measure_latency_ms", lambda server: probed.append(1)
    )
    SyncRunner(CONFIG, [rclone("A", server="NAS")]).run()

    assert probed == []


def test_job_states_carry_their_selector(stubs):
    # The web UI matches live progress to its cards by selector.
    result = SyncRunner(CONFIG, [robocopy("A"), rclone("B")]).run()
    assert [state["selector"] for state in result.job_states] == [
        "robocopy:A",
        "rclone:NAS:B",
    ]


def test_dry_run_is_passed_to_the_builder(stubs, monkeypatch):
    seen = []
    monkeypatch.setattr(
        runner_module,
        "build_job_command",
        lambda job, rclone_config_path=None, dry_run=False, transfers=None, checkers=None: (
            seen.append(dry_run) or (["backend", job["name"]], "robocopy")
        ),
    )
    SyncRunner(CONFIG, [robocopy("A")], dry_run=True).run()
    assert seen == [True]


# -- failures --------------------------------------------------------------


def test_a_failing_job_is_reported_without_stopping_the_others(stubs):
    stubs["exit_codes"]["A"] = 8
    jobs = [robocopy("A"), rclone("B")]
    result = SyncRunner(CONFIG, jobs).run()

    assert not result.ok
    assert result.failures == [("A", 8)]
    assert result.job_states[0]["status"] == "FAIL"
    assert result.job_states[1]["status"] == "OK"
    assert result.log_paths == {"C:/log.txt"}
    assert "1 sync job(s) failed" in result.summary()


def test_robocopy_exit_codes_below_eight_are_successes(stubs):
    stubs["exit_codes"]["A"] = 3
    result = SyncRunner(CONFIG, [robocopy("A")]).run()
    assert result.ok


def test_rclone_nonzero_exit_is_a_failure(stubs):
    stubs["exit_codes"]["B"] = 1
    result = SyncRunner(CONFIG, [rclone("B")]).run()
    assert not result.ok


# -- offline servers -------------------------------------------------------


def test_jobs_on_an_offline_server_are_skipped(stubs, monkeypatch):
    monkeypatch.setattr(
        runner_module, "check_server_ssh_access", lambda s: (False, "no route")
    )
    jobs = [robocopy("A"), rclone("B")]
    result = SyncRunner(CONFIG, jobs).run()

    assert stubs["commands"] == ["A"]
    assert result.job_states[1]["status"] == "SKIPPED"
    assert result.offline_servers == {"NAS": "no route"}
    assert result.ok  # Skipping is not a failure.


def test_an_all_offline_run_finishes_immediately(stubs, monkeypatch):
    monkeypatch.setattr(
        runner_module, "check_server_ssh_access", lambda s: (False, "down")
    )
    result = SyncRunner(CONFIG, [rclone("B")]).run()

    assert stubs["commands"] == []
    assert result.job_states[0]["status"] == "SKIPPED"


def test_unknown_server_raises_before_anything_runs(stubs):
    with pytest.raises(RuntimeError, match="Unknown server 'Ghost'"):
        SyncRunner(CONFIG, [rclone("B", server="Ghost")]).run()
    assert stubs["commands"] == []


def test_robocopy_job_skipped_when_device_id_mismatches(stubs, monkeypatch):
    monkeypatch.setattr(
        runner_module,
        "check_local_device_access",
        lambda job: (
            (False, "Drive 'E:\\' does not match device_id 'A1B2-C3D4'.")
            if job["name"] == "Ext"
            else (True, "")
        ),
    )
    jobs = [
        robocopy("Local"),
        {**robocopy("Ext", destination="E:/Backup"), "device_id": "A1B2-C3D4"},
    ]
    result = SyncRunner(CONFIG, jobs).run()

    assert stubs["commands"] == ["Local"]
    assert result.job_states[0]["status"] == "OK"
    assert result.job_states[1]["status"] == "SKIPPED"
    assert "does not match device_id" in result.job_states[1]["stats"]["last_error"]
    assert result.unavailable_devices == [
        ("Ext", "Drive 'E:\\' does not match device_id 'A1B2-C3D4'.")
    ]
    assert result.ok


def test_robocopy_job_runs_when_device_id_matches(stubs, monkeypatch):
    monkeypatch.setattr(
        runner_module,
        "check_local_device_access",
        lambda job: (True, ""),
    )
    jobs = [{**robocopy("Ext", destination="E:/Backup"), "device_id": "A1B2-C3D4"}]
    result = SyncRunner(CONFIG, jobs).run()

    assert stubs["commands"] == ["Ext"]
    assert result.job_states[0]["status"] == "OK"
    assert result.unavailable_devices == []
    assert result.ok


# -- ordering --------------------------------------------------------------


def test_dependent_jobs_keep_their_config_order(stubs):
    # The rclone job uploads the tree the robocopy job writes.
    jobs = [
        robocopy("Mirror", source="C:/Docs", destination="D:/Backup"),
        rclone("Upload", source="D:/Backup", destination="/srv/Docs"),
    ]
    SyncRunner(CONFIG, jobs).run()

    assert stubs["commands"] == ["Mirror", "Upload"]


def test_same_lane_jobs_run_in_order(stubs):
    jobs = [robocopy("A"), robocopy("B"), robocopy("C")]
    SyncRunner(CONFIG, jobs).run()

    assert stubs["commands"] == ["A", "B", "C"]


# -- cancellation ----------------------------------------------------------


def test_cancelling_mid_run_marks_the_job_cancelled(stubs, monkeypatch):
    holder = {}

    def cancelling_stream(
        command,
        on_update=None,
        parser_mode="rclone",
        on_process=None,
        line_buffer=None,
        error_buffer=None,
    ):
        holder["runner"].cancel()
        return 0, new_stats()

    monkeypatch.setattr(runner_module, "stream_command", cancelling_stream)
    runner = SyncRunner(CONFIG, [robocopy("A"), robocopy("B")])
    holder["runner"] = runner
    result = runner.run()

    assert result.job_states[0]["status"] == "CANCELLED"
    assert result.job_states[1]["status"] == "PENDING"


def test_cancel_terminates_live_processes(stubs):
    class FakeProcess:
        def __init__(self):
            self.terminated = False

        def terminate(self):
            self.terminated = True

    process = FakeProcess()
    runner = SyncRunner(CONFIG, [robocopy("A")])
    runner._track_process(process, True)
    runner.cancel()

    assert process.terminated


def test_cancel_escalates_to_kill_after_grace_period(stubs, monkeypatch):
    import time

    class StubbornProcess:
        def __init__(self):
            self.terminated = False
            self.killed = False

        def terminate(self):
            self.terminated = True

        def poll(self):
            return None

        def kill(self):
            self.killed = True

    monkeypatch.setattr(runner_module, "TERMINATE_GRACE_SECONDS", 0.05)
    process = StubbornProcess()
    runner = SyncRunner(CONFIG, [robocopy("A")])
    runner._track_process(process, True)
    runner.cancel()

    assert process.terminated
    time.sleep(0.15)
    assert process.killed


def test_dependent_job_skipped_when_prerequisite_fails(stubs):
    stubs["exit_codes"]["Stage"] = 16
    jobs = [
        robocopy("Stage", source="C:/src", destination="D:/stage"),
        rclone("Upload", source="D:/stage", destination="/srv/stage"),
    ]
    result = SyncRunner(CONFIG, jobs).run()

    assert stubs["commands"] == ["Stage"]
    assert result.job_states[0]["status"] == "FAIL"
    assert result.job_states[1]["status"] == "SKIPPED"
    assert "did not succeed" in result.job_states[1]["stats"]["last_error"]
    assert not result.ok


def test_dependent_job_runs_when_robocopy_succeeds_with_code_3(stubs):
    stubs["exit_codes"]["Stage"] = 3
    jobs = [
        robocopy("Stage", source="C:/src", destination="D:/stage"),
        rclone("Upload", source="D:/stage", destination="/srv/stage"),
    ]
    result = SyncRunner(CONFIG, jobs).run()

    assert stubs["commands"] == ["Stage", "Upload"]
    assert result.job_states[0]["status"] == "OK"
    assert result.job_states[1]["status"] == "OK"
    assert result.ok


def test_dependent_job_skipped_when_prerequisite_skipped(stubs, monkeypatch):
    monkeypatch.setattr(
        runner_module,
        "check_local_device_access",
        lambda job: (False, "Device not mounted"),
    )
    jobs = [
        {
            **robocopy("Stage", source="C:/src", destination="E:/stage"),
            "device_id": "A1B2-C3D4",
        },
        rclone("Upload", source="E:/stage", destination="/srv/stage"),
    ]
    result = SyncRunner(CONFIG, jobs).run()

    assert stubs["commands"] == []
    assert result.job_states[0]["status"] == "SKIPPED"
    assert result.job_states[1]["status"] == "SKIPPED"


def test_run_lock_prevents_concurrent_runs(stubs, tmp_path):
    from sshsync.locks import RunLock

    lock_file = tmp_path / "sync.lock"
    with RunLock(lock_file), pytest.raises(RuntimeError, match="already in progress"):
        SyncRunner(CONFIG, [robocopy("A")], lock_path=lock_file).run()

    # Released after context exits, so a subsequent run succeeds.
    result = SyncRunner(CONFIG, [robocopy("A")], lock_path=lock_file).run()
    assert result.ok


def test_resolve_source_bytes_does_not_block_on_unfinished_future():
    from concurrent.futures import Future

    pending = Future()
    assert SyncRunner._resolve_source_bytes({"C:/src": pending}, "C:/src") == 0


def test_rclone_concurrency_uses_history_without_walking_disk(stubs, monkeypatch):
    monkeypatch.setattr(
        runner_module,
        "summarize",
        lambda: {
            "jobs": [
                {
                    "name": "B",
                    "type": "rclone",
                    "server": "NAS",
                    "last_checks_total": 50000,
                    "last_source_bytes": 50000 * 1024,
                }
            ]
        },
    )
    profile_calls = []
    monkeypatch.setattr(
        runner_module,
        "profile_directory",
        lambda *a, **kw: profile_calls.append(kw) or (3, 300),
    )

    result = SyncRunner(CONFIG, [rclone("B", server="NAS")]).run()
    assert result.ok
    assert [c for c in profile_calls if c.get("file_cap") is not None] == []
    assert len(stubs["concurrency"]) == 1
    transfers, checkers = stubs["concurrency"][0]
    assert transfers > 0 and checkers > 0


def test_emit_job_snapshots_immutable_copy_and_throttles_running(stubs):
    events = []
    runner = SyncRunner(CONFIG, [robocopy("A")], on_event=events.append)
    runner.job_states[0]["status"] = "RUNNING"
    runner._emit_job(0)
    runner._emit_job(0)  # throttled within 0.25s

    assert len(events) == 1
    emitted_stats = events[0]["job"]["stats"]
    runner.job_states[0]["stats"]["uploaded_files"] = 999
    assert emitted_stats["uploaded_files"] == 0

    # Status transition emits immediately without waiting for throttle window.
    runner.job_states[0]["status"] = "OK"
    runner._emit_job(0)
    assert len(events) == 2
    assert events[1]["job"]["status"] == "OK"


def test_runner_reuses_fresh_probe_cache_and_invalidates_on_failure(stubs, monkeypatch):
    from sshsync.commands import ProbeService

    cache = ProbeService(ttl_seconds=45.0)
    probe_calls = []
    monkeypatch.setattr(
        "sshsync.commands.check_server_ssh_access",
        lambda s: probe_calls.append(s["name"]) or (True, ""),
    )
    monkeypatch.setattr("sshsync.commands.measure_latency_ms", lambda s: 12.0)

    # Warm the cache once.
    cache.probe_server(CONFIG["servers"][0])
    assert probe_calls == ["NAS"]

    # SyncRunner reuses the warm cache without re-probing.
    result = SyncRunner(CONFIG, [rclone("B", server="NAS")], probe_cache=cache).run()
    assert result.ok
    assert probe_calls == ["NAS"]
    assert cache.get_cached("NAS") is not None

    # A failing rclone job invalidates the cached server status.
    stubs["exit_codes"]["B"] = 1
    failed = SyncRunner(CONFIG, [rclone("B", server="NAS")], probe_cache=cache).run()
    assert not failed.ok
    assert cache.get_cached("NAS") is None


# -- events ----------------------------------------------------------------


def test_events_describe_the_whole_run(stubs):
    events = []
    SyncRunner(CONFIG, [robocopy("A")], on_event=events.append).run()
    types = [event["type"] for event in events]

    assert types[0] == "run_started"
    assert types[-1] == "run_finished"
    assert "job_updated" in types
    assert events[-1]["result"]["ok"] is True


def test_a_broken_listener_cannot_break_the_run(stubs):
    def explode(event):
        raise ValueError("listener is broken")

    result = SyncRunner(CONFIG, [robocopy("A")], on_event=explode).run()
    assert result.ok


def test_result_serializes_to_json_friendly_data(stubs):
    stubs["exit_codes"]["A"] = 8
    payload = SyncRunner(CONFIG, [robocopy("A")]).run().to_dict()

    assert payload["ok"] is False
    assert payload["failures"] == [{"name": "A", "exit_code": 8}]
    assert payload["jobs"][0]["name"] == "A"
    assert payload["log_paths"] == ["C:/log.txt"]


def test_webdav_transport_starts_one_server_per_drive_root_and_stops(
    stubs, monkeypatch, tmp_path
):
    started = []
    stopped = []

    class FakeWebDAV:
        def __init__(self, server, serve_root, **kwargs):
            self.server = server
            self.serve_root = serve_root

        def start(self):
            started.append((self.server["name"], self.serve_root))
            return "http://192.168.1.25:18420", "u", "obs"

        def stop(self):
            stopped.append(self.serve_root)

    cfg_path = tmp_path / "webdav.conf"
    cfg_path.write_text("[syncremote]\n", encoding="utf-8")
    monkeypatch.setattr(runner_module, "RemoteWebDAVServer", FakeWebDAV)
    monkeypatch.setattr(
        runner_module, "create_temp_webdav_rclone_config", lambda u, usr, p: str(cfg_path)
    )

    cfg = {
        "servers": [{**CONFIG["servers"][0], "transport": "webdav"}],
        "sync_jobs": [],
    }
    jobs = [
        {**rclone("A", server="NAS"), "destination": "C:/Projects"},
        {**rclone("B", server="NAS"), "destination": "C:/Files/BAK"},
        {**rclone("C", server="NAS"), "destination": "D:/Fotos"},
    ]
    result = SyncRunner(cfg, jobs).run()
    assert result.ok
    assert started == [("NAS", "C:/"), ("NAS", "D:/")]
    assert sorted(stopped) == ["C:/", "D:/"]


def test_per_job_transport_override_mixes_sftp_and_webdav_on_same_server(
    stubs, monkeypatch, tmp_path
):
    started = []

    class FakeWebDAV:
        def __init__(self, server, serve_root, **kwargs):
            self.server = server
            self.serve_root = serve_root

        def start(self):
            started.append(self.serve_root)
            return "http://192.168.1.25:18420", "u", "obs"

        def stop(self):
            pass

    cfg_path = tmp_path / "webdav.conf"
    cfg_path.write_text("[syncremote]\n", encoding="utf-8")
    monkeypatch.setattr(runner_module, "RemoteWebDAVServer", FakeWebDAV)
    monkeypatch.setattr(
        runner_module, "create_temp_webdav_rclone_config", lambda u, usr, p: str(cfg_path)
    )

    jobs = [
        {**rclone("Projects", server="NAS"), "destination": "C:/Projects"},
        {
            **rclone("Fotos", server="NAS"),
            "destination": "D:/Fotos",
            "transport": "webdav",
        },
    ]
    result = SyncRunner(CONFIG, jobs).run()
    assert result.ok
    assert started == ["D:/"]


def test_webdav_start_failure_falls_back_to_sftp(
    stubs, monkeypatch, tmp_path
):
    class FailingWebDAV:
        def __init__(self, server, serve_root, **kwargs):
            self.serve_root = serve_root

        def start(self):
            if self.serve_root == "D:/":
                raise RuntimeError("No free WebDAV port available")
            return "http://192.168.1.25:18420", "u", "obs"

        def stop(self):
            pass

    webdav_cfg = tmp_path / "webdav.conf"
    webdav_cfg.write_text("[syncremote]\n", encoding="utf-8")
    sftp_cfg = tmp_path / "sftp.conf"
    sftp_cfg.write_text("[syncremote]\n", encoding="utf-8")
    monkeypatch.setattr(runner_module, "RemoteWebDAVServer", FailingWebDAV)
    monkeypatch.setattr(
        runner_module, "create_temp_webdav_rclone_config", lambda u, usr, p: str(webdav_cfg)
    )
    monkeypatch.setattr(
        runner_module, "create_temp_rclone_config", lambda s: str(sftp_cfg)
    )

    seen_calls = []
    orig_build = runner_module.build_job_command

    def recording_build(job, rclone_config_path=None, **kwargs):
        seen_calls.append((job["name"], rclone_config_path, kwargs.get("transport", "sftp")))
        return orig_build(job, rclone_config_path=rclone_config_path, **kwargs)

    monkeypatch.setattr(runner_module, "build_job_command", recording_build)

    jobs = [
        {**rclone("Fotos", server="NAS"), "destination": "D:/Fotos", "transport": "webdav"},
        {**rclone("Fotos2", server="NAS"), "destination": "D:/Fotos2", "transport": "webdav"},
        {**rclone("Docs", server="NAS"), "destination": "C:/Docs", "transport": "webdav"},
        {**rclone("Projects", server="NAS"), "destination": "C:/Projects"},
    ]
    result = SyncRunner(CONFIG, jobs).run()
    assert result.ok
    assert [j["status"] for j in result.job_states] == ["OK", "OK", "OK", "OK"]
    by_name = {name: (cfg, tr) for name, cfg, tr in seen_calls}
    assert by_name["Fotos"] == (str(sftp_cfg), "sftp")
    assert by_name["Fotos2"] == (str(sftp_cfg), "sftp")
    assert by_name["Docs"] == (str(webdav_cfg), "webdav")
    assert by_name["Projects"] == (str(sftp_cfg), "sftp")
