"""Tests for failure log locations and the dated log index."""

import pytest

from sshsync import logs as logs_module
from sshsync.logs import available_log_dates, log_path_for_date, write_failure_log


@pytest.fixture(autouse=True)
def isolated_log_dir(tmp_path, monkeypatch):
    """Point the logger at a temp directory so tests never touch real logs."""
    monkeypatch.setattr(logs_module, "LOG_DIR", tmp_path / "logs")
    return tmp_path / "logs"


def test_path_is_built_from_an_iso_date(isolated_log_dir):
    assert log_path_for_date("2026-04-01") == isolated_log_dir / "sync-2026-04-01.log"


@pytest.mark.parametrize(
    "value",
    [
        "",
        None,
        "2026-4-1",
        "01-04-2026",
        "2026-13-01",  # Well-formed but not a real month.
        "../../secrets",
        "2026-04-01/../../etc/passwd",
    ],
)
def test_bad_dates_are_refused(value):
    # The date arrives as a query parameter, so nothing that could address a
    # file outside the log directory may be turned into a path.
    with pytest.raises(ValueError):
        log_path_for_date(value)


def test_available_dates_are_newest_first(isolated_log_dir):
    isolated_log_dir.mkdir(parents=True)
    for name in ("sync-2026-04-01.log", "sync-2026-04-03.log", "sync-2026-04-02.log"):
        (isolated_log_dir / name).write_text("x", encoding="utf-8")

    assert available_log_dates() == ["2026-04-03", "2026-04-02", "2026-04-01"]


def test_available_dates_ignore_unrelated_files(isolated_log_dir):
    isolated_log_dir.mkdir(parents=True)
    (isolated_log_dir / "sync-2026-04-01.log").write_text("x", encoding="utf-8")
    (isolated_log_dir / "sync-notes.log").write_text("x", encoding="utf-8")
    (isolated_log_dir / "other.txt").write_text("x", encoding="utf-8")

    assert available_log_dates() == ["2026-04-01"]


def test_missing_log_dir_has_no_dates():
    assert available_log_dates() == []


def test_written_failures_land_on_a_listed_date(isolated_log_dir):
    path = write_failure_log(
        job_name="Docs",
        server="NAS",
        command=["rclone", "sync"],
        exit_code=1,
        stats={"error_count": 2, "last_error": "boom"},
        tail_lines=["something failed"],
    )

    assert path is not None
    assert path.name[len("sync-") : -len(".log")] in available_log_dates()


def test_failure_log_records_error_lines_ahead_of_the_tail(isolated_log_dir):
    path = write_failure_log(
        job_name="Fotos_zTools",
        server="Server",
        command=["rclone", "sync"],
        exit_code=1,
        stats={"error_count": 8, "last_error": "failed to delete 8 files"},
        tail_lines=["Transferred: 2 GiB / 2 GiB, 100%"],
        error_lines=["ERROR : photo.jpg: Couldn't delete: permission denied"],
    )

    content = path.read_text(encoding="utf-8")
    assert "1 error line(s)" in content
    assert "Couldn't delete: permission denied" in content
    # The error section must come before the progress tail.
    assert content.index("Couldn't delete") < content.index("Transferred:")


def test_prune_old_logs_removes_expired_and_keeps_recent(isolated_log_dir):
    from datetime import datetime, timedelta

    from sshsync.logs import DATE_FORMAT, prune_old_logs

    isolated_log_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now().date()
    old_day = (today - timedelta(days=90)).strftime(DATE_FORMAT)
    recent_day = (today - timedelta(days=10)).strftime(DATE_FORMAT)
    today_day = today.strftime(DATE_FORMAT)

    for day in (old_day, recent_day, today_day):
        (isolated_log_dir / f"sync-{day}.log").write_text("entry\n", encoding="utf-8")

    removed = prune_old_logs(retention_days=60)
    assert removed == 1
    assert available_log_dates() == sorted([today_day, recent_day], reverse=True)
