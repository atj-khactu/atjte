"""The launcher :func:`atjte.panel.procs.spawn` starts a bot or gateway
through, so that it survives whatever started the panel.

Windows removes a process TREE by its parent ids (``taskkill /T``, a
terminal's or an IDE's "stop", a supervisor reaping its children), and the
detached flags do not take a child out of it: measured 2026-12-11, a bot
started "detached" from the panel died with the panel. So the panel starts
THIS module, which starts the real process and exits at once. The real
process's parent is then gone, so no tree leads to it. It is also taken out
of the panel's Windows job when the job allows it (CREATE_BREAKAWAY_FROM_JOB),
because a job that kills on close would otherwise still take it.

``python <this file> <log file> <folder> <json command>`` prints
the real pid and exits.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys


def launch(cmd: list[str], folder: str, log_path: str) -> int:
    kw: dict = {"cwd": folder, "stdin": subprocess.DEVNULL, "stderr": subprocess.STDOUT,
                "close_fds": True}
    with open(log_path, "a", encoding="utf-8", buffering=1) as logf:
        kw["stdout"] = logf
        if sys.platform != "win32":
            return subprocess.Popen(cmd, start_new_session=True, **kw).pid
        # a hidden console of its own (never a window, nor one for what it starts)
        base = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        try:
            return subprocess.Popen(cmd, creationflags=base
                                    | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw).pid
        except OSError:                           # a job that forbids breaking away
            return subprocess.Popen(cmd, creationflags=base, **kw).pid


def main(argv: list[str]) -> int:
    log_path, folder, cmd = argv[0], argv[1], json.loads(argv[2])
    print(launch(cmd, folder, log_path), flush=True)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    sys.exit(main(sys.argv[1:]))
