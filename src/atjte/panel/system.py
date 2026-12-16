"""The System tab: the resources of the machine the panel runs on — CPU,
load, memory, swap, disk and the atjte processes (bots, gateways, the panel
itself) with their CPU and memory.

Read from Linux's ``/proc`` (no psutil needed); elsewhere only what the
standard library knows (cores, disk). CPU percentages are over the time
since the previous :meth:`Sampler.sample` (none on the first). Cheap
enough for the UI thread: a few ms for a few hundred processes.
"""
from __future__ import annotations

import os
import platform
import shutil
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

PROC = Path("/proc")
#: the clock ticks a second /proc's CPU times count in
try:
    HZ = os.sysconf("SC_CLK_TCK")
except (AttributeError, ValueError, OSError):
    HZ = 100
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


@dataclass
class Proc:
    pid: int
    role: str            # bot, gateway, panel, other
    name: str
    cpu_pct: Optional[float]
    rss: int             # bytes
    age_s: Optional[float]


#: a cloud zone in a host name or the metadata server: asia-northeast1-c
_ZONE_RE = __import__("re").compile(r"\b([a-z]+-[a-z]+\d+)-([a-z])\b")
_REGION: list = []


def region() -> str:
    """Where the machine runs, for the page: the cloud region and zone
    (``asia-northeast1, zone c``), never the host name (it carries the
    project's). Asked once: Google Cloud's metadata server, else a zone in
    the host's own name; "—" when neither says."""
    if _REGION:
        return _REGION[0]
    zone = ""
    try:
        import urllib.request
        req = urllib.request.Request(
            "http://metadata.google.internal/computeMetadata/v1/instance/zone",
            headers={"Metadata-Flavor": "Google"})
        with urllib.request.urlopen(req, timeout=1.0) as r:
            zone = r.read().decode("utf-8", "replace").rsplit("/", 1)[-1]
    except Exception:                                        # noqa: BLE001
        zone = ""
    m = _ZONE_RE.search(zone) or _ZONE_RE.search(socket.getfqdn())
    _REGION.append(f"{m.group(1)}, zone {m.group(2)}" if m else "—")
    return _REGION[0]


@dataclass
class Snapshot:
    #: the cloud region (:func:`region`), never the host name
    host: str
    os: str
    cores: int
    uptime_s: Optional[float] = None
    cpu_pct: Optional[float] = None
    load: Optional[tuple[float, float, float]] = None
    mem_total: Optional[int] = None
    mem_avail: Optional[int] = None
    swap_total: Optional[int] = None
    swap_free: Optional[int] = None
    disks: list[tuple[str, int, int]] = field(default_factory=list)   # (path, used, total)
    procs: list[Proc] = field(default_factory=list)
    t: float = 0.0

    @property
    def mem_used(self) -> Optional[int]:
        if self.mem_total is None or self.mem_avail is None:
            return None
        return self.mem_total - self.mem_avail


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _cpu_times() -> Optional[tuple[int, int]]:
    """(busy, total) jiffies of all CPUs, from /proc/stat."""
    line = _read(PROC / "stat").split("\n", 1)[0].split()
    if not line or line[0] != "cpu":
        return None
    v = [int(x) for x in line[1:]]
    idle = v[3] + (v[4] if len(v) > 4 else 0)          # idle + iowait
    total = sum(v[:8])                                  # guest is inside user
    return total - idle, total


def _meminfo() -> dict[str, int]:
    out = {}
    for line in _read(PROC / "meminfo").splitlines():
        k, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            try:
                out[k] = int(parts[0]) * 1024
            except ValueError:
                pass
    return out


def _role(cmd: list[str]) -> Optional[tuple[str, str]]:
    """(role, name) of an atjte process from its command line, else None."""
    s = " ".join(cmd)
    if "atjte" not in s:
        return None
    if " bot " in f" {s} ":
        i = cmd.index("bot") if "bot" in cmd else -1
        path = Path(cmd[i + 1]) if 0 <= i < len(cmd) - 1 else None
        if path is not None and path.parent.name == "strategies":
            return "bot", f"{path.parents[1].name} / {path.name}"
        return "bot", path.name if path else "bot"
    if "gateway" in s:
        for a in cmd:
            if "/gateways/" in a.replace("\\", "/"):
                p = Path(a)
                return "gateway", p.name if p.parent.name else a
        tail = [a for a in cmd if not a.startswith("-")]
        return "gateway", tail[-1] if tail else "gateway"
    if "panel" in s:
        return "panel", "panel" + (" (web)" if "--web" in s or "web" in cmd else "")
    return "other", " ".join(Path(cmd[0]).name.split()) + " " + " ".join(cmd[1:3])


class Sampler:
    """Keeps the previous CPU counters so each sample gives the CPU use
    since the last one."""

    def __init__(self, paths: tuple = ()) -> None:
        self.paths = [Path(p) for p in paths] or [Path("/")]
        self._cpu: Optional[tuple[int, int]] = None
        self._procs: dict[int, tuple[int, float]] = {}   # pid -> (jiffies, t)

    def sample(self) -> Snapshot:
        now = time.time()
        snap = Snapshot(host=region(),
                        os=f"{platform.system()} {platform.release()}",
                        cores=os.cpu_count() or 1, t=now)
        linux = (PROC / "stat").exists()
        if linux:
            if self._cpu is None:             # the first: CPU use from the next one
                self._prime_procs(now)
            self._cpu_and_load(snap)
            self._memory(snap)
            snap.procs = self._read_procs(now)
        else:
            try:
                snap.load = os.getloadavg()                   # macOS
            except (AttributeError, OSError):
                pass
        seen = set()
        for p in self.paths:
            try:
                du = shutil.disk_usage(p)
            except OSError:
                continue
            key = (du.total, du.used)
            if key in seen:            # the same volume twice: once
                continue
            seen.add(key)
            snap.disks.append((str(p), du.used, du.total))
        return snap

    def _cpu_and_load(self, snap: Snapshot) -> None:
        cur = _cpu_times()
        if cur and self._cpu:
            busy, total = cur[0] - self._cpu[0], cur[1] - self._cpu[1]
            snap.cpu_pct = 100.0 * busy / total if total > 0 else 0.0
        self._cpu = cur
        la = _read(PROC / "loadavg").split()
        if len(la) >= 3:
            snap.load = (float(la[0]), float(la[1]), float(la[2]))
        up = _read(PROC / "uptime").split()
        if up:
            snap.uptime_s = float(up[0])

    @staticmethod
    def _memory(snap: Snapshot) -> None:
        m = _meminfo()
        snap.mem_total = m.get("MemTotal")
        snap.mem_avail = m.get("MemAvailable", m.get("MemFree"))
        snap.swap_total, snap.swap_free = m.get("SwapTotal"), m.get("SwapFree")

    @staticmethod
    def _stat(pid: int) -> Optional[tuple[int, int]]:
        """(utime + stime jiffies, start time in jiffies since boot)."""
        raw = _read(PROC / str(pid) / "stat")
        if not raw:
            return None
        rest = raw.rsplit(")", 1)[-1].split()        # after the (comm)
        try:
            return int(rest[11]) + int(rest[12]), int(rest[19])
        except (IndexError, ValueError):
            return None

    def _pids(self):
        for d in PROC.iterdir():
            if d.name.isdigit():
                yield int(d.name)

    def _prime_procs(self, now: float) -> None:
        for pid in self._pids():
            st = self._stat(pid)
            if st:
                self._procs[pid] = (st[0], now)

    def _read_procs(self, now: float) -> list[Proc]:
        boot = None
        up = _read(PROC / "uptime").split()
        if up:
            boot = now - float(up[0])
        out, seen = [], {}
        for pid in self._pids():
            cmd = [a for a in _read(PROC / str(pid) / "cmdline").split("\0") if a]
            who = _role(cmd) if cmd else None
            st = self._stat(pid)
            if st is None:
                continue
            seen[pid] = (st[0], now)
            if who is None:
                continue
            prev = self._procs.get(pid)
            cpu = None
            if prev and now > prev[1]:
                cpu = 100.0 * (st[0] - prev[0]) / HZ / (now - prev[1])
            rss = 0
            fields = _read(PROC / str(pid) / "statm").split()
            if len(fields) > 1:
                rss = int(fields[1]) * PAGE
            age = now - (boot + st[1] / HZ) if boot is not None else None
            out.append(Proc(pid, who[0], who[1], cpu, rss, age))
        self._procs = seen
        order = {"panel": 0, "gateway": 1, "bot": 2, "other": 3}
        out.sort(key=lambda p: (order.get(p.role, 9), p.name, p.pid))
        return out


# ── text helpers ──────────────────────────────────────────────────────────────
def size(n: Optional[float]) -> str:
    """Bytes as 812 MB / 3.8 GB; — for None."""
    if n is None:
        return "—"
    for unit, k in (("TB", 1 << 40), ("GB", 1 << 30), ("MB", 1 << 20), ("kB", 1 << 10)):
        if n >= k:
            v = n / k
            return f"{v:,.1f} {unit}" if v < 100 else f"{v:,.0f} {unit}"
    return f"{n:,.0f} B"


def level(pct: Optional[float], warn: float = 80.0, bad: float = 90.0) -> str:
    """'ok' / 'warn' / 'bad' for a use percentage."""
    if pct is None or pct < warn:
        return "ok"
    return "warn" if pct < bad else "bad"
