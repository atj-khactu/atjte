"""IB Gateway on this Linux server, installed and run from the Strategy Panel.

The atjte IBKR gateway (:mod:`atjte.gateways.ibkr`) needs Interactive
Brokers' own IB Gateway running and logged in on the same machine. This
module puts it there and keeps it up, with no desktop and no password stored:

- **Install** (the Gateways page, the "IB Gateway" row; or
  ``python -m atjte.panel.ibgw install``, as root): Ubuntu's own packages for
  a virtual display (Xvfb), its VNC server (x11vnc) and the browser VNC
  viewer (noVNC); IBKR's stable IB Gateway, with the Java it bundles; IBC
  (github.com/IbcAlpha/IBC, GPL-3.0), which answers IB Gateway's dialogs and
  runs its daily restart; and the ``atjte-ibgw`` systemd service that runs
  them, started at boot.
- **Login** is on IB Gateway's own login screen, drawn in the panel's
  Detail pane: the screen goes to the browser over the panel's own
  websocket (``/ibgw/vnc``, behind the panel's sign-in), and the VNC server
  listens on this machine's loopback only. No credential is written here:
  IBC runs with an empty login, so IB Gateway waits for you to type it. IBKR's
  two-factor approval is on your phone, as ever.
- **The daily restart**: IB Gateway restarts itself at :data:`RESTART_AT`
  (New York time, in CME's daily break) and stays logged in; IBKR asks for a
  full login again about once a week.

Everything lives in :data:`ROOT` (``/opt/atjte-ibgw``); the service is
:data:`UNIT`. The API listens on 4002 (paper) / 4001 (live), for this
machine only (``AcceptIncomingConnectionAction=reject``, no trusted IPs).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Optional

ROOT = Path("/opt/atjte-ibgw")
JTS = ROOT / "Jts"
IBC_DIR = ROOT / "ibc"
SETTINGS = ROOT / "settings"
DOWNLOADS = ROOT / "downloads"
CONFIG = ROOT / "config.ini"
STATE = ROOT / "state.json"
RUN = ROOT / "run.sh"
INSTALL_LOG = ROOT / "install.log"
INSTALL_PID = ROOT / "install.pid"
UNIT = "atjte-ibgw"
UNIT_FILE = Path("/etc/systemd/system") / f"{UNIT}.service"

#: the virtual display and its VNC server (loopback only)
DISPLAY = ":99"
#: the virtual screen: wide enough for IBKR's longest message boxes (a failed
#: login's runs ~1450 px on one line), 16:9 to fill the panel's pane
SCREEN = "1600x900x24"
VNC_PORT = 5901
#: IB Gateway's API port by trading mode
API_PORTS = {"paper": 4002, "live": 4001}
MODES = tuple(API_PORTS)
#: IB Gateway's daily restart, New York time: in CME's daily break (17:00-18:00)
RESTART_AT = "05:15 PM"
TIMEZONE = "America/New_York"

CHANNEL = "stable"
IBKR_BASE = f"https://download2.interactivebrokers.com/installers/ibgateway/{CHANNEL}-standalone"
VERSION_URL = f"{IBKR_BASE}/version.json"
INSTALLER_URL = f"{IBKR_BASE}/ibgateway-{CHANNEL}-standalone-linux-x64.sh"
IBC_RELEASE_URL = "https://api.github.com/repos/IbcAlpha/IBC/releases/latest"
#: Ubuntu / Debian packages: the display, its VNC server, the browser viewer,
#: unzip for IBC, the X libraries IB Gateway's Java draws with, a font
PACKAGES = ("xvfb", "x11vnc", "novnc", "unzip", "libxtst6", "libxrender1", "libxi6",
            "libxext6", "fontconfig", "fonts-dejavu-core")
#: where the novnc package puts the viewer (served at /ibgw-novnc/)
NOVNC_DIR = Path("/usr/share/novnc")
#: generic: no user or machine detail goes to GitHub or IBKR
USER_AGENT = "atjte-ibgw-installer"


# ── where it can run ─────────────────────────────────────────────────────────
def supported() -> tuple[bool, str]:
    """``(True, "")`` on a Linux server the panel runs on as root with
    systemd and apt; else ``(False, why)``."""
    if not sys.platform.startswith("linux"):
        return False, "IB Gateway is installed from the panel on a Linux server only"
    if os.geteuid() != 0:
        return False, "the panel does not run as root here: it cannot install system packages"
    if not shutil.which("systemctl") or not shutil.which("apt-get"):
        return False, "this server has no systemd / apt"
    return True, ""


def shown() -> bool:
    """Whether the Gateways page lists the IB Gateway row: on Linux."""
    return sys.platform.startswith("linux")


# ── the state on disk ────────────────────────────────────────────────────────
def read_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(**kw) -> dict:
    doc = {**read_state(), **kw}
    ROOT.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    tmp.replace(STATE)
    return doc


def installed() -> bool:
    st = read_state()
    return bool(st.get("installed")) and RUN.exists() and UNIT_FILE.exists()


def mode() -> str:
    m = str(read_state().get("mode") or "paper")
    return m if m in MODES else "paper"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    try:                                       # a zombie or a reused pid: not ours
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ")
    except OSError:
        return True
    return b"atjte.panel.ibgw" in cmd


def installing() -> bool:
    try:
        return _pid_alive(int(INSTALL_PID.read_text().strip()))
    except (OSError, ValueError):
        return False


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _run(cmd: list, timeout: float = 10.0) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)


def service_state() -> str:
    """systemd's word for the service: active, activating, inactive, failed …"""
    if not UNIT_FILE.exists():
        return "not installed"
    _rc, out = _run(["systemctl", "is-active", UNIT], timeout=5)
    return out.strip().splitlines()[0] if out.strip() else "unknown"


def mem_available_mb() -> Optional[int]:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def tail(path: Path, n: int = 40) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 64 * 1024))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-n:])


def service_log(n: int = 40) -> str:
    _rc, out = _run(["journalctl", "-u", UNIT, "-n", str(n), "--no-pager", "-o", "short-iso"],
                    timeout=5)
    return out.strip()


def status() -> dict:
    """What the Gateways page shows: one read, cheap enough for every refresh."""
    ok, why = supported()
    st = read_state()
    busy = installing()
    m = mode()
    svc = service_state() if ok else "—"
    out = {"supported": ok, "why": why, "installed": installed(), "installing": busy,
           "mode": m, "version": st.get("version"), "ibc": st.get("ibc_version"),
           "service": svc, "api_port": API_PORTS[m], "mem_mb": mem_available_mb(),
           "error": st.get("error")}
    # logged in: its API port is open. Both are read, so a login in the
    # other mode (chosen on its own screen) is seen too: api_mode
    up = ({x: port_open(p) for x, p in API_PORTS.items()}
          if ok and out["installed"] else {})
    out["api_up"] = bool(up.get(m))
    out["api_mode"] = m if out["api_up"] else next((x for x, u in up.items() if u), None)
    out["screen_up"] = ok and out["installed"] and port_open(VNC_PORT)
    out["log"] = tail(INSTALL_LOG) if busy or not out["installed"] else service_log()
    return out


# ── the files it writes (pure: tested) ───────────────────────────────────────
# ── an IBKR gateway on this IB Gateway: the panel shows the two as one ─────
#: TWS addresses that are this machine
_LOCAL = ("127.0.0.1", "localhost", "::1", "")


def mode_of_port(port) -> Optional[str]:
    """``paper`` / ``live``: the mode whose API port *port* is (None: neither)."""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return None
    return next((m for m, x in API_PORTS.items() if x == p), None)


def serves(cfg: dict) -> bool:
    """Does an IBKR gateway (its gateway.json, *cfg*) use the IB Gateway on
    this machine: its TWS host this machine, its port an IB Gateway API port?"""
    return (str(cfg.get("host") or "").strip().lower() in _LOCAL
            and mode_of_port(cfg.get("port")) is not None)


def pending() -> Optional[dict]:
    """The IBKR gateway to start once IB Gateway is logged in, from a Start
    pressed before the login: ``{"dir", "ws", "t"}`` (None: none)."""
    p = read_state().get("start_after_login")
    return p if isinstance(p, dict) and p.get("dir") else None


def set_pending(gateway_dir, ws_root) -> None:
    write_state(start_after_login={"dir": str(gateway_dir), "ws": str(ws_root),
                                   "t": time.time()})


def clear_pending() -> None:
    write_state(start_after_login=None)


def config_ini(trading_mode: str) -> str:
    """IBC's settings: NO credentials (IB Gateway waits for them on its own
    screen), the API for this machine only, read-write, the daily restart
    in CME's break."""
    if trading_mode not in MODES:
        raise ValueError(f"trading mode {trading_mode!r}: paper or live")
    return "\n".join([
        "# written by atjte (atjte.panel.ibgw): edit through the Strategy Panel",
        "# no login is stored here: type it on IB Gateway's screen in the panel",
        "IbLoginId=",
        "IbPassword=",
        "FIX=no",
        f"TradingMode={trading_mode}",
        "AcceptIncomingConnectionAction=reject",
        "TrustedTwsApiClientIPs=",
        "ReadOnlyApi=no",
        "AcceptNonBrokerageAccountWarning=yes",
        "AllowBlindTrading=no",
        "ExistingSessionDetectedAction=primary",
        "ReloginAfterSecondFactorAuthenticationTimeout=yes",
        "SecondFactorAuthenticationExitInterval=60",
        f"AutoRestartTime={RESTART_AT}",
        "ColdRestartTime=",
        "StoreSettingsOnServer=no",
        "MinimizeMainWindow=no",
        "CommandServerPort=0",
        "LogStructureScope=known",
        "",
    ])


def run_sh(major: str, java_dir: Optional[str]) -> str:
    """The service's script: the virtual display, its VNC server (loopback
    only, no password: the panel's sign-in guards it), then IBC with IB
    Gateway in the foreground; when it exits, systemd starts it all again."""
    java = f" --java-path={java_dir}" if java_dir else ""
    return f"""#!/bin/bash
# written by atjte (atjte.panel.ibgw): IB Gateway for the atjte IBKR gateway
set -u
export DISPLAY={DISPLAY}
export TZ={TIMEZONE}
Xvfb {DISPLAY} -screen 0 {SCREEN} -nolisten tcp &
XPID=$!
for i in $(seq 1 50); do xdpyinfo -display {DISPLAY} >/dev/null 2>&1 && break; sleep 0.2; done
x11vnc -display {DISPLAY} -localhost -rfbport {VNC_PORT} -forever -shared -nopw -quiet \\
  -noxdamage -noxrecord -bg -o {ROOT}/x11vnc.log
trap 'pkill -f "x11vnc -display {DISPLAY}"; kill $XPID 2>/dev/null' EXIT
"{IBC_DIR}/scripts/ibcstart.sh" {major} --gateway --tws-path={JTS} \\
  --tws-settings-path={SETTINGS} --ibc-path={IBC_DIR} --ibc-ini={CONFIG}{java}
"""


def unit_file() -> str:
    return f"""[Unit]
Description=IB Gateway for atjte (virtual display, VNC on loopback, IBC)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={RUN}
Restart=always
RestartSec=10
KillMode=control-group
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
"""


def parse_version(text: str) -> tuple[str, str]:
    """IBKR's version.json (a JSONP call) as ``(version, major)``:
    ``"10.37.1l"`` → ``("10.37.1l", "1037")``, the folder IBC looks for."""
    m = re.search(r'"buildVersion"\s*:\s*"(\d+)\.(\d+)([^"]*)"', text)
    if not m:
        raise ValueError("no buildVersion in IBKR's version.json")
    return f"{m.group(1)}.{m.group(2)}{m.group(3)}", f"{m.group(1)}{m.group(2)}"


def pick_ibc_asset(release: dict) -> tuple[str, str]:
    """``(name, url)`` of the Linux zip of a GitHub release document."""
    for a in release.get("assets") or []:
        name = str(a.get("name") or "")
        if name.startswith("IBCLinux") and name.endswith(".zip"):
            return name, str(a["browser_download_url"])
    raise ValueError("IBC's latest release has no IBCLinux zip")


# ── installing (as root, in a process of its own) ────────────────────────────
def _log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


def _fetch(url: str, timeout: float = 30.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:      # noqa: S310 (fixed https)
        return r.read()


def _download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r, part.open("wb") as fh:  # noqa: S310
        size = int(r.headers.get("Content-Length") or 0)
        got, step = 0, 10
        _log(f"downloading {url} ({size / 1e6:.0f} MB)" if size else f"downloading {url}")
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
            got += len(chunk)
            if size and got * 100 // size >= step:
                _log(f"  {got * 100 // size}%  ({got / 1e6:.0f} MB)")
                step += 10
    part.replace(dest)


def _sh(cmd: list, **kw) -> None:
    _log("$ " + " ".join(cmd))
    p = subprocess.run(cmd, stdout=sys.stdout, stderr=subprocess.STDOUT, **kw)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]} exited {p.returncode}")


def _java_dir(prog: Path) -> Optional[str]:
    for cand in [prog / "jre" / "bin"] + sorted(prog.glob("**/bin")):
        if (cand / "java").exists():
            return str(cand)
    return None


def install(trading_mode: str = "paper") -> None:
    """Everything, step by step, to stdout (the panel's install.log)."""
    if trading_mode not in MODES:
        raise ValueError(f"trading mode {trading_mode!r}: paper or live")
    ok, why = supported()
    if not ok:
        raise RuntimeError(why)
    write_state(error=None, mode=trading_mode)
    _log("1/5  system packages: " + " ".join(PACKAGES))
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
    _sh(["apt-get", "update", "-q"], env=env)
    _sh(["apt-get", "install", "-y", "-q", "--no-install-recommends", *PACKAGES, "x11-utils"],
        env=env)

    _log(f"2/5  IB Gateway ({CHANNEL}) from IBKR")
    version, major = parse_version(_fetch(VERSION_URL).decode("utf-8", "replace"))
    _log(f"  version {version} (folder {major})")
    prog = JTS / "ibgateway" / major
    if (prog / "jars").is_dir():
        _log(f"  already installed in {prog}")
    else:
        inst = DOWNLOADS / f"ibgateway-{version}-linux-x64.sh"
        _download(INSTALLER_URL, inst)
        inst.chmod(0o755)
        _sh(["sh", str(inst), "-q", "-dir", str(prog)])
        if not (prog / "jars").is_dir():
            raise RuntimeError(f"the installer left no {prog / 'jars'}")
    java = _java_dir(prog)
    _log(f"  java: {java or 'not bundled - IBC looks for one'}")

    _log("3/5  IBC (github.com/IbcAlpha/IBC)")
    rel = json.loads(_fetch(IBC_RELEASE_URL))
    name, url = pick_ibc_asset(rel)
    z = DOWNLOADS / name
    _download(url, z)
    if IBC_DIR.exists():
        shutil.rmtree(IBC_DIR)
    IBC_DIR.mkdir(parents=True)
    with zipfile.ZipFile(z) as zf:
        zf.extractall(IBC_DIR)
    for f in list(IBC_DIR.glob("*.sh")) + list(IBC_DIR.glob("scripts/*.sh")):
        f.chmod(0o755)
    if not (IBC_DIR / "scripts" / "ibcstart.sh").exists():
        raise RuntimeError("the IBC zip has no scripts/ibcstart.sh")

    _log("4/5  settings and the service")
    SETTINGS.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(config_ini(trading_mode), encoding="utf-8")
    CONFIG.chmod(0o600)
    RUN.write_text(run_sh(major, java), encoding="utf-8")
    RUN.chmod(0o755)
    UNIT_FILE.write_text(unit_file(), encoding="utf-8")
    _sh(["systemctl", "daemon-reload"])
    _sh(["systemctl", "enable", UNIT])
    write_state(installed=True, version=version, major=major, java=java,
                ibc_version=str(rel.get("tag_name") or name), installed_at=time.time())

    _log("5/5  starting IB Gateway")
    _sh(["systemctl", "restart", UNIT])
    _log(f"done: log in on IB Gateway's screen in the panel ({trading_mode}, API port "
         f"{API_PORTS[trading_mode]})")


def start_install(trading_mode: str) -> str:
    """The panel's Install: :func:`install` in a process of its own (it
    outlives a panel restart), its output in :data:`INSTALL_LOG`."""
    ok, why = supported()
    if not ok:
        raise RuntimeError(why)
    if installing():
        return "the install is already running"
    if trading_mode not in MODES:
        raise ValueError(f"trading mode {trading_mode!r}: paper or live")
    ROOT.mkdir(parents=True, exist_ok=True)
    log = INSTALL_LOG.open("w", encoding="utf-8")
    p = subprocess.Popen([sys.executable, "-m", "atjte.panel.ibgw", "install", "--mode", trading_mode],
                         stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         start_new_session=True, cwd=str(ROOT))
    log.close()
    INSTALL_PID.write_text(str(p.pid))
    return f"installing IB Gateway ({trading_mode}): it takes a few minutes"


# ── running it ───────────────────────────────────────────────────────────────
def control(action: str) -> str:
    """start / stop / restart the service."""
    if action not in ("start", "stop", "restart"):
        raise ValueError(action)
    if not installed():
        raise RuntimeError("IB Gateway is not installed")
    rc, out = _run(["systemctl", action, UNIT], timeout=40)
    if rc != 0:
        raise RuntimeError(out.strip()[-200:] or f"systemctl {action} failed")
    return {"start": "IB Gateway starting: log in on its screen",
            "stop": "IB Gateway stopped", "restart": "IB Gateway restarting: log in again on its screen"}[action]


def set_mode(trading_mode: str) -> str:
    """Paper or live: IBC's settings, then a restart (a new login) if running."""
    if trading_mode not in MODES:
        raise ValueError(f"trading mode {trading_mode!r}: paper or live")
    write_state(mode=trading_mode)
    if not installed():
        return f"{trading_mode}: used by the install"
    CONFIG.write_text(config_ini(trading_mode), encoding="utf-8")
    if service_state() in ("active", "activating"):
        control("restart")
        return f"switched to {trading_mode}: IB Gateway restarts, log in again (API port {API_PORTS[trading_mode]})"
    return f"switched to {trading_mode} (API port {API_PORTS[trading_mode]})"


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m atjte.panel.ibgw", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("install", help="install IB Gateway, IBC and the service (as root)")
    i.add_argument("--mode", choices=MODES, default="paper")
    sub.add_parser("status", help="print the status as JSON")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        print(json.dumps({k: v for k, v in status().items() if k != "log"}, indent=1))
        return 0
    try:
        install(a.mode)
    except Exception as e:                                   # noqa: BLE001
        _log(f"FAILED: {type(e).__name__}: {e}")
        write_state(error=f"{type(e).__name__}: {e}"[:300])
        return 1
    finally:
        try:
            INSTALL_PID.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
