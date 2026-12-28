"""Start `jobagent daily` in the background from the dashboard and report its progress."""

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

MAX_RUN_SECONDS = 2 * 3600  # a run still "running" after this is treated as dead
TAIL_LINES = 15


@dataclass(frozen=True)
class RunStatus:
    running: bool
    started_at: float | None = None
    lines: list[str] = field(default_factory=list)
    exit_code: int | None = None


class RunRefused(Exception):
    """A run is already in progress."""


class LocalRunner:
    """Runs one `jobagent daily` at a time as a child process, logging to `log_dir`.

    `log_dir/current.json` records the latest run, so a restarted dashboard still sees it.
    """

    def __init__(
        self,
        log_dir: str | Path,
        command: list[str] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.log_dir = Path(log_dir)
        self.command = command or [sys.executable, "-u", "-m", "jobagent.cli", "daily"]
        self._clock = clock
        self._state = self.log_dir / "current.json"
        self._process: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def status(self) -> RunStatus:
        state = self._read()
        if state is None:
            return RunStatus(running=False)
        running = self._alive(state["pid"]) and (self._clock() - state["started"] < MAX_RUN_SECONDS)
        own = self._process is not None and self._process.pid == state["pid"]
        exit_code = self._process.returncode if own else None
        return RunStatus(running, state["started"], _tail(Path(state["log"])), exit_code)

    def start(self) -> RunStatus:
        with self._lock:
            if self.status().running:
                raise RunRefused("a run is already in progress")
            self.log_dir.mkdir(parents=True, exist_ok=True)
            started = self._clock()
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(started))
            log = self.log_dir / f"daily-{stamp}.log"
            with log.open("w") as out:
                self._process = subprocess.Popen(
                    self.command, stdout=out, stderr=subprocess.STDOUT, start_new_session=True
                )
            try:
                self._write({"pid": self._process.pid, "log": str(log), "started": started})
            except BaseException:
                self._process.kill()
                self._process.wait()
                raise
            return self.status()

    def _write(self, state: dict) -> None:
        temp = self._state.with_suffix(".tmp")
        temp.write_text(json.dumps(state))
        os.replace(temp, self._state)

    def _read(self) -> dict | None:
        try:
            state = json.loads(self._state.read_text())
        except (OSError, ValueError):
            return None
        match state:
            # os.kill treats a pid of 0 or below as a process group, which would look alive
            case {"pid": int(pid), "log": str(), "started": int() | float()} if pid > 0:
                return state
        return None

    def _alive(self, pid: int) -> bool:
        if self._process is not None and self._process.pid == pid:
            return self._process.poll() is None  # poll() also reaps a finished child
        try:
            os.kill(pid, 0)
        except (OSError, OverflowError):
            return False
        return True


def _tail(log: Path) -> list[str]:
    try:
        text = log.read_text(errors="replace")
    except OSError:
        return []
    return [line for line in text.splitlines() if line.strip()][-TAIL_LINES:]
