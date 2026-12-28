import json
import os
import subprocess
import sys
import time

import pytest

from jobagent.web.runner import LocalRunner, RunRefused

FAST = [
    sys.executable,
    "-c",
    "import time; print('Step 1/3 ingest', flush=True); time.sleep(0.3); print('Done')",
]
SLOW = [sys.executable, "-c", "import time; time.sleep(30)"]


def _wait(runner, timeout=10):
    deadline = time.time() + timeout
    while runner.status().running:
        assert time.time() < deadline, "run did not finish"
        time.sleep(0.05)
    return runner.status()


def _stop(runner):
    runner._process.terminate()
    runner._process.wait()


def test_nothing_has_run_yet(tmp_path):
    status = LocalRunner(tmp_path, FAST).status()
    assert status.running is False and status.started_at is None and status.lines == []


def test_a_run_is_started_logged_and_finishes(tmp_path):
    runner = LocalRunner(tmp_path, FAST)
    assert runner.start().running
    status = _wait(runner)
    assert status.exit_code == 0
    assert status.lines == ["Step 1/3 ingest", "Done"]
    assert len(list(tmp_path.glob("daily-*.log"))) == 1


def test_a_second_run_is_refused_while_one_is_running(tmp_path):
    runner = LocalRunner(tmp_path, SLOW)
    runner.start()
    try:
        with pytest.raises(RunRefused, match="already in progress"):
            runner.start()
    finally:
        _stop(runner)
    assert runner.status().running is False


def test_a_run_started_before_a_dashboard_restart_is_still_seen(tmp_path):
    first = LocalRunner(tmp_path, SLOW)
    first.start()
    second = LocalRunner(tmp_path, FAST)
    try:
        assert second.status().running
        with pytest.raises(RunRefused):
            second.start()
    finally:
        _stop(first)
    assert second.status().running is False


def test_a_dead_process_is_not_running(tmp_path):
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    (tmp_path / "current.json").write_text(
        json.dumps({"pid": process.pid, "log": str(tmp_path / "x.log"), "started": time.time()})
    )
    assert LocalRunner(tmp_path, FAST).status().running is False


def test_a_run_older_than_two_hours_is_not_running(tmp_path):
    (tmp_path / "current.json").write_text(
        json.dumps({"pid": os.getpid(), "log": str(tmp_path / "x.log"), "started": 0.0})
    )
    runner = LocalRunner(tmp_path, FAST, clock=lambda: 2 * 3600 + 1.0)
    assert runner.status().running is False


def test_the_log_tail_is_limited(tmp_path):
    many = [sys.executable, "-c", "for n in range(40): print(n)"]
    runner = LocalRunner(tmp_path, many)
    runner.start()
    assert _wait(runner).lines == [str(n) for n in range(25, 40)]
