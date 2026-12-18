"""What the panel's page CHANGES: every button that writes, as one table of
actions (:data:`ACTIONS`), each a call into the panel's own modules —
:mod:`.edit` for a strategy's
settings, :mod:`.importer` and :mod:`atjte.presets` for strategies and
templates, :mod:`.gateway_ctl` for gateways, :mod:`.ibgw`, :mod:`.procs`,
:mod:`atjte.clock`, :mod:`.workspaces` and :mod:`atjte.notify`. Nothing here
has logic of its own beyond reading the request: a refusal is the module's
own, and a :class:`webapp.ActionError` carries it to the page.

:func:`run` is called by ``POST /api/action`` (:mod:`.web`), which checks the
page's address, its token and the JSON first and writes every call to the
audit (:func:`audit_entry`: the names of what changed, never a value — a
gateway's keys and a notification channel's tokens go through here).

The read side is :mod:`.webapp`; the forms' shapes (which settings, their
choices) are built here too (:func:`strategy_form`, :func:`gateway_form`),
next to the saves that read them back.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable, Optional

from . import data, webapp
from .webapp import ActionError, gateway_id, strategy_state

#: secrets never go back to the page: a saved one shows as set / not set
MASK = "•" * 8


def _strategy(ws, key: str) -> data.Strategy:
    s = data.strategies(ws).get(str(key or ""))
    if s is None:
        raise ActionError("no such strategy in this workspace")
    return s


def _gateway(ws, gid: str) -> data.Gateway:
    g = next((g for g in data.gateways(ws) if gateway_id(g) == gid), None)
    if g is None:
        raise ActionError("no such gateway in this workspace")
    return g


def _text(body: dict, name: str, limit: int = 200) -> str:
    v = body.get(name)
    if v is None:
        return ""
    if not isinstance(v, (str, int, float)):
        raise ActionError(f"{name}: a text")
    return str(v).strip()[:limit]


# ── a strategy's settings ────────────────────────────────────────────────────
def _jsonable(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return repr(v)


def strategy_form(ws, key: str) -> Optional[dict]:
    """The Settings view's form: every setting of
    :func:`data.settings_sections`, how it is edited (a list of choices or a
    text box, :func:`edit.choices`) and why not where it is not,
    the gateways' markets for SYMBOL, and the file's digest (a save is
    refused when the file changed since)."""
    from . import edit
    s = data.strategies(ws).get(key)
    if s is None:
        return None
    sections = []
    symbols: dict = {}
    hedge_symbols: dict = {}
    for cat, items in data.settings_sections(s, ws):
        rows = []
        for st in items:
            if st.kind == "secret":
                continue
            row = {"rk": f"{cat}:{st.name}", "name": st.name, "label": st.label or st.name,
                   "kind": st.kind, "editable": st.editable,
                   "why": edit.why_not_editable(st), "text": edit.as_text(st),
                   "value": _jsonable(st.value), "shown": st.shown,
                   "source": st.source, "inherited": st.inherited, "missing": st.missing,
                   "required": st.required,
                   "help": (st.spec.help if st.spec is not None else "") or "",
                   "choices": None}
            opts = edit.choices(st)
            if opts is not None:
                row["choices"] = [[lbl, _jsonable(v)] for lbl, v in opts]
            if st.kind in ("symbol", "hedge_symbol"):
                into = symbols if st.kind == "symbol" else hedge_symbols
                for gw, m in (st.options or {}).items():
                    into[gw] = {"symbols": None if m.symbols is None else list(m.symbols),
                                "taken": {sym: o.text() for sym, o in
                                          (getattr(m, "taken", None) or {}).items()}}
            markets = (st.options or {}).get("markets") if st.kind == "input" else None
            if markets is not None:
                row["markets"] = list(markets)
            rows.append(row)
        if rows:
            sections.append({"title": cat, "settings": rows})
    st = data.status(s)
    return {"key": s.key, "label": s.label, "digest": edit.digest(s),
            "running": bool(st.get("running")), "live_setting": bool(s.live_setting),
            "sections": sections, "symbols": symbols, "hedge_symbols": hedge_symbols,
            "cross": s.cross}


def _hedge_symbol_problem(ws, s: data.Strategy, gw: Optional[str], value) -> Optional[str]:
    """HEDGE SYMBOL's check: one of the hedge gateway's symbols, not one
    another project hedges there."""
    from . import importer
    if not value:
        return None
    if not gw:
        return "pick a HEDGE GATEWAY first"
    m = importer.hedge_symbol_choices(ws, s.project_dir).get(gw)
    if m is not None and m.symbols is not None and value not in m.symbols:
        who = (getattr(m, "taken", None) or {}).get(value)
        return (f"already hedged there by {who.text()}" if who
                else f"not a hedge symbol of {gw}")
    return None


def _symbol_problem(ws, s: data.Strategy, gw: Optional[str], value) -> Optional[str]:
    """SYMBOL's own check (the form's ``_symbol_problem``): one of the
    gateway's markets, and not one another strategy trades through it."""
    from . import importer
    if not value:
        return None
    if not gw:
        return "pick a GATEWAY first"
    m = importer.symbol_choices(ws, s.project_dir).get(gw)
    if m is not None and m.symbols is not None and value not in m.symbols:
        who = (getattr(m, "taken", None) or {}).get(value)
        return (f"already traded through this gateway by {who.text()}" if who
                else f"not a market of {gw}")
    return None


def strategy_save(ws, body: dict) -> str:
    """Save the changes of the Settings view: ``changes`` maps a setting
    (``<section>:<name>``) to ``{"value": ...}`` (a choice's own value) or
    ``{"raw": "..."}`` (the text typed). All are checked first, then
    written as :func:`edit.save` writes them (the gateway
    first, LIVE_TRADING last). Going LIVE needs ``live_confirmed``."""
    from . import edit
    s = _strategy(ws, body.get("id"))
    changes = body.get("changes")
    if not isinstance(changes, dict) or not changes:
        raise ActionError("nothing to save")
    if len(changes) > 200:
        raise ActionError("too many changes at once")
    if edit.digest(s) != str(body.get("digest") or ""):
        raise ActionError("the settings file changed since the page read it: reload the "
                          "settings and edit again")
    settings = {f"{cat}:{x.name}": x for cat, items in data.settings_sections(s, ws)
                for x in items}
    staged = []
    gw_now = next((x.value for x in settings.values() if x.kind == "gateway"), None)
    hgw_now = next((x.value for x in settings.values() if x.kind == "hedge_gateway"), None)
    for rk, ch in changes.items():
        st = settings.get(str(rk))
        if st is None or not isinstance(ch, dict):
            raise ActionError(f"{str(rk).split(':', 1)[-1]}: not a setting of this strategy")
        if not st.editable:
            raise ActionError(f"{st.name}: {edit.why_not_editable(st) or 'not editable here'}")
        try:
            value = edit.parse(st, ch["value"] if "value" in ch else str(ch.get("raw") or ""))
        except ValueError as e:
            raise ActionError(f"{st.name}: {e}") from None
        if st.kind != "live":                       # LIVE's check reads the saved files
            why = edit.problem(s, st, value)
            if why:
                raise ActionError(f"{st.name}: {why}")
        if st.kind == "gateway":
            gw_now = value
        if st.kind == "hedge_gateway":
            hgw_now = value
        staged.append((st, value))
    for st, value in staged:
        if st.kind == "symbol":
            why = _symbol_problem(ws, s, gw_now, value)
            if why:
                raise ActionError(f"{st.name}: {why}")
        if st.kind == "hedge_symbol":
            why = _hedge_symbol_problem(ws, s, hgw_now, value)
            if why:
                raise ActionError(f"{st.name}: {why}")
        if st.kind == "live" and value is True and not body.get("live_confirmed"):
            raise ActionError("going LIVE is confirmed on the page first")
    order = {"gateway": 0, "symbol": 1, "hedge_gateway": 1.2, "hedge_symbol": 1.4, "live": 3}
    saved = []
    for st, value in sorted(staged, key=lambda sv: order.get(sv[0].kind, 2)):
        try:
            edit.save(s, st, value, edit.digest(s))
        except ValueError as e:
            done = f" ({', '.join(saved)} saved before it)" if saved else ""
            raise ActionError(f"{st.name}: {e}{done}") from None
        saved.append(st.name)
    running = bool(data.status(s).get("running"))
    return (f"Saved {', '.join(saved)}."
            + (" The bot is running on its old settings: Restart it to apply them."
               if running else ""))


# ── a strategy: start / stop / restart, and what the right-click menu does ──
def strategy_restart(ws, body: dict) -> str:
    """Stop, then start again once it has stopped (in the background, as
    the panel's Restart): only a running bot, in the mode confirmed."""
    from . import procs
    s = _strategy(ws, body.get("id"))
    if strategy_state(s, data.status(s)) != "running":
        raise ActionError(f"{s.label} is not running")
    live = "LIVE" if s.live_setting else "DRY"
    mode = _text(body, "mode")
    if mode != live:
        raise ActionError(f"{s.label} is set to {live} now, not {mode or '—'}: reload and "
                          f"confirm again")
    procs.request_stop(s.dir)

    def again() -> None:
        if not procs.wait_until(lambda: not data.status(s)["running"]):
            return                                  # did not stop within a minute: left so
        try:
            webapp.strategy_action(ws, s.key, "start", live)
        except ActionError:
            pass
    threading.Thread(target=again, name=f"restart-{s.project}", daemon=True).start()
    return (f"Restarting {s.label}: it cancels its orders, stops, and starts again in "
            f"{'LIVE' if live == 'LIVE' else 'DRY RUN'} (within a minute).")


def _stopped(s: data.Strategy) -> None:
    if data.status(s)["running"]:
        raise ActionError(f"{s.project}'s bot is running: stop it first")


def strategy_rename_folder(ws, body: dict) -> str:
    from . import importer
    s = _strategy(ws, body.get("id"))
    _stopped(s)
    new = _text(body, "name", 80)
    if not new or new == s.project:
        raise ActionError("a new project name")
    why = importer.name_error(ws, new)
    if why:
        raise ActionError(why)
    try:
        dest = importer.rename_project(ws, s.project_dir, new)
    except ValueError as e:
        raise ActionError(str(e)) from None
    return f"Renamed {s.project} to {dest.name}."


def strategy_duplicate(ws, body: dict) -> str:
    from . import importer
    s = _strategy(ws, body.get("id"))
    try:
        dest = importer.duplicate_project(ws, s.project_dir)
    except ValueError as e:
        raise ActionError(str(e)) from None
    return (f"{s.project} duplicated as {dest.parent.parent.name}: the same settings, in DRY "
            f"RUN, under Unassigned (pick its GATEWAY and SYMBOL in its Settings).")


def strategy_remove(ws, body: dict) -> str:
    from . import importer
    s = _strategy(ws, body.get("id"))
    _stopped(s)
    try:
        dest = importer.remove_project(ws, s.project_dir)
    except ValueError as e:
        raise ActionError(str(e)) from None
    return f"Removed {s.project}: moved to {dest} (nothing erased)."


def strategy_save_preset(ws, body: dict) -> str:
    from . import importer
    from .. import presets
    s = _strategy(ws, body.get("id"))
    if s.manifest is None:
        raise ActionError(f"{s.project}: its template is not installed")
    name = _text(body, "name", 80)
    why = presets.name_error(name)
    if why:
        raise ActionError(why)
    try:
        p = importer.save_preset(ws, s.project_dir, name, replace=bool(body.get("replace")))
    except ValueError as e:
        raise ActionError(str(e)) from None
    return (f"Saved as {s.manifest.name} ▸ {p.name}: {len(p.inputs)} settings, "
            f"{p.market_text}. The Strategies tab lists it.")


# ── templates and saved strategies (the Strategies tab, New Strategy) ───────
def _templates(ws) -> list:
    from . import packages
    return packages.entries(ws)


def _template(ws, path: str):
    """A template of THIS workspace's packages/ by its listed path (never
    any path the page names)."""
    e = next((e for e in _templates(ws) if str(e.path) == str(path or "")), None)
    if e is None:
        raise ActionError("no such template in this workspace's packages/")
    return e


def _preset(ws, template: str, name: str):
    from .. import presets
    p = presets.find(ws, str(template or ""), str(name or ""))
    if p is None:
        raise ActionError("no such saved strategy")
    return p


def template_add(ws, body: dict) -> str:
    """New Strategy → a template: added at once, DRY RUN, unassigned."""
    from . import importer
    e = _template(ws, body.get("path"))
    if e.package is None:
        raise ActionError(f"{e.label} is not a package this panel can add (open it on the "
                          f"Strategies tab)")
    try:
        dest = importer.add(ws, e.path)
    except Exception as x:                                   # noqa: BLE001
        raise ActionError(str(x)) from None
    picks = ("GATEWAY, SYMBOL, HEDGE GATEWAY and HEDGE SYMBOL"
             if (e.package.base == importer.CROSS) else "GATEWAY and SYMBOL")
    return (f"Added as {dest.parent.parent.name}/{dest.name}, in DRY RUN, under Unassigned: "
            f"pick its {picks} in its Settings.")


def package_import(ws, body: dict) -> str:
    """The Strategies tab's Import: a strategy package (a folder holding
    strategy.json and its code, or its .zip) from a path ON THIS SERVER,
    copied into the workspace's packages/ (:func:`packages.add_to_workspace`),
    or one saved strategy (a preset's .json file) of a template the
    workspace has (:func:`packages.import_preset`). Nothing is installed or
    run: the template is then checked and imported from the tab, "I trust
    this code" ticked."""
    from .. import presets
    from . import packages
    raw = _text(body, "path", 1000)
    if not raw:
        raise ActionError("the package's path on this server")
    src = Path(raw).expanduser()
    if not src.exists():
        raise ActionError(f"{src}: no such folder or file on this server")
    replace = body.get("replace") is True
    if src.is_file() and src.suffix.lower() == presets.SUFFIX:
        try:
            p = packages.import_preset(ws, src, replace=replace)
        except presets.PresetExists as e:
            raise ActionError(f"{e}: import again with Replace to swap it") from None
        except Exception as e:                               # noqa: BLE001
            raise ActionError(str(e)[:400]) from None
        return f"Saved strategy {p.template} ▸ {p.name} imported. The Strategies tab lists it."
    notes: list = []
    try:
        dest, m = packages.add_to_workspace(ws, src, replace=replace, notes=notes)
    except packages.Exists as e:
        raise ActionError(f"the workspace already has a package named {e.dest.name} with other "
                          f"code ({e.dest}): import again with Replace to swap it") from None
    except Exception as e:                                   # noqa: BLE001
        raise ActionError(str(e)[:400]) from None
    return f"{m.label} is in {dest}. " + " ".join(str(n) for n in notes)


def template_import(ws, body: dict) -> str:
    """The Strategies tab's Import strategy: the template checked, its code
    hash as the page showed it, a project name, and "I trust this code"."""
    from . import importer
    e = _template(ws, body.get("path"))
    if body.get("trust") is not True:
        raise ActionError("tick \"I trust this code\" first")
    digest = _text(body, "digest", 128)
    name = _text(body, "name", 80)
    try:
        chk = importer.check(ws, e.path)
    except Exception as x:                                   # noqa: BLE001
        raise ActionError(str(x)) from None
    if chk.code_hash != digest:
        raise ActionError("the template's code changed since the page checked it: check it "
                          "again")
    if not chk.importable:
        raise ActionError(f"a {chk.manifest.base} strategy: this panel imports Single- and "
                          f"Cross-Exchange ones")
    try:
        dest = importer.run(ws, e.path, digest, name)
    except Exception as x:                                   # noqa: BLE001
        raise ActionError(str(x)) from None
    picks = ("GATEWAY, SYMBOL, HEDGE GATEWAY and HEDGE SYMBOL" if chk.cross
             else "GATEWAY and SYMBOL")
    return (f"Imported as {dest.parent.parent.name}/{dest.name}, in DRY RUN, under "
            f"Unassigned: pick its {picks} in its Settings.")


def template_favorite(ws, body: dict) -> str:
    from . import prefs
    e = _template(ws, body.get("path"))
    if e.package is None:
        raise ActionError("not a template")
    on = not prefs.is_favorite(ws, e.package.name)
    prefs.set_favorite(ws, e.package.name, on)
    return f"{e.label}: {'a favorite' if on else 'no longer a favorite'}."


def template_export(ws, body: dict) -> str:
    from .. import presets
    e = _template(ws, body.get("path"))
    try:
        dest, n = presets.bundle(ws, e.path, presets.exports_dir(ws))
    except Exception as x:                                   # noqa: BLE001
        raise ActionError(str(x)) from None
    return f"Exported to {dest} (the template + {n} saved strateg{'y' if n == 1 else 'ies'})."


def _package_of(ws, template: str) -> Path:
    e = next((e for e in _templates(ws) if e.package is not None
              and e.package.name == template), None)
    if e is None:
        raise ActionError(f"the template {template} is not in this workspace's packages/")
    return e.path


def preset_add(ws, body: dict) -> str:
    from . import importer
    p = _preset(ws, body.get("template"), body.get("name"))
    try:
        dest, notes = importer.add_preset(ws, _package_of(ws, p.template), p)
    except ActionError:
        raise
    except Exception as x:                                   # noqa: BLE001
        raise ActionError(str(x)) from None
    return f"Added as {dest.parent.parent.name}/{dest.name}, in DRY RUN. " + " ".join(notes)


def preset_rename(ws, body: dict) -> str:
    from .. import presets
    p = _preset(ws, body.get("template"), body.get("name"))
    new = _text(body, "new", 80)
    why = presets.name_error(new)
    if why or new == p.name:
        raise ActionError(why or "a new name")
    try:
        q = presets.rename(ws, p.template, p.name, new)
    except presets.PresetError as e:
        raise ActionError(str(e)) from None
    return f"Renamed {p.name} to {q.name}."


def preset_delete(ws, body: dict) -> str:
    from .. import presets
    p = _preset(ws, body.get("template"), body.get("name"))
    try:
        presets.remove(ws, p.template, p.name)
    except presets.PresetError as e:
        raise ActionError(str(e)) from None
    return f"Deleted the saved strategy {p.name} (its file moved to presets/{presets.REMOVED}/)."


def preset_export(ws, body: dict) -> str:
    from .. import presets
    p = _preset(ws, body.get("template"), body.get("name"))
    try:
        dest = presets.export(p, presets.exports_dir(ws))
    except OSError as e:
        raise ActionError(str(e)) from None
    return f"Exported to {dest}."


# ── gateways ─────────────────────────────────────────────────────────────────
#: an address field's characters the form shows: the rest are stars (never sent to the page)
MASK_SHOWN = 5


def masked_field(key: str) -> bool:
    """A gateway field shown starred: an address (Hyperliquid's main and sub-account)."""
    return key.endswith("_address")


def mask(value: str) -> str:
    """``0x0d9f…6584E`` as ``*****…6584E``: the last :data:`MASK_SHOWN` characters."""
    v = str(value)
    return "*" * len(v) if len(v) <= MASK_SHOWN else "*" * (len(v) - MASK_SHOWN) + v[-MASK_SHOWN:]


def _unmask(values: dict, current: dict) -> dict:
    """The form's values with a starred address put back as the saved one; a
    value that still holds a star but is not the starred saved one is refused
    (a half-pasted address)."""
    out = dict(values)
    for key, v in values.items():
        if not masked_field(key) or "*" not in str(v):
            continue
        real = str(current.get(key) or "")
        if real and str(v).strip() == mask(real):
            out[key] = real
        else:
            raise ActionError(f"{key}: paste the whole address (it holds a *)")
    return out


def gateway_form(ws, gid: str = "", kind: str = "", exchange: str = "") -> Optional[dict]:
    """A gateway's settings form (:func:`gateway_ctl.current`), or a NEW
    gateway's of *kind* (its suggested port): the fields the form shows,
    each secret only as set / not set."""
    from . import gateway_ctl as ctl
    if gid:
        g = next((g for g in data.gateways(ws) if gateway_id(g) == gid), None)
        if g is None:
            return None
        if g.remote is not None:
            return {"id": gid, "remote": True, "note": (
                f"A remote gateway: set it up on its gateway host's page, "
                f"http://{g.remote.get('host')}:{g.remote.get('status_port')}/ (over Tailscale).")}
        if g.kind not in ctl.KINDS:
            return {"id": gid, "note": f"The panel does not edit {g.kind} gateways: edit its "
                                      f"{ctl.CONFIG} / {ctl.ENV} by hand."}
        kind, values, new = g.kind, ctl.current(g), False
        exchange = str(values.get("exchange") or "")
    else:
        if kind not in ctl.KINDS:
            return None
        values, new = {"listen_port": ctl.suggest_port(ws, kind), "_set": {}}, True
        if kind == "ibkr":
            # on a server with IB Gateway: the IBKR gateway is set up on it (its mode, its port)
            from . import ibgw
            try:
                st = ibgw.status() if ibgw.shown() else {}
            except Exception:                                # noqa: BLE001
                st = {}
            if st.get("installed"):
                values["_new"] = {"network": st["mode"], "host": "127.0.0.1",
                                  "port": ibgw.API_PORTS[st["mode"]]}
        exchange = exchange or str(next((f.default for f in ctl.KINDS[kind].fields
                                         if f.key == "exchange"), "") or "")
    k = ctl.KINDS[kind]
    fields = [{"key": "listen_port", "label": "Port", "kind": "number", "value":
               "" if values.get("listen_port") is None else str(values["listen_port"]),
               "required": False, "hint": "", "fixed": False}]
    for f in k.fields:
        if not ctl.shows(kind, f.key, exchange):
            continue
        row = {"key": f.key, "label": f.label, "kind": f.kind, "hint": f.hint,
               "required": (ctl.required(kind, f, exchange) if hasattr(ctl, "required")
                            else bool(f.required)),   # an install without key pairs
               "fixed": bool(f.create_only and not new)}
        if f.kind == "secret":
            row["set"] = bool((values.get("_set") or {}).get(f.key))
            row["value"] = ""
        else:
            v = values.get(f.key, f.default) if not new else (
                exchange if f.key == "exchange"
                else (values.get("_new") or {}).get(f.key, f.default))
            if isinstance(v, (list, tuple)):
                v = ", ".join(map(str, v))
            row["value"] = "" if v is None else str(v)
            if masked_field(f.key) and row["value"]:
                row["value"], row["masked"] = mask(row["value"]), True
        if f.kind == "select":
            row["options"] = [str(o) for o in ctl.options(f)]
        fields.append(row)
    return {"id": gid, "new": new, "kind": kind, "kind_label": k.label,
            "kinds": [[kk.id, kk.label] for kk in ctl.KINDS.values()] if new else None,
            "exchange": exchange, "fields": fields,
            "running": False if new else bool(g.running)}


def _form_values(body: dict) -> dict:
    vals = body.get("values")
    if not isinstance(vals, dict) or len(vals) > 60:
        raise ActionError("the form's values")
    out = {}
    for k, v in vals.items():
        if not isinstance(v, (str, int, float)) and v is not None:
            raise ActionError(f"{k}: a text")
        out[str(k)] = "" if v is None else str(v)[:4000]
    return out


def gateway_save(ws, body: dict) -> str:
    from . import gateway_ctl as ctl
    g = _gateway(ws, body.get("id"))
    if g.remote is not None:
        raise ActionError("a remote gateway is set up on its gateway host's page")
    try:
        folder, written = ctl.save(ws, g.kind, g.dir.name,
                                   _unmask(_form_values(body), ctl.current(g)), create=False)
    except ctl.SetupError as e:
        raise ActionError(str(e)) from None
    return (f"Saved {folder.name}: " + ", ".join(written)
            + (". It is running: stop and start it to use them." if g.running else "."))


def gateway_create(ws, body: dict) -> str:
    from . import gateway_ctl as ctl
    kind = _text(body, "kind", 40)
    name = _text(body, "name", 80)
    if not name:
        raise ActionError("a name for the gateway")
    try:
        folder, written = ctl.save(ws, kind, name, _form_values(body), create=True)
    except ctl.SetupError as e:
        raise ActionError(str(e)) from None
    return f"Created {folder.name}: " + ", ".join(written) + "."


def gateway_delete(ws, body: dict) -> str:
    from . import gateway_ctl as ctl
    g = _gateway(ws, body.get("id"))
    why = ctl.delete_blockers(ws, g)
    if why:
        raise ActionError("cannot delete: " + "; ".join(why))
    try:
        dest = ctl.delete(ws, g)
    except (ctl.SetupError, OSError) as e:
        raise ActionError(str(e)) from None
    return (f"Removed the remote gateway {g.name} (it runs on, on its host)."
            if g.remote is not None else f"Deleted {g.name}: moved to {dest} (nothing erased).")


def gateway_add_remote(ws, body: dict) -> str:
    from ..gateways import remote
    try:
        r = remote.add(ws, _text(body, "text", 4000))
    except (remote.RemoteError, OSError) as e:
        raise ActionError(str(e)) from None
    return (f"Added the remote gateway {r.name} ({r.kind}, {r.host}:{r.port}); its token is "
            f"in env/.env as {r.token_name}.")


def gateway_keys(ws, body: dict) -> str:
    from . import gateway_ctl as ctl
    g = _gateway(ws, body.get("id"))
    if not hasattr(ctl, "generate_keypair"):
        raise ActionError("this install has no key pairs (gateways/keypair.py)")
    try:
        return ctl.generate_keypair(g)
    except (ctl.SetupError, OSError, ValueError) as e:
        raise ActionError(str(e)) from None


def gateway_risk_reset(ws, body: dict) -> str:
    from . import gateway_ctl as ctl
    g = _gateway(ws, body.get("id"))
    if not hasattr(ctl, "risk_halted"):
        raise ActionError("this install has no gateway risk limits (gateways/risk.py)")
    if not ctl.risk_halted(g):
        raise ActionError(f"{g.name} is not halted")
    try:
        return ctl.reset_risk(g)
    except (ctl.SetupError, OSError) as e:
        raise ActionError(str(e)) from None


#: IB Gateway's buttons, each its own action
IBGW_ACTIONS = ("paper", "live", "install", "start", "stop", "restart")


def ibgw_do(ws, body: dict) -> str:
    """IB Gateway's buttons: paper / live, install, start / stop / restart."""
    from . import ibgw
    act = _text(body, "action", 20)
    try:
        if act in ("paper", "live"):
            return ibgw.set_mode(act)
        if act == "install":
            return ibgw.start_install(_text(body, "mode", 10) or ibgw.mode() or "paper")
        if act in ("start", "stop", "restart"):
            return ibgw.control(act)
    except (RuntimeError, ValueError, OSError) as e:
        raise ActionError(str(e)) from None
    raise ActionError(f"unknown action {act!r}")


# ── the Settings tab ─────────────────────────────────────────────────────────
def set_timezone(ws, body: dict) -> str:
    from .. import clock
    name = _text(body, "name", 80)
    try:
        clock.set_zone(name, ws)
    except (OSError, ValueError) as e:
        raise ActionError(str(e)) from None
    return (f"Timezone {clock.describe(ws)}. A running bot keeps its risk day until it is "
            f"restarted.")


def set_font_size(ws, body: dict) -> str:
    """The Settings tab's font size (the panel's prefs); the page reloads
    at it."""
    from . import prefs
    try:
        size = int(body.get("size"))
        prefs.set_font_size(ws, size)
    except (TypeError, ValueError, OSError) as e:
        raise ActionError(str(e)) from None
    return f"Font size {size} px."


def set_base_currency(ws, body: dict) -> str:
    """The Settings tab's base currency: the accounts' NAV and the totals
    are shown in it."""
    from . import prefs
    try:
        prefs.set_base_currency(ws, str(body.get("ccy") or ""))
    except (ValueError, OSError) as e:
        raise ActionError(str(e)) from None
    return f"Base currency {prefs.base_currency(ws)}: the accounts' NAV is shown in it."


def workspace_switch(ws, body: dict) -> str:
    from . import workspaces
    from .. import workspace as _workspace
    root = Path(_text(body, "root", 1000))
    if root not in workspaces.known():
        raise ActionError("not a workspace this panel knows")
    if not workspaces.is_workspace(root):
        raise ActionError(f"{root} is not a workspace any more")
    try:
        workspaces.remember(ws, make_current=False)
        workspaces.remember(_workspace.from_root(root, source="panel"))
    except OSError as e:
        raise ActionError(f"could not save the choice: {e}") from None
    return f"Now in {root.name}."


def workspace_create(ws, body: dict) -> str:
    from . import workspaces
    try:
        new, created = workspaces.create(_text(body, "name", 200))
        workspaces.remember(ws, make_current=False)
        workspaces.remember(new)
    except (ValueError, OSError) as e:
        raise ActionError(str(e)) from None
    return ("Created the workspace " if created else "Opened the workspace ") + new.root.name + "."


def _notify():
    try:
        from .. import notify
    except ImportError:
        raise ActionError("this atjte has no notifications") from None
    return notify


def notify_set(ws, body: dict) -> str:
    """A channel on / off, or its level."""
    notify = _notify()
    c = _text(body, "channel", 20)
    if c not in notify.CHANNELS:
        raise ActionError("no such channel")
    cfg = notify.load_config(ws)
    if "on" in body:
        cfg["channels"][c]["on"] = bool(body.get("on"))
    if "level" in body:
        lv = _text(body, "level", 20)
        if lv not in notify.LEVELS:
            raise ActionError("no such level")
        cfg["channels"][c]["level"] = lv
    try:
        notify.save_config(ws, cfg)
    except OSError as e:
        raise ActionError(f"not saved: {e}") from None
    ch = cfg["channels"][c]
    return f"{notify.LABELS[c]}: {'on' if ch['on'] else 'off'}, level {ch['level']}."


def notify_secrets(ws, body: dict) -> str:
    """The channels' keys into env/.env (only those typed; never sent back)."""
    from . import gateway_ctl
    notify = _notify()
    names = {n for ns in notify.SECRETS.values() for n in ns}
    vals = body.get("values")
    if not isinstance(vals, dict):
        raise ActionError("the keys typed")
    values = {k: str(v).strip() for k, v in vals.items()
              if k in names and isinstance(v, str) and v.strip()}
    if not values:
        raise ActionError("nothing typed to save: type a key into its field first")
    try:
        gateway_ctl.set_env(ws.env_file, values)
    except OSError as e:
        raise ActionError(f"not saved: {e}") from None
    return (f"Saved to env/.env: {', '.join(sorted(values))}. Bots and gateways read them at "
            f"their next alert.")


def notify_test(ws, body: dict) -> str:
    notify = _notify()
    c = _text(body, "channel", 20)
    if c not in notify.CHANNELS:
        raise ActionError("no such channel")
    out = notify.deliver(ws, "warning", "atjte test alert",
                         f"A test from the Strategy Panel's web page ({notify.LABELS[c]}).",
                         source="atjte panel", only=c)
    r = out.get(c, "not sent")
    if r != "ok":
        raise ActionError(f"{notify.LABELS[c]} test: {r}")
    return f"{notify.LABELS[c]} test sent: check the phone."


# ── the table ────────────────────────────────────────────────────────────────
def _start_stop(what: str, action: str) -> Callable:
    if what == "strategy":
        return lambda ws, b: webapp.strategy_action(ws, _text(b, "id", 300), action,
                                                    _text(b, "mode"))
    return lambda ws, b: webapp.gateway_action(ws, _text(b, "id", 300), action)


#: (what, action) -> fn(ws, body) -> the message shown
ACTIONS: dict[tuple[str, str], Callable[[Any, dict], str]] = {
    ("strategy", "start"): _start_stop("strategy", "start"),
    ("strategy", "stop"): _start_stop("strategy", "stop"),
    ("strategy", "restart"): strategy_restart,
    ("strategy", "save"): strategy_save,
    ("strategy", "rename_folder"): strategy_rename_folder,
    ("strategy", "duplicate"): strategy_duplicate,
    ("strategy", "remove"): strategy_remove,
    ("strategy", "save_preset"): strategy_save_preset,
    ("template", "add"): template_add,
    ("template", "import_package"): package_import,
    ("template", "import"): template_import,
    ("template", "favorite"): template_favorite,
    ("template", "export"): template_export,
    ("preset", "add"): preset_add,
    ("preset", "rename"): preset_rename,
    ("preset", "delete"): preset_delete,
    ("preset", "export"): preset_export,
    ("gateway", "start"): _start_stop("gateway", "start"),
    ("gateway", "stop"): _start_stop("gateway", "stop"),
    ("gateway", "save"): gateway_save,
    ("gateway", "create"): gateway_create,
    ("gateway", "delete"): gateway_delete,
    ("gateway", "add_remote"): gateway_add_remote,
    ("gateway", "keys"): gateway_keys,
    ("gateway", "risk_reset"): gateway_risk_reset,
    **{("ibgw", a): ibgw_do for a in IBGW_ACTIONS},
    ("settings", "timezone"): set_timezone,
    ("settings", "font_size"): set_font_size,
    ("settings", "base_ccy"): set_base_currency,
    ("settings", "workspace"): workspace_switch,
    ("settings", "new_workspace"): workspace_create,
    ("notify", "set"): notify_set,
    ("notify", "secrets"): notify_secrets,
    ("notify", "test"): notify_test,
}


def run(ws, body: dict) -> str:
    fn = ACTIONS.get((str(body.get("what") or ""), str(body.get("action") or "")))
    if fn is None:
        raise ActionError("unknown action")
    return fn(ws, body)


def audit_entry(body: dict) -> dict:
    """What the audit keeps of a request: what, which, the mode, and the
    NAMES of the settings or fields sent — never a value (a gateway's keys
    and a channel's tokens come through here)."""
    out = {k: str(body.get(k))[:300] for k in ("what", "action", "id", "mode", "path",
                                               "template", "name", "new", "kind", "channel",
                                               "level", "root") if body.get(k) not in (None, "")}
    if body.get("what") in ("notify", "gateway") and body.get("action") in ("secrets",
                                                                              "add_remote"):
        out.pop("name", None)
    if isinstance(body.get("changes"), dict):
        out["settings"] = sorted(str(k).split(":", 1)[-1] for k in body["changes"])[:60]
    if isinstance(body.get("values"), dict):
        out["fields"] = sorted(str(k) for k, v in body["values"].items() if v not in ("", None))[:60]
    return out
