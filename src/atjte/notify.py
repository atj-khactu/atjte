"""Alerts to a phone or PagerDuty: the workspace's notification engine.

Any atjte process (a bot, a gateway, the panel) calls :func:`send`; it
returns at once and delivers on a thread of its own, so a slow or failing
channel never holds up trading. Every channel switched on whose level the
alert reaches gets it:

=========== ==================================== ===================================
channel     what it needs (``env/.env``)          on the phone
=========== ==================================== ===================================
pagerduty   ``pagerduty_routing_key`` (an Events  PagerDuty's app / call / SMS, per
            API v2 integration key)               the service's escalation policy
pushover    ``pushover_app_token``,               the Pushover app; a critical alert
            ``pushover_user_key``                 is an EMERGENCY: it repeats until
                                                  acknowledged
ntfy        ``ntfy_topic`` (+ ``ntfy_token``      the ntfy app subscribed to the
            for a protected topic)                topic
telegram    ``telegram_bot_token``,               a Telegram chat with the bot
            ``telegram_chat_id``
=========== ==================================== ===================================

Levels: ``info`` < ``warning`` < ``critical``. A channel sends an alert at
its own level or above (PagerDuty usually ``critical`` only).

The settings, in ``<workspace>/notify/notify.json`` (no secrets there)::

    {"channels": {"pagerduty": {"on": true, "level": "critical"},
                  "pushover":  {"on": true, "level": "warning"},
                  "ntfy":      {"on": false, "level": "warning",
                                "server": "https://ntfy.sh"},
                  "telegram":  {"on": false, "level": "warning"}},
     "repeat_s": 600}

The credentials live in the workspace's ``env/.env`` with the other keys
(the panel's Settings page writes both). An alert with a ``key`` is not
sent again by the same process within ``repeat_s`` (a refusal repeated
every second is one alert); PagerDuty also dedupes on it, and a ``resolve``
with the same key closes the incident. What was sent, and to where, is
appended to ``<workspace>/notify/sent.jsonl`` — never a credential.
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

DIR_NAME = "notify"
CONFIG_NAME = "notify.json"
LOG_NAME = "sent.jsonl"
LOG_MAX_BYTES = 2_000_000
LEVELS = ("info", "warning", "critical")
CHANNELS = ("pagerduty", "pushover", "ntfy", "telegram")
#: the ``env/.env`` names each channel needs (``optional``: may be empty)
SECRETS = {"pagerduty": ("pagerduty_routing_key",),
           "pushover": ("pushover_app_token", "pushover_user_key"),
           "ntfy": ("ntfy_topic", "ntfy_token"),
           "telegram": ("telegram_bot_token", "telegram_chat_id")}
OPTIONAL = frozenset({"ntfy_token"})
LABELS = {"pagerduty": "PagerDuty", "pushover": "Pushover", "ntfy": "ntfy",
          "telegram": "Telegram"}
DEFAULT_LEVEL = {"pagerduty": "critical", "pushover": "warning", "ntfy": "warning",
                 "telegram": "warning"}
NTFY_SERVER = "https://ntfy.sh"
REPEAT_S = 600.0
TIMEOUT_S = 10.0
RETRIES = 3

PAGERDUTY_URL = "https://events.pagerduty.com/v2/enqueue"
PUSHOVER_URL = "https://api.pushover.net/1/messages.json"
TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"

_sent: dict[str, float] = {}
_sent_lock = threading.Lock()


# ── settings ─────────────────────────────────────────────────────────────────
def _workspace(start=None):
    from atjte import workspace as W
    return W.current(Path(start)) if start else W.current()


def folder(ws) -> Path:
    return Path(ws.root) / DIR_NAME


def default_config() -> dict:
    return {"channels": {c: {"on": False, "level": DEFAULT_LEVEL[c],
                             **({"server": NTFY_SERVER} if c == "ntfy" else {})}
                         for c in CHANNELS},
            "repeat_s": REPEAT_S}


def load_config(ws) -> dict:
    """The workspace's settings, every channel present (defaults filled)."""
    cfg = default_config()
    try:
        raw = json.loads((folder(ws) / CONFIG_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    for c, v in ((raw.get("channels") or {}) if isinstance(raw, dict) else {}).items():
        if c in cfg["channels"] and isinstance(v, dict):
            ch = cfg["channels"][c]
            ch["on"] = bool(v.get("on", ch["on"]))
            if v.get("level") in LEVELS:
                ch["level"] = v["level"]
            if c == "ntfy" and v.get("server"):
                ch["server"] = str(v["server"]).rstrip("/")
    try:
        cfg["repeat_s"] = max(0.0, float(raw.get("repeat_s", REPEAT_S)))
    except (TypeError, ValueError, AttributeError):
        pass
    return cfg


def save_config(ws, cfg: dict) -> Path:
    d = folder(ws)
    d.mkdir(parents=True, exist_ok=True)
    p = d / CONFIG_NAME
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


def secrets(ws) -> dict[str, str]:
    """The channels' credentials from the workspace's ``env/.env``."""
    from atjte.credentials import parse_env_text
    try:
        env = parse_env_text(Path(ws.env_file).read_text(encoding="utf-8"))
    except OSError:
        return {}
    env = {k.lower(): v for k, v in env.items()}
    return {n: env.get(n, "") for names in SECRETS.values() for n in names}


def missing(channel: str, sec: dict) -> list[str]:
    """The credentials *channel* still needs (names only)."""
    return [n for n in SECRETS[channel] if n not in OPTIONAL and not sec.get(n)]


def channel_state(ws) -> dict[str, dict]:
    """Per channel: on, level, ready (credentials set), missing — never a value."""
    cfg, sec = load_config(ws), secrets(ws)
    return {c: {**cfg["channels"][c], "missing": missing(c, sec),
                "ready": not missing(c, sec),
                "set": [n for n in SECRETS[c] if sec.get(n)]}
            for c in CHANNELS}


# ── delivery ─────────────────────────────────────────────────────────────────
def _http_post(url: str, data: bytes, headers: dict) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            return r.status, r.read(2000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(2000).decode("utf-8", "replace")


#: the HTTP call (tests replace it)
post: Callable[[str, bytes, dict], tuple[int, str]] = _http_post


def _rank(level: str) -> int:
    return LEVELS.index(level) if level in LEVELS else len(LEVELS) - 1


def _form(d: dict) -> bytes:
    return urllib.parse.urlencode(d).encode()


def build(channel: str, level: str, title: str, text: str, *, key: str, resolve: bool,
          source: str, sec: dict, ch: dict) -> Optional[tuple[str, bytes, dict]]:
    """``(url, body, headers)`` of one channel's request, None when a
    resolve means nothing to it."""
    if channel == "pagerduty":
        body: dict[str, Any] = {"routing_key": sec["pagerduty_routing_key"],
                                "event_action": "resolve" if resolve else "trigger",
                                "dedup_key": key or f"{source}:{title}"[:255]}
        if not resolve:
            body["payload"] = {"summary": f"{title}: {text}"[:1024], "source": source,
                               "severity": {"info": "info", "warning": "warning"}
                               .get(level, "critical"),
                               "custom_details": {"text": text}}
        return PAGERDUTY_URL, json.dumps(body).encode(), {"Content-Type": "application/json"}
    if resolve:
        return None                                   # the phone apps get the info alert
    if channel == "pushover":
        prio = {"info": 0, "warning": 1}.get(level, 2)
        d = {"token": sec["pushover_app_token"], "user": sec["pushover_user_key"],
             "title": title[:250], "message": f"{text}\n— {source}"[:1024], "priority": prio}
        if prio == 2:                                 # emergency: repeats until acknowledged
            d.update(retry=120, expire=3600)
        return PUSHOVER_URL, _form(d), {"Content-Type": "application/x-www-form-urlencoded"}
    if channel == "ntfy":
        server = str(ch.get("server") or NTFY_SERVER).rstrip("/")
        h = {"Title": title.encode("ascii", "replace").decode()[:250],
             "Priority": {"info": "3", "warning": "4"}.get(level, "5"),
             "Tags": {"info": "information_source", "warning": "warning"}.get(level, "rotating_light")}
        if sec.get("ntfy_token"):
            h["Authorization"] = f"Bearer {sec['ntfy_token']}"
        url = f"{server}/{urllib.parse.quote(sec['ntfy_topic'], safe='')}"
        return url, f"{text}\n— {source}".encode("utf-8"), h
    if channel == "telegram":
        icon = {"info": "ℹ️", "warning": "⚠️"}.get(level, "🚨")
        return (TELEGRAM_URL.format(token=sec["telegram_bot_token"]),
                _form({"chat_id": sec["telegram_chat_id"],
                       "text": f"{icon} {title}\n{text}\n— {source}"[:4000],
                       "disable_web_page_preview": "true"}),
                {"Content-Type": "application/x-www-form-urlencoded"})
    raise ValueError(f"unknown channel {channel!r}")


def _scrub(text: str, sec: dict) -> str:
    for v in sec.values():
        if v and len(v) >= 6:
            text = text.replace(v, "***")
    return text


def deliver(ws, level: str, title: str, text: str, *, key: str = "", resolve: bool = False,
            source: str = "", only: Optional[str] = None) -> dict[str, str]:
    """Send now, on this thread: ``{channel: "ok" | why not}`` for each
    channel it was for. ``only``: that channel alone, switched on or not
    (the panel's test)."""
    cfg, sec = load_config(ws), secrets(ws)
    source = source or socket.gethostname()
    out: dict[str, str] = {}
    for c in CHANNELS:
        ch = cfg["channels"][c]
        if only is not None:
            if c != only:
                continue
        elif not ch["on"] or (not resolve and _rank(level) < _rank(ch["level"])):
            continue
        need = missing(c, sec)
        if need:
            out[c] = f"not set up: {', '.join(need)} missing in env/.env"
            continue
        req = build(c, level, title, text, key=key, resolve=resolve, source=source,
                    sec=sec, ch=ch)
        if req is None:
            continue
        url, body, headers = req
        why = ""
        for attempt in range(RETRIES):
            try:
                status, reply = post(url, body, headers)
            except Exception as e:                           # noqa: BLE001
                status, reply = 0, f"{type(e).__name__}: {e}"
            if 200 <= status < 300:
                why = "ok"
                break
            why = _scrub(f"HTTP {status}: {reply}"[:300], sec)
            if 400 <= status < 500 and status != 429:
                break                                 # a bad key: retrying will not help
            time.sleep(min(8.0, 1.0 * 2 ** attempt))
        out[c] = why
    _record(ws, level, title, text, key, resolve, source, out)
    return out


def _record(ws, level, title, text, key, resolve, source, out) -> None:
    if not out:
        return
    try:
        d = folder(ws)
        d.mkdir(parents=True, exist_ok=True)
        p = d / LOG_NAME
        if p.is_file() and p.stat().st_size > LOG_MAX_BYTES:
            os.replace(p, p.with_suffix(".jsonl.1"))
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": time.time(), "level": level, "title": title,
                                 "text": text[:500], "key": key, "resolve": resolve,
                                 "source": source, "result": out}) + "\n")
    except OSError:
        pass


def recent(ws, n: int = 20) -> list[dict]:
    """The last *n* alerts sent (newest last)."""
    try:
        lines = (folder(ws) / LOG_NAME).read_text(encoding="utf-8").splitlines()[-n:]
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


def send(level: str, title: str, text: str, *, key: str = "", resolve: bool = False,
         source: str = "", start=None, ws=None, wait: bool = False,
         log: Optional[Callable[[str], None]] = None) -> Optional[dict]:
    """An alert, delivered on a thread of its own (``wait``: on this one,
    returning the results). Never raises: an alert that cannot be sent is
    logged, it never stops the caller. ``start``: a path inside the
    workspace (a bot's or a gateway's folder)."""
    level = level if level in LEVELS else "critical"
    if key and not resolve:
        now = time.time()
        with _sent_lock:
            try:
                repeat = load_config(ws or _workspace(start))["repeat_s"]
            except Exception:                                # noqa: BLE001
                repeat = REPEAT_S
            if now - _sent.get(key, 0.0) < repeat:
                return None
            _sent[key] = now
    if resolve and key:
        with _sent_lock:
            _sent.pop(key, None)

    def run() -> Optional[dict]:
        try:
            w = ws or _workspace(start)
            out = deliver(w, level, title, text, key=key, resolve=resolve, source=source)
        except Exception as e:                               # noqa: BLE001
            if log:
                log(f"notify: {title!r} not sent ({type(e).__name__}: {e})")
            return None
        bad = {c: r for c, r in out.items() if r != "ok"}
        if bad and log:
            log(f"notify: {title!r}: " + "; ".join(f"{c} {r}" for c, r in bad.items()))
        return out

    if wait:
        return run()
    threading.Thread(target=run, name="notify", daemon=True).start()
    return None
