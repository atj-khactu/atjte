"""Starting and stopping the workspace's processes from the Strategy Panel:
the bots and the gateways.

A process the panel starts is DETACHED: it keeps running when the panel (or
its browser tab) closes, or is stopped or killed, exactly like one started
by hand in a terminal, and stops only when asked. It is started through
:mod:`atjte.panel.detach`, a launcher that exits at once, so no process tree
of the panel's leads to it. Its output goes to ``<folder>/logs/<name>_<stamp>.log``
(the file the panel shows). Stopping is always the process's own clean way:
a ``stop.signal`` file in its folder — a bot cancels its orders, a gateway
every client's orders, on the way out. The panel never kills a process.

Whether something runs is read from its heartbeat file, not from this
module: a bot or gateway started elsewhere is controlled the same way.
:data:`starting` only bridges the seconds between a start and the first
heartbeat, so a second press cannot start it twice.
"""
from __future__ import annotations

import json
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
_starting: dict[Path, tuple["Detached", float]] = {}
#: how long the launcher may take to name the process
LAUNCH_TIMEOUT_S = 30.0


class Detached:
    """A process started through the launcher: not this process's child,
    so it is watched by its pid. On Windows a handle is held from the start:
    it keeps the pid from being reused and gives the exit code."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._handle = None
        if sys.platform == "win32":
            import ctypes
            k = ctypes.windll.kernel32
            k.OpenProcess.restype = ctypes.c_void_p
            self._handle = k.OpenProcess(0x1000 | 0x00100000, False, pid) or None
            # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE

    def poll(self) -> Optional[int]:
        """None while it runs, else its exit code (-1: unknown)."""
        if sys.platform == "win32":
            if self._handle is None:
                return -1
            import ctypes
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(ctypes.c_void_p(self._handle),
                                                             ctypes.byref(code)):
                return -1
            return None if code.value == 259 else int(code.value)       # STILL_ACTIVE
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid == 0:
                return None
            return os.waitstatus_to_exitcode(status)
        except ChildProcessError:                  # not ours to reap: is it there?
            try:
                os.kill(self.pid, 0)
                return None
            except OSError:
                return -1

    def __del__(self) -> None:
        if self._handle is not None:
            try:
                import ctypes
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            except Exception:                      # noqa: BLE001 (interpreter exit)
                pass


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
    # by its file: it needs only the standard library, so it starts whatever
    # the folder and the path (a relative PYTHONPATH would miss it there)
    launcher = [python(), str(Path(__file__).with_name("detach.py")), str(log_path),
                str(folder), json.dumps(cmd)]
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        out = subprocess.run(launcher, cwd=str(folder), stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, env=env, creationflags=flags,
                             timeout=LAUNCH_TIMEOUT_S)
    except subprocess.TimeoutExpired as e:
        raise OSError("the launcher did not answer") from e
    try:
        pid = int(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        why = (out.stderr or out.stdout or "").strip().splitlines()
        raise OSError(f"could not start it: {why[-1] if why else f'exit {out.returncode}'}")
    proc = Detached(pid)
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
