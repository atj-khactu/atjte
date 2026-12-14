"""Starting and stopping the workspace's processes from the Strategy Panel:
the bots and the gateways.

A process the panel starts is DETACHED: it keeps running when the panel (or
its browser tab) closes, exactly like one started by hand in a terminal, and
stops only when asked. Its output goes to ``<folder>/logs/<name>_<stamp>.log``
(the file the panel shows). Stopping is always the process's own clean way:
a ``stop.signal`` file in its folder — a bot cancels its orders, a gateway
every client's orders, on the way out. The panel never kills a process.

Whether something runs is read from its heartbeat file, not from this
module: a bot or gateway started elsewhere is controlled the same way.
:data:`starting` only bridges the seconds between a start and the first
heartbeat, so a second press cannot start it twice.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

STOP_NAME = "stop.signal"
#: how long a start is "starting" without a heartbeat
START_GRACE_S = 45.0
#: how long a restart waits for the old process to go
STOP_WAIT_S = 60.0

_lock = threading.Lock()
#: folder -> (process, started at)
_starting: dict[Path, tuple[subprocess.Popen, float]] = {}


def starting(folder: Path) -> bool:
    """A process this panel started in *folder* that has not written its
    first heartbeat yet (and is still alive)."""
    with _lock:
        item = _starting.get(Path(folder))
        if item is None:
            return False
        proc, t = item
        if proc.poll() is not None or time.time() - t > START_GRACE_S:
            _starting.pop(Path(folder), None)
            return False
        return True


def started(folder: Path) -> None:
    """The heartbeat arrived: no longer "starting"."""
    with _lock:
        _starting.pop(Path(folder), None)


def exited(folder: Path) -> Optional[int]:
    """The exit code of a process started here that ended before its first
    heartbeat (None: none such)."""
    with _lock:
        item = _starting.get(Path(folder))
    if item is None:
        return None
    return item[0].poll()


def spawn(cmd: list[str], folder: Path, log_name: str, ws_root: Path) -> int:
    """Start *cmd* detached in *folder*, its output in ``folder/logs/``;
    returns the pid. Raises OSError when it cannot start."""
    folder = Path(folder)
    with _lock:
        item = _starting.get(folder)
        if item is not None and item[0].poll() is None:
            raise OSError("it is already starting")
    try:
        (folder / STOP_NAME).unlink()       # an old stop request must not stop this start
    except OSError:
        pass
    logs = folder / "logs"
    logs.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = logs / f"{log_name}_{stamp}.log"
    env = {**os.environ, "ATJTE_HOME": str(ws_root), "PYTHONIOENCODING": "utf-8",
           "PYTHONUNBUFFERED": "1"}
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    with open(log_path, "a", encoding="utf-8", buffering=1) as logf:
        proc = subprocess.Popen(cmd, cwd=str(folder), stdin=subprocess.DEVNULL,
                                stdout=logf, stderr=subprocess.STDOUT, env=env,
                                creationflags=flags, close_fds=True,
                                start_new_session=sys.platform != "win32")
    with _lock:
        _starting[folder] = (proc, time.time())
    return proc.pid


def request_stop(folder: Path) -> None:
    """Ask the process in *folder* to stop cleanly (its ``stop.signal``)."""
    (Path(folder) / STOP_NAME).write_text(datetime.now().isoformat() + "\n", encoding="utf-8")
    started(folder)


def stopping(folder: Path) -> bool:
    return (Path(folder) / STOP_NAME).is_file()


def clear_stop(folder: Path) -> None:
    try:
        (Path(folder) / STOP_NAME).unlink()
    except OSError:
        pass


def wait_until(gone: Callable[[], bool], timeout: float = STOP_WAIT_S) -> bool:
    """Poll *gone* (every 0.5 s) until it is True or *timeout* passes."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if gone():
            return True
        time.sleep(0.5)
    return gone()


def python() -> str:
    """The interpreter the panel runs on (its venv has atjte)."""
    exe = Path(sys.executable)
    if sys.platform == "win32" and exe.name.lower() == "pythonw.exe":
        exe = exe.with_name("python.exe")
    return str(exe)
