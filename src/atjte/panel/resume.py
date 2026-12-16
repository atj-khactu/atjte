"""Bring the workspace's gateways and bots back after a reboot.

``python -m atjte.panel.resume snapshot|resume|shutdown [--ws DIR]``

* ``snapshot``: write ``resume.json`` in the workspace: the gateways and the
  bots running now. A timer runs it every 15 s, the fallback for a crash or a
  power cut, where no clean shutdown runs. It writes nothing while the
  machine is shutting down: by then the processes are being stopped, and a
  snapshot would read them as stopped on purpose.
* ``shutdown``: the boot unit's ExecStop, run while the network is still up.
  It writes the snapshot (exactly what was running), then stops the bots and
  then the gateways the clean way (``stop.signal``), so their orders are
  cancelled before the network goes. A bot has no SIGTERM handler: killed, it
  would leave its orders resting (its gateway cancels them only if it gets
  to stop cleanly itself).
* ``resume``: the boot unit's ExecStart. It starts the gateways that were
  running, waits until each one is up, then starts the bots that were
  running, and only those: a bot that was stopped stays stopped.

Each start goes through the same calls as the panel's Start buttons.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

RESUME_NAME = "resume.json"
GATEWAY_UP_S = 120.0        # how long resume waits for a gateway to come up
STOP_WAIT_S = 90.0          # how long shutdown waits for a bot / gateway to stop
RECENT_S = 30.0             # a timer snapshot this fresh still counts at shutdown


def _log(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} resume: {msg}", flush=True)


def shutting_down() -> bool:
    """True while systemd is stopping the machine (never on other systems)."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        out = subprocess.run(["systemctl", "is-system-running"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return out == "stopping"


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class Workspace:
    """The workspace as resume sees it (the panel's own data and calls)."""

    def __init__(self, root: Path):
        from atjte import workspace
        self.ws = workspace.find(Path(root))
        self.root = Path(self.ws.root)

    # what runs
    def gateways(self) -> dict:
        from atjte.panel import data
        return {self.key_of(g.dir): g for g in data.gateways(self.ws)}

    def bots(self) -> dict:
        from atjte.panel import data
        return dict(data.strategies(self.ws))

    def key_of(self, d: Path) -> str:
        try:
            return Path(d).resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return Path(d).as_posix()

    def gateway_running(self, g) -> bool:
        return bool(g.running)

    def bot_running(self, s) -> bool:
        from atjte.panel import data
        st = data.status(s)
        if st["running"]:
            return True
        # a heartbeat late for a moment: its process still there
        hb = st.get("hb") or {}
        return bool(hb.get("alive", False)) and _pid_alive(hb.get("pid"))

    # actions
    def start_gateway(self, g) -> str:
        from atjte.panel import gateway_ctl
        return gateway_ctl.start(self.ws, g)

    def stop_gateway(self, g) -> str:
        from atjte.panel import gateway_ctl
        return gateway_ctl.stop(g)

    def start_bot(self, s) -> int:
        from atjte.panel import procs
        return procs.spawn([procs.python(), "-m", "atjte", "bot", str(s.dir)], s.dir,
                           f"{s.project}_{s.dir.name}", self.root)

    def stop_bot(self, s) -> None:
        from atjte.panel import procs
        procs.request_stop(s.dir)


def running_now(w) -> dict:
    return {"gateways": sorted(k for k, g in w.gateways().items() if w.gateway_running(g)),
            "bots": sorted(k for k, s in w.bots().items() if w.bot_running(s))}


def write_snapshot(w, path: Optional[Path] = None, clock: Callable[[], float] = time.time) -> dict:
    snap = {"t": clock(), **running_now(w)}
    path = Path(path or Path(w.root) / RESUME_NAME)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return snap


def read_snapshot(path: Path) -> Optional[dict]:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _wait(cond: Callable[[], bool], timeout: float, sleep: Callable[[float], None],
          clock: Callable[[], float]) -> bool:
    end = clock() + timeout
    while True:
        if cond():
            return True
        if clock() >= end:
            return False
        sleep(1.0)


def resume(w, path: Optional[Path] = None, sleep: Callable[[float], None] = time.sleep,
           clock: Callable[[], float] = time.time, up_s: float = GATEWAY_UP_S) -> dict:
    """Start what the snapshot lists; returns ``{"gateways": [...], "bots":
    [...], "skipped": [...]}`` (what was started, and what was not, why)."""
    path = Path(path or Path(w.root) / RESUME_NAME)
    snap = read_snapshot(path)
    done = {"gateways": [], "bots": [], "skipped": []}
    if not snap:
        _log(f"no {RESUME_NAME}: nothing to bring back")
        return done
    age = clock() - float(snap.get("t") or 0)
    _log(f"snapshot from {age / 60:.1f} min ago: gateways {snap.get('gateways')}, "
         f"bots {snap.get('bots')}")
    gws = w.gateways()
    for key in snap.get("gateways") or []:
        g = gws.get(key)
        if g is None:
            done["skipped"].append((key, "gateway no longer in the workspace"))
            continue
        if w.gateway_running(g):
            continue
        try:
            _log(w.start_gateway(g))
            done["gateways"].append(key)
        except Exception as e:                               # noqa: BLE001
            done["skipped"].append((key, f"gateway did not start: {e}"))
            _log(f"{key}: did not start ({e})")
    for key in done["gateways"]:
        g = gws[key]
        if _wait(lambda: w.gateway_running(w.gateways().get(key, g)), up_s, sleep, clock):
            _log(f"{key}: up")
        else:
            _log(f"{key}: not up after {up_s:g} s (its bots start anyway and wait for it)")
    bots = w.bots()
    for key in snap.get("bots") or []:
        s = bots.get(key)
        if s is None:
            done["skipped"].append((key, "strategy no longer in the workspace"))
            continue
        if w.bot_running(s):
            continue
        try:
            pid = w.start_bot(s)
            _log(f"{key}: bot started (pid {pid}, "
                 f"{'LIVE' if getattr(s, 'live_setting', False) else 'DRY RUN'})")
            done["bots"].append(key)
        except Exception as e:                               # noqa: BLE001
            done["skipped"].append((key, f"bot did not start: {e}"))
            _log(f"{key}: bot did not start ({e})")
    return done


def shutdown(w, path: Optional[Path] = None, sleep: Callable[[float], None] = time.sleep,
             clock: Callable[[], float] = time.time, wait_s: float = STOP_WAIT_S,
             stopping: Optional[bool] = None) -> dict:
    """Snapshot, then stop the bots, then the gateways, each the clean way.

    While the machine shuts down, systemd may stop a process's own unit
    before this runs: what the timer's snapshot listed within RECENT_S is
    kept too (a bot stopped by hand in those last seconds comes back)."""
    path = Path(path or Path(w.root) / RESUME_NAME)
    before = read_snapshot(path) or {}
    snap = write_snapshot(w, path, clock)
    if stopping is None:
        stopping = shutting_down()
    if stopping and clock() - float(before.get("t") or 0) <= RECENT_S:
        for k in ("gateways", "bots"):
            snap[k] = sorted(set(snap[k]) | set(before.get(k) or []))
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(snap, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    _log(f"saved: gateways {snap['gateways']}, bots {snap['bots']}")
    bots, gws = w.bots(), w.gateways()
    snap["bots"] = [k for k in snap["bots"] if k in bots]
    snap["gateways"] = [k for k in snap["gateways"] if k in gws]
    for key in snap["bots"]:
        if not w.bot_running(bots[key]):
            continue
        try:
            w.stop_bot(bots[key])
        except Exception as e:                               # noqa: BLE001
            _log(f"{key}: stop request failed ({e})")
    for key in snap["bots"]:
        ok = _wait(lambda: not w.bot_running(w.bots().get(key, bots[key])), wait_s, sleep, clock)
        _log(f"{key}: bot {'stopped' if ok else f'still running after {wait_s:g} s'}")
    for key in snap["gateways"]:
        if not w.gateway_running(gws[key]):
            continue
        try:
            _log(w.stop_gateway(gws[key]))
        except Exception as e:                               # noqa: BLE001
            _log(f"{key}: stop failed ({e})")
    for key in snap["gateways"]:
        ok = _wait(lambda: not w.gateway_running(w.gateways().get(key, gws[key])), wait_s,
                   sleep, clock)
        _log(f"{key}: gateway {'stopped' if ok else f'still running after {wait_s:g} s'}")
    return snap


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m atjte.panel.resume", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=("snapshot", "resume", "shutdown"))
    ap.add_argument("--ws", default=os.environ.get("ATJTE_HOME") or ".",
                    help="the workspace folder (default: ATJTE_HOME, else here)")
    a = ap.parse_args(argv)
    if a.action == "snapshot" and shutting_down():
        return 0
    w = Workspace(Path(a.ws))
    if a.action == "snapshot":
        write_snapshot(w)
    elif a.action == "resume":
        resume(w)
    else:
        shutdown(w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
