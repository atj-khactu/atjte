// The Strategy Panel as a web page (/web, /m): the Textual panel's seven tabs, pane for pane
// (atjte.panel.app), drawn from atjte.panel.webapp's reads (/api/overview every REFRESH_MS
// while the page is in view; the rest when its tab or row is open). Every change goes
// through ONE endpoint, POST /api/action (atjte.panel.webactions), with the page's token;
// one that acts on a bot or a gateway is confirmed in a dialog first.
//   keys: 1-7 the tabs (the Textual panel's numbers) · ↑ ↓ (or k j) a row · Esc closes
// The text is written as the Textual panel writes it (its words, its columns, its colours);
// the forms (a strategy's settings, a gateway's, the Strategies and Settings tabs) are drawn
// into hosts the 5 s refresh never touches, so what is typed stays.
(function () {
  "use strict";
  const REFRESH_MS = 5000;
  const SYSTEM_MS = 2000;
  const LIVE_S = 15;                        // the overview older than this: said in amber
  const CCY_W = 4;                          // TODAY's currency, padded (the Textual CCY_W)
  let doc = null, gotAt = 0, failed = null;
  let detail = null, detailKey = null, detailErr = null;      // the highlighted strategy's
  let acctKey = null, acctDoc = null, acctErr = null;         // the highlighted account's

  // ── numbers, as the panel writes them (atjte.panel.theme) ─────────────────
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const fmt = (v, nd = 2) => v == null ? "—" : Number(v).toLocaleString("en-US",
    { minimumFractionDigits: nd, maximumFractionDigits: nd }).replace("-", "−");
  const signed = (v, nd = 2) => v == null ? '<span class="dim">—</span>'
    : `<span class="${v >= 0 ? "pos" : "neg"}">${v >= 0 ? "+" : ""}${fmt(v, nd)}</span>`;
  const qty = (v) => v == null ? "—" : Number(v).toLocaleString("en-US",
    { maximumFractionDigits: 8 }).replace("-", "−");
  const px = (v) => v == null ? "—" : Math.abs(v) >= 100 ? fmt(v)
    : Number(v).toLocaleString("en-US", { maximumSignificantDigits: 6 }).replace("-", "−");
  const age = (s) => s == null ? "—" : s < 90 ? `${Math.round(s)}s`
    : s < 5400 ? `${Math.round(s / 60)} min` : s < 172800 ? `${(s / 3600).toFixed(1)} h`
    : `${(s / 86400).toFixed(1)} d`;
  // bytes as 812 MB / 3.8 GB (atjte.panel.system.size)
  const size = (n) => {
    if (n == null) return "—";
    for (const [u, k] of [["TB", 2 ** 40], ["GB", 2 ** 30], ["MB", 2 ** 20], ["kB", 2 ** 10]]) {
      if (n >= k) { const v = n / k; return `${fmt(v, v < 100 ? 1 : 0)} ${u}`; }
    }
    return `${fmt(n, 0)} B`;
  };
  const $ = (id) => document.getElementById(id);
  const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
  const D = (s) => `<span class="dim">${s}</span>`;           // s: html
  const pad = (s, n) => String(s).padEnd(n);
  // a Textual Text's "key  value" line: the key dim in 12 cells
  const kvLine = (k, v, cls) => `<span class="dim">${esc(pad(k, 12))}</span><span class="${cls || ""}">${v}</span>\n`;

  // ── where we are: the URL hash: "#main/s:<key>", "#main/a:<key>", "#str/t:<path>",
  //    "#str/p:<template>/<name>", "#gw/<id>", "#gw/new", "#gw/ibgw", "#pnl", "#sys", "#set",
  //    "#about" ──
  const TABS = ["main", "str", "gw", "pnl", "sys", "set", "about"];
  const KEYS = { "1": "main", "2": "str", "3": "gw", "4": "pnl", "5": "sys", "6": "set", "7": "about" };
  const SELECTS = ["main", "str", "gw"];
  function route() {
    const h = decodeURIComponent(location.hash.slice(1));
    const i = h.indexOf("/");
    const want = i < 0 ? h : h.slice(0, i);
    const tab = TABS.includes(want) ? want : "main";
    return { tab, sel: SELECTS.includes(tab) && i >= 0 ? h.slice(i + 1) || null : null };
  }
  function go(tab, sel) {
    const h = "#" + tab + (sel ? "/" + encodeURIComponent(sel) : "");
    if (location.hash !== h) history.replaceState(null, "", h);
    applyRoute();
  }
  let lastTab = null;
  function applyRoute() {
    const r = route();
    document.querySelectorAll("main > [data-tab]").forEach((el) => { el.hidden = el.dataset.tab !== r.tab; });
    document.querySelectorAll("[data-go]").forEach((a) => a.classList.toggle("on", a.dataset.go === r.tab));
    const sel = r.sel || "";
    const sk = r.tab === "main" && sel.startsWith("s:") ? sel.slice(2) : null;
    if (sk !== detailKey) { detailKey = sk; detail = null; detailErr = null; if (sk) loadDetail(); }
    const ak = r.tab === "main" && sel.startsWith("a:") ? sel.slice(2) : null;
    if (ak !== acctKey) { acctKey = ak; acctDoc = null; acctErr = null; if (ak) loadAccount(); }
    if (r.tab === "gw" && (!gwDoc || sel !== gwFor)) { gwFor = sel; loadGateways(); }
    if (r.tab !== lastTab) {
      lastTab = r.tab;
      // the tab's first pane has the focus (its border green), as the Textual table has
      const first = document.querySelector(`main > [data-tab="${r.tab}"] .pane`);
      if (first && !first.contains(document.activeElement)) first.focus({ preventScroll: true });
      if (r.tab === "str") loadStrategies();
      if (r.tab === "sys") loadSystem();
      if (r.tab === "set" || r.tab === "about") loadSettings();
    }
    if (r.tab === "str") loadStrategyDetail();
    closeMenu();
    if (doc) draw();
    syncForms();
  }
  document.querySelectorAll("[data-go]").forEach((a) => a.addEventListener("click", () => go(a.dataset.go)));
  window.addEventListener("hashchange", applyRoute);

  const ROW_LISTS = ["#ov-strat-body", "#ov-acct-body", "#gw-table", "#ns-tree"].map((l) => l + " [data-key]").join(", ");
  // a row clicked: highlighted, its page on the right (Main, Gateways, Strategies); a gateway's
  // header row on Main: its strategies hidden / shown
  document.addEventListener("click", (e) => {
    const grp = e.target.closest("tr.grp[data-grp]");
    if (grp) { toggleGroup(grp.dataset.grp); return; }
    const cat = e.target.closest("[data-cat]");
    if (cat) { toggleCat(cat.dataset.cat); return; }
    // a row of a list only: the chart's box carries a data-key of its own (a drag on it ends in a click)
    const row = e.target.closest(ROW_LISTS);
    if (!row || e.target.closest("button, input, select, textarea, a, .menu")) return;
    const tab = route().tab;
    if (SELECTS.includes(tab)) go(tab, row.dataset.key);
  });

  // the keys
  document.addEventListener("keydown", (e) => {
    if (dlgOn) {
      if (e.key === "Escape") closeDlg();
      else if (e.key === "Enter" && e.target.tagName === "INPUT" && dlgOn.input) {
        e.preventDefault(); $("dlg").querySelector('[data-dlg="yes"]').click();
      }
      return;
    }
    if (e.key === "Escape" && !$("ov-add-menu").hidden) { closeMenu(); return; }
    if (e.ctrlKey || e.metaKey || e.altKey || /INPUT|SELECT|TEXTAREA/.test(e.target.tagName)) return;
    const k = e.key;
    if (KEYS[k]) return go(KEYS[k]);
    const r = route();
    if (!SELECTS.includes(r.tab)) return;
    const list = r.tab === "main" ? ((r.sel || "").startsWith("a:") ? "#ov-acct-body" : "#ov-strat-body")
      : r.tab === "gw" ? "#gw-table" : "#ns-tree";
    // each once: a gateway both feed and execution has a row in each section
    const keys = [...new Set([...document.querySelectorAll(list + " [data-key]")].map((x) => x.dataset.key))];
    if (!keys.length) return;
    let i = keys.indexOf(r.sel);
    if (k === "ArrowDown" || k === "j") i = Math.min(keys.length - 1, i + 1);
    else if (k === "ArrowUp" || k === "k") i = Math.max(0, i < 0 ? 0 : i - 1);
    else return;
    e.preventDefault();
    go(r.tab, keys[i]);
    const el = document.querySelector(`${list} [data-key="${CSS.escape(keys[i])}"]`);
    if (el) el.scrollIntoView({ block: "nearest" });
  });

  // ── the top bar's clock and the strip (render_nav, render_strip) ──────────
  function drawClock() {
    if (!doc) return;
    const t = new Date(Date.now() + (doc.tz_offset_s || 0) * 1000).toISOString().slice(11, 19);
    $("clock").textContent = `${t} ${doc.tz_label || ""}`;
  }
  function drawStrip() {
    const el = $("strip");
    if (!doc) {
      el.innerHTML = failed ? `<span class="err">✕ ${esc(failed)}</span>` : D("reading the workspace…");
      return;
    }
    // the accounts' NAV and uPnL in the base currency (the Settings tab's)
    const base = doc.base || { ccy: "USD", nav: null, upnl: null };
    let h = D("equity ") + `<b>${fmt(base.nav)}</b>${D(" " + esc(base.ccy))}`;
    h += D("   unrealized ") + signed(base.upnl);
    const st = doc.strategies, gws = doc.gateways;
    h += D("   │   bots ") + `${st.filter((s) => s.running).length}/${st.length}`;
    h += D("   gateways ") + `${gws.filter((g) => g.running).length}/${gws.length}`;
    h += D("   │   workspace ") + `<b>${esc(doc.workspace)}</b>`;
    h += D(`   ${(doc.took_s || 0).toFixed(1)}s`);
    const since = (Date.now() - gotAt) / 1000;
    if (failed) h += `   <span class="err">✕ ${esc(failed)} · read ${age(since)} ago</span>`;
    else if (since > LIVE_S) h += `   <span class="warn">read ${age(since)} ago</span>`;
    el.innerHTML = h;
  }

  // ── Main, left: the strategies by gateway (render_overview), then the accounts ──
  const collapsed = new Set(JSON.parse(localStorage.getItem("atjWebCollapsed") || "[]"));
  function toggleGroup(name) {
    collapsed.has(name) ? collapsed.delete(name) : collapsed.add(name);
    localStorage.setItem("atjWebCollapsed", JSON.stringify([...collapsed]));
    if (route().tab === "gw") { if (gwDoc) drawGateways(); } else if (doc) drawStrategyTable();
  }
  // the gateway groups, as the Textual panel orders them: by name, Unassigned last
  function groups() {
    const m = new Map();
    for (const s of doc.strategies) {
      const g = s.assigned ? s.gateway || "" : "";
      if (!m.has(g)) m.set(g, []);
      m.get(g).push(s);
    }
    return [...m.keys()].sort((a, b) => (a === "") - (b === "") || (a.toLowerCase() < b.toLowerCase() ? -1 : a.toLowerCase() > b.toLowerCase() ? 1 : 0))
      .map((n) => [n, m.get(n)]);
  }
  // the state's word in .sw: a very narrow Strategies pane keeps only the dot
  const statusText = (s) => !s.running ? D('○<span class="sw"> STOPPED</span>')
    : s.quoting === false ? '<span class="warn">●<span class="sw"> NOT QUOTING</span></span>' : '<span class="pos">●<span class="sw"> RUNNING</span></span>';

  function drawStrategyTable() {
    const sel = route().sel;
    const gws = new Map(doc.gateways.map((g) => [g.name, g]));
    let h = '<table class="dt fit"><thead><tr><th class="fl">STRATEGY</th><th><span class="sw">STATUS</span></th><th class="o1">MODE</th><th class="r">TODAY</th></tr></thead><tbody>';
    for (const [name, rows] of groups()) {
      const g = gws.get(name), shut = collapsed.has(name);
      const st = g ? (g.running ? '<span class="pos">●<span class="sw"> RUNNING</span></span>' : D('○<span class="sw"> STOPPED</span>')) : "";
      // the gateway's row: its name and its strategies' count (cut first) under STRATEGY,
      // its state under STATUS, in line with its strategies'
      h += `<tr class="grp" data-grp="${esc(name)}"><td class="fl" title="${esc(name || "Unassigned")}"><div class="gl">`
        + `<span class="lb ${name ? "pos" : "warn"}">${shut ? "▸" : "▾"} ${esc(name || "Unassigned")}</span>`
        + `<span class="n">  ${rows.length} strateg${rows.length === 1 ? "y" : "ies"}</span></div></td>`
        + `<td>${st}</td><td class="o1"></td><td></td></tr>`;
      if (shut) continue;
      for (const s of rows) {
        const key = "s:" + s.key;
        const mode = s.live ? '<span class="pos">LIVE</span>' : '<span class="warn">DRY</span>';
        const ccy = pad(s.ccy || "", CCY_W).slice(0, CCY_W);
        h += `<tr class="row${s.running ? "" : " off"}${sel === key ? " cur" : ""}" data-key="${esc(key)}">`
          + `<td class="nm fl" title="${esc(s.label)}">${esc(s.label)}</td><td>${statusText(s)}</td><td class="o1${s.live ? " b" : ""}">${mode}</td>`
          + `<td class="r" title="${s.today_src === "account" ? "the account's NAV change today, net of transfers" : "the bot's own PnL today"} (${esc(s.ccy || "—")})">${signed(s.today)}<span class="ccy"> ${D(esc(ccy))}</span></td></tr>`;
      }
    }
    if (!doc.strategies.length) h += `<tr><td colspan="4">${D("no strategies in this workspace: New Strategy adds one")}</td></tr>`;
    $("ov-strat-body").innerHTML = h + "</tbody></table>";
  }

  // the accounts: one line each, "● name" and its NAV in the base currency (the
  // Settings tab's); a rule; the total. An account's details are its own view (a click).
  function drawAccounts() {
    const sel = route().sel, base = doc.base || { ccy: "USD", nav: null, missing: [], unpriced: [] };
    const nav = (v, approx) => `<span class="eq"><b>${approx ? "≈ " : ""}${fmt(v)}</b> <span class="muted">${esc(base.ccy)}</span></span>`;
    let h = "", any = false;
    for (const a of doc.accounts) {
      if (a.total) continue;
      any = true;
      const key = "a:" + a.key, warn = a.stale || a.errors.length;
      const why = a.errors.length ? `read errors: ${a.errors.join(", ")}` : a.stale ? "stale" : "";
      const tip = a.nav_base == null && a.equity != null ? `no ${a.ccy}→${base.ccy} rate` : why;
      h += `<div class="acct row${sel === key ? " cur" : ""}" data-key="${esc(key)}"${tip ? ` title="${esc(tip)}"` : ""}>`
        + `<div class="l1"><span class="nm"><span class="${warn ? "warn" : "pos"}">●</span> <b>${esc(a.name)}</b></span>`
        + `${nav(a.nav_base, a.unpriced.length)}</div></div>`;
    }
    if (!any) h += `<div class="acct">${D("no running gateway publishes an account")}</div>`;
    else {
      const note = base.missing.length ? ` title="${esc("left out: no rate for " + base.missing.join(", "))}"` : "";
      h += `<hr><div class="acct tot"${note}><div class="l1"><span class="nm">Total${base.missing.length ? D(" (partial)") : ""}</span>`
        + `${nav(base.nav, base.unpriced.length)}</div></div>`;
    }
    $("ov-acct-body").innerHTML = h;
  }

  // ── New Strategy: the templates, a template's saved strategies (fill_add_menu) ──
  let menuLevel = null;
  async function openMenu(level) {
    menuLevel = level;
    $("ov-add-menu").hidden = false;
    $("ov-add").classList.add("on");
    if (!strDoc) { $("ov-add-list").innerHTML = D("reading the templates…"); await loadStrategies(true); }
    drawMenu();
  }
  function closeMenu() {
    $("ov-add-menu").hidden = true;
    $("ov-add").classList.remove("on");
  }
  function drawMenu() {
    if ($("ov-add-menu").hidden) return;
    const list = $("ov-add-list");
    if (!strDoc) { list.innerHTML = `<div class="err">${esc(strErr || "the templates did not read")}</div>`; return; }
    const tpls = strDoc.templates.filter((t) => !t.broken && t.name);
    const presetsOf = (t) => strDoc.presets.filter((p) => p.template === t.name);
    let h = "";
    const entry = menuLevel && tpls.find((t) => t.path === menuLevel);
    if (entry) {
      h += `<div data-pick="back">${D("‹ All templates")}</div><hr><div class="h">${esc(entry.label)}</div>`
        + `<div data-pick="defaults"><b>◆ Defaults</b>${D("   every input at its default")}</div>`
        + presetsOf(entry).map((p) => `<div data-pick="preset" data-name="${esc(p.name)}">↳ ${esc(p.name)}${D("   " + esc(p.market))}</div>`).join("");
    } else {
      menuLevel = null;
      if (tpls.length) {
        h += '<div class="h">TEMPLATES</div>';
        for (const t of tpls) {
          const n = presetsOf(t).length;
          let line = t.fav ? '<span class="warn b">★ </span>' : "◆ ";
          line += esc(t.label);
          if (n) line += `<span class="pos">   ▸ ${n} saved strateg${n > 1 ? "ies" : "y"}</span>`;
          if (t.users) line += D(`   ${t.users} on Main`);
          if (!(t.state || "").startsWith("installed") || (t.state || "").includes("other code")) {
            line += `<span class="warn">   ${t.state === "new" ? "new" : "changed"} code</span>`;
          }
          h += `<div data-pick="${n ? "level" : "tpl"}" data-path="${esc(t.path)}">${line}</div>`;
        }
        h += "<hr>";
      }
      h += '<div data-pick="import"><span class="pos b">+ Import from a folder or .zip…</span></div>';
    }
    list.innerHTML = h;
  }
  $("ov-add-menu").addEventListener("click", (e) => {
    const it = e.target.closest("[data-pick]");
    if (!it) return;
    const pick = it.dataset.pick;
    if (pick === "back") { openMenu(null); return; }
    if (pick === "level") { openMenu(it.dataset.path); return; }
    closeMenu();
    const added = () => { loadStrategies(true); };
    if (pick === "tpl") send({ what: "template", action: "add", path: it.dataset.path }, added);
    else if (pick === "defaults") send({ what: "template", action: "add", path: menuLevel }, added);
    else if (pick === "preset") {
      const t = strDoc.templates.find((x) => x.path === menuLevel);
      if (t) send({ what: "preset", action: "add", template: t.name, name: it.dataset.name }, added);
    } else if (pick === "import") { go("str"); askImport(); }
  });
  document.addEventListener("mousedown", (e) => {
    if (!$("ov-add-menu").hidden && !e.target.closest("#ov-add-menu, #ov-add")) closeMenu();
  });

  // ── Main, right: the highlighted strategy (its tabs, its controls, its view) or account ──
  const RTABS = [["chart", "Overview"], ["pnl", "PnL"], ["settings", "Settings"], ["docs", "Docs"]];
  let rtab = (() => {
    const v = localStorage.getItem("atjWebView");
    return RTABS.some((t) => t[0] === v) ? v : v === "info" ? "settings" : "chart";
  })();
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-rtab]");
    if (!b) return;
    rtab = b.dataset.rtab;
    localStorage.setItem("atjWebView", rtab);
    drawRight();
    syncForms();
  });
  let chartOn = "";                          // what the chart was last told to show
  function chart(key, v) {
    const want = key ? key + "|" + v : "";
    if (want === chartOn || !window.atjChart) return;
    chartOn = want;
    if (key) window.atjChart.show(key, doc.ws_root || "", v);
    else window.atjChart.hide();
  }
  const HOSTS = { chart: "ov-chart-host", pnl: "ov-chart-host", settings: "ov-settings", docs: "ov-docs",
                  account: "ov-account", none: "ov-text" };

  function drawRight() {
    const sel = route().sel || "";
    const acct = sel.startsWith("a:");
    const s = sel.startsWith("s:") ? doc.strategies.find((x) => "s:" + x.key === sel) : null;
    const a = acct ? doc.accounts.find((x) => !x.total && "a:" + x.key === sel) : null;
    $("ov-title").textContent = acct ? (a ? a.name : (acctDoc && acctDoc.name) || "Account") : s ? s.label : "Overview";
    const n = s && forms.has(s.key) ? Object.keys(forms.get(s.key).pending).length : 0;
    $("ov-tabs").innerHTML = acct ? '<span class="on">Account</span>'
      : RTABS.map(([k, l]) => `<span data-rtab="${k}" class="${k === rtab ? "on" : ""}">${l}</span>`).join("")
        + (n ? `<span class="unsaved">${n} unsaved</span>` : "");
    $("bot-ctl").hidden = acct;
    if (!acct) $("bot-ctl").innerHTML = botCtl(s, sel);
    const bar = $("bot-save-ctl");
    bar.hidden = !n;
    if (n) {
      bar.innerHTML = `<span class="state warn b">${plural(n, "unsaved change")}: a start waits for a save or a discard</span>`
        + '<button data-cmd="form-save">Save</button><button data-cmd="form-discard">Discard</button>';
    }
    const view = acct ? "account" : s ? rtab : "none";
    for (const [v, id] of Object.entries(HOSTS)) if (v !== view && HOSTS[view] !== id) $(id).hidden = true;
    $(HOSTS[view]).hidden = false;
    chart(s && (view === "chart" || view === "pnl") ? s.key : null, view);
    if (view === "account") drawAccountView();
    else if (view === "none") $("ov-text").innerHTML = sel ? '<span class="warn">no such strategy in this workspace</span>' : D("Highlight a strategy on the left.");
    else if (view === "settings") { drawChanges(); drawLog(); }
  }

  // the row over every tab (render_controls): its state, then Start / Stop / Restart
  function botCtl(s, sel) {
    if (!s) {
      return `<span class="state">${sel ? '<span class="warn">no such strategy in this workspace</span>' : D("Highlight a strategy on the left.")}</span>`
        + '<button disabled>Start</button><button disabled>Stop</button><button disabled>Restart</button>';
    }
    const d = detail && detail.key === s.key ? detail : null;
    const state = s.state;
    let t = { running: '<span class="pos b">● RUNNING</span>', stopping: '<span class="warn">◐ STOPPING</span>',
      starting: '<span class="warn">◐ STARTING</span>', stopped: D("○ STOPPED") }[state] || D(esc(state));
    t += "  " + (s.live ? '<span class="pos b">LIVE</span>' : '<span class="warn">DRY RUN</span>');
    if (state === "running") {
      if (d && d.pid) t += D(`  pid ${d.pid}`);
      if (s.position != null) t += D(`  pos ${s.position >= 0 ? "+" : ""}${fmt(s.position, 4)}`);
      if (d && d.day_pnl != null) t += D("  day ") + signed(d.day_pnl) + (d.day_ccy ? D(" " + esc(d.day_ccy)) : "");
      if (s.quoting === false) t += `<span class="warn b">   not quoting${s.message ? ": " + esc(s.message) : ""}</span>`;
      else if (s.message) t += `<span class="warn">   ${esc(s.message)}</span>`;
    }
    for (const w of s.warnings) t += `<span class="warn b">   ⚠ ${esc(w)}</span>`;
    if (!s.assigned) t += `<span class="warn b">   UNASSIGNED: pick its ${s.cross ? "QUOTE_GATEWAY, QUOTE_SYMBOL, HEDGE_GATEWAY and HEDGE_SYMBOL" : "GATEWAY and SYMBOL"} on Settings</span>`;
    const pending = forms.has(s.key) ? "unsaved settings: save or discard them first" : "";
    return `<span class="state" title="${esc(s.label)}">${t}</span>`
      + btn("strategy", s.key, "start", "Start", "", state === "stopped" && s.assigned && !pending,
        pending || (!s.assigned ? "no gateway and symbol yet: pick them on Settings" : ""))
      + btn("strategy", s.key, "stop", "Stop", "", state === "running" || state === "starting")
      + btn("strategy", s.key, "restart", "Restart", "", state === "running" && !pending, pending);
  }

  // the Settings tab's row under the form (render_unsaved), and its CONSOLE
  function drawChanges() {
    const key = detailKey, f = key && forms.get(key);
    const n = f ? Object.keys(f.pending).length : 0;
    $("bot-changes").innerHTML = `<span class="state ${n ? "warn b" : "dim"}">${n ? plural(n, "unsaved change") : "no unsaved changes"}</span>`
      + `<button data-cmd="form-save" ${n ? "" : "disabled"}>Save changes</button><button data-cmd="form-discard" ${n ? "" : "disabled"}>Discard</button>`;
  }
  function drawLog() {
    const pre = $("bot-log"), d = detail;
    const text = detailErr ? "✕ " + detailErr : d ? d.log || "" : null;
    const want = (detailKey || "") + "\n" + text;
    if (pre.dataset.shown === want) return;
    const atEnd = pre.dataset.key !== detailKey || pre.scrollTop >= pre.scrollHeight - pre.clientHeight - 4;
    pre.dataset.shown = want;
    pre.dataset.key = detailKey || "";
    pre.innerHTML = text ? esc(text) : D(text === "" ? "no output yet: the bot has not run" : "loading…");
    if (atEnd) pre.scrollTop = pre.scrollHeight;
  }

  // ── an account on the right (account_view): the figures, the positions, the open
  //    orders and the daily NAV the panel recorded ──
  function drawAccountView() {
    const host = $("ov-account"), a = acctDoc;
    if (!a) { host.innerHTML = acctErr ? `<span class="err">${esc(acctErr)}</span>` : D("loading…"); return; }
    if (a.missing) { host.innerHTML = '<span class="warn">no running gateway publishes this account any more</span>'; return; }
    const ccy = esc(a.ccy);
    let h = `<div class="blk"><span class="h">ACCOUNT</span>${D(`  ${esc(a.kind || "")} gateway ${esc(a.gateway)}${a.age_s != null ? ` · updated ${age(a.age_s)} ago` : ""}`)}`;
    const rows = [["NAV (equity)", `<b>${fmt(a.equity)}</b>`, ccy]];
    for (const b of a.balances) {
      rows.push([`balance ${esc(b.ccy)}`, fmt(b.total), ""]);
      if (b.free != null) rows.push(["  free", fmt(b.free), ""]);
    }
    if (a.credit) rows.push(["credit", fmt(a.credit), ccy]);
    rows.push(["unrealized", a.upnl != null ? signed(a.upnl) : "—", ccy]);
    if (a.has_margin) {
      rows.push(["margin used", fmt(a.margin_used), ccy], ["margin free", fmt(a.margin_free), ccy]);
      if (a.level != null) rows.push(["margin level", fmt(a.level, 0), "%"]);
      if (a.leverage) rows.push(["leverage", "1:" + fmt(a.leverage, 0), ""]);
    }
    h += '<div class="kv3">' + rows.map(([k, v, u]) => `<span>${k}</span><span>${v}</span><span>${u}</span>`).join("") + "</div>";
    for (const [w, why] of Object.entries(a.read_errors || {})) h += `<div class="err">✗ ${esc(w)}: ${esc(why)}</div>`;
    h += "</div>";

    h += `<div class="blk"><span class="h">POSITIONS</span>${a.positions_count == null ? "" : D("  " + a.positions_count)}`;
    if (!a.positions_read) h += `<div class="warn">not read${a.read_errors.positions ? ": " + esc(a.read_errors.positions) : ""}</div>`;
    else if (!a.positions.length) h += `<div>${D("flat")}</div>`;
    else {
      const mt5 = a.positions_mt5;
      h += '<table class="dt text"><thead><tr><th>SYMBOL</th><th>SIDE</th><th class="r">SIZE</th><th class="r">ENTRY</th><th class="r">MARK</th><th class="r">UNREAL.</th>'
        + (mt5 ? '<th class="r">SWAP</th><th class="r">MAGIC</th>' : '<th class="r">LIQ.</th>') + "<th>BOT</th></tr></thead><tbody>"
        + a.positions.map((p) => {
          const long = p.side === "long" || p.side === "buy";
          return `<tr><td>${esc(p.symbol)}</td><td class="${long ? "pos" : "neg"}">${esc(p.side.toUpperCase())}</td><td class="r">${qty(p.size)}</td>`
            + `<td class="r">${px(p.entry)}</td><td class="r">${px(p.mark)}</td><td class="r">${signed(p.upnl)}</td>`
            + (mt5 ? `<td class="r">${fmt(p.swap)}</td><td class="r">${esc(p.magic == null ? "—" : p.magic)}</td>` : `<td class="r">${px(p.liq)}</td>`)
            + `<td class="dim">${esc(p.bot || "—")}</td></tr>`;
        }).join("") + "</tbody></table>";
    }
    h += "</div>";

    h += `<div class="blk"><span class="h">OPEN ORDERS</span>${a.orders_count == null ? "" : D("  " + a.orders_count)}`;
    if (!a.orders_read) h += `<div class="warn">not read${a.read_errors.orders ? ": " + esc(a.read_errors.orders) : ""}</div>`;
    else if (!a.orders.length) h += `<div>${D("none")}</div>`;
    else {
      h += '<table class="dt text"><thead><tr><th>SYMBOL</th><th>SIDE</th><th>TYPE</th><th class="r">PRICE</th><th class="r">AMOUNT</th><th class="r">LEFT</th><th>OWNER</th></tr></thead><tbody>'
        + a.orders.map((o) => `<tr><td>${esc(o.symbol)}</td><td class="${o.side === "buy" ? "pos" : "neg"}">${esc(o.side.toUpperCase())}</td><td>${esc(o.type)}</td>`
          + `<td class="r">${px(o.price)}</td><td class="r">${qty(o.amount)}</td><td class="r">${qty(o.remaining)}</td>`
          + `<td class="${o.owner === "foreign" || o.owner === "orphan" ? "warn" : "dim"}">${esc(o.owner + (o.client ? " · " + o.client : ""))}</td></tr>`).join("")
        + "</tbody></table>";
    }
    h += "</div>";

    h += `<div class="blk"><span class="h">DAILY NAV</span>${D(`  ${ccy} · the last value of each day, recorded while the panel runs`)}`;
    if (!a.nav.length) h += `<div>${D("none yet: today's appears within a minute")}</div>`;
    else {
      const rows2 = a.nav;
      const ch = [null].concat(rows2.slice(1).map((b, i) => rows2[i].nav != null && b.nav != null ? b.nav - rows2[i].nav : null));
      const peak = Math.max(0, ...ch.filter((c) => c).map(Math.abs)) || 1;
      h += '<table class="dt text"><thead><tr><th>DATE</th><th class="r">NAV</th><th class="r">CHANGE</th><th class="r">%</th><th></th></tr></thead><tbody>'
        + rows2.map((r, i) => {
          const c = ch[i], prev = c != null && r.nav != null ? r.nav - c : null;
          const pct = c != null && prev ? c / prev * 100 : null;
          const bar = c ? `<span class="${c > 0 ? "pos" : "neg"}">${"█".repeat(Math.max(1, Math.round(Math.abs(c) / peak * 16)))}</span>` : "";
          return `<tr><td class="dim">${esc(r.date)}</td><td class="r">${fmt(r.nav)}</td><td class="r">${c != null ? signed(c) : D("—")}</td>`
            + `<td class="r">${pct != null ? signed(pct) : ""}</td><td>${bar}</td></tr>`;
        }).reverse().join("") + "</tbody></table>";
    }
    host.innerHTML = h + "</div>";
  }

  // ── a strategy's settings (the Settings tab's form, #side-form), kept while edited ──
  // forms: key -> {pending: {rk: {value} | {raw}}}; a strategy with unsaved changes keeps
  // them when another is highlighted, and cannot be started until they are saved or
  // discarded (the Textual panel's rule).
  const forms = new Map();
  const formData = new Map();                // key -> /api/form (or {error})
  let formShown = "", formVersion = 0, docsShown = "";

  function syncForms() {
    syncStrategyForm();
    syncDocs();
    syncGatewayForm();
  }

  function syncDocs() {
    const host = $("ov-docs");
    const key = route().tab === "main" && rtab === "docs" ? detailKey : null;
    if (!key) return;
    const want = "docs:" + key;
    if (docsShown === want) return;
    docsShown = want;
    host.innerHTML = D("loading…");
    getJSON("/api/docs?key=" + encodeURIComponent(key)).then((d) => {
      if (docsShown === want) { host.innerHTML = markdown(d.markdown); host.scrollTop = 0; }
    }).catch((e) => {
      if (docsShown === want) host.innerHTML = `<span class="err">${esc(e.message)}</span>`;
    });
  }

  function syncStrategyForm() {
    const host = $("side-form");
    const key = route().tab === "main" && rtab === "settings" ? detailKey : null;
    if (!key) return;
    const d = formData.get(key);
    if (!d) {
      if (formShown !== "loading:" + key) {
        formShown = "loading:" + key;
        host.innerHTML = D("loading…");
        loadForm(key);
      }
      return;
    }
    const want = `settings:${key}:${formVersion}`;
    if (formShown === want) return;
    formShown = want;
    drawStrategyForm(key);
  }

  async function loadForm(key) {
    try {
      formData.set(key, await getJSON("/api/form?key=" + encodeURIComponent(key)));
    } catch (e) {
      formData.set(key, { error: e.message });
    }
    formVersion++;
    syncStrategyForm();
  }

  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  function settingOf(d, rk) {
    for (const sec of d.sections) for (const x of sec.settings) if (x.rk === rk) return x;
    return null;
  }
  // what the form shows for a setting: the unsaved value, else the saved one
  function shownValue(f, x) {
    const p = f && f.pending[x.rk];
    if (p) return "value" in p ? p.value : p.raw;
    return x.choices ? x.value : x.text;
  }
  function gatewayShown(f, d, kind = "gateway") {
    for (const sec of d.sections) for (const x of sec.settings) if (x.kind === kind) {
      const p = f && f.pending[x.rk];
      return p ? p.value : x.value;
    }
    return null;
  }
  // every box of the form one width: what its widest value needs (field_width)
  function fieldWidth(f, d) {
    let w = 12;
    for (const sec of d.sections) for (const x of sec.settings) {
      if (!x.editable) continue;
      let v = shownValue(f, x);
      if (x.choices) {
        const c = x.choices.find(([, val]) => same(val, v));
        v = c ? c[0] : v;
        for (const [label] of x.choices) w = Math.max(w, String(label).length + 4);
      }
      w = Math.max(w, String(v == null ? "" : v).length + 3);
    }
    return Math.min(44, w);
  }

  function editor(f, d, x) {
    const v = shownValue(f, x);
    const pend = f && f.pending[x.rk];
    const cls = pend ? "pending" : x.source !== "file" ? "dflt" : "";
    if (!x.editable) return `<span class="fixed" title="${esc(x.why || "")}">${esc(x.shown)}</span>`;
    if (x.kind === "symbol" || x.kind === "hedge_symbol") {
      // the symbol follows its gateway: the venue's markets, or the hedge
      // gateway's hedge symbols (a Cross-Exchange strategy)
      const hedge = x.kind === "hedge_symbol";
      const gw = gatewayShown(f, d, hedge ? "hedge_gateway" : "gateway");
      if (!gw) return null;
      const m = (hedge ? d.hedge_symbols : d.symbols)[gw];
      const list = m && m.symbols;
      const dl = hedge ? "dl-hsym" : "dl-sym";
      return `<input class="${cls}" data-rk="${esc(x.rk)}" value="${esc(v == null ? "" : v)}" autocomplete="off" spellcheck="false"`
        + (list ? ` list="${dl}" placeholder="type to filter ${list.length} ${hedge ? "hedge symbols" : "markets"}"`
          : ` placeholder="${hedge ? "the hedge symbol" : "the venue\'s symbol"}"`) + ">"
        + (list ? `<datalist id="${dl}">${list.slice(0, 5000).map((s) => `<option value="${esc(s)}">`).join("")}</datalist>` : "");
    }
    if (x.markets) {
      const dl = "dl-" + x.rk.replace(/[^\w-]/g, "_");
      return `<input class="${cls}" data-rk="${esc(x.rk)}" value="${esc(v == null ? "" : v)}" list="${dl}" autocomplete="off" spellcheck="false">`
        + `<datalist id="${dl}">${x.markets.slice(0, 5000).map((s) => `<option value="${esc(s)}">`).join("")}</datalist>`;
    }
    if (x.choices) {
      const cur = JSON.stringify(v);
      const opts = x.choices.map(([label, val]) => `<option value="${esc(JSON.stringify(val))}"${JSON.stringify(val) === cur ? " selected" : ""}>${esc(label)}</option>`);
      if (!x.choices.some(([, val]) => JSON.stringify(val) === cur)) opts.unshift(`<option value="${esc(cur)}" selected>${esc(v == null ? "— none —" : String(v))}</option>`);
      return `<select class="${cls}" data-rk="${esc(x.rk)}">${opts.join("")}</select>`;
    }
    return `<input class="${cls}" data-rk="${esc(x.rk)}" value="${esc(v == null ? "" : v)}" autocomplete="off" spellcheck="false"${x.required ? ' placeholder="required"' : ""}>`;
  }

  function drawStrategyForm(key) {
    const host = $("side-form");
    const d = formData.get(key);
    if (d.error) { host.innerHTML = `<span class="err">${esc(d.error)}</span>`; return; }
    const f = forms.get(key);
    const s = doc && doc.strategies.find((x) => x.key === key);
    const w = fieldWidth(f, d);
    let h = d.running ? '<div class="warn">The bot runs on the settings it started with: a save takes effect at its next start (Restart).</div>' : "";
    h += `<table class="sf" style="--fw:${w}ch">`;
    for (const sec of d.sections) {
      if (!sec.settings.length) continue;
      h += `<tr class="head"><td colspan="3">${esc(String(sec.title).toUpperCase())}</td></tr>`;
      for (const x of sec.settings) {
        const pend = f && f.pending[x.rk];
        const help = (x.label && x.label !== x.name ? x.label + "\n" : "") + (x.help || "") + (x.why ? "\n" + x.why : "")
          + (x.source !== "file" ? `\n(${x.source})` : "");
        const ed = editor(f, d, x);
        h += `<tr><td class="nm${pend ? " pending" : ""}${x.missing ? " missing" : ""}" title="${esc(help.trim())}">${esc(x.name)}</td>`
          + (ed == null ? `<td class="ed"></td><td class="hint warn">pick a ${x.kind === "hedge_symbol" ? "HEDGE_GATEWAY" : d.cross ? "QUOTE_GATEWAY" : "GATEWAY"} first</td>` : `<td class="ed">${ed}</td><td class="hint"></td>`) + "</tr>";
      }
    }
    h += "</table>";
    // last, at the bottom of the page: the strategy's own commands, then Delete (to archive/)
    const stopped = !s || s.state === "stopped";
    h += '<div class="ctl sf-more"><span class="state dim">this strategy</span>'
      + '<button class="plain" data-cmd="duplicate">Duplicate</button>'
      + '<button class="plain" data-cmd="save-preset">Save strategy…</button>'
      + `<button class="plain" data-cmd="rename-folder" ${stopped ? "" : 'disabled title="stop its bot first"'}>Rename project…</button></div>`
      + '<div class="ctl sf-del"><span class="state faint">moved to archive/, nothing erased; its bot must be stopped</span>'
      + `<button class="-danger" data-cmd="remove" ${stopped ? "" : "disabled"}>Delete strategy</button></div>`;
    const keep = document.activeElement && document.activeElement.dataset && document.activeElement.dataset.rk;
    const top = host.scrollTop;
    host.innerHTML = h;
    host.scrollTop = top;
    if (keep) {
      const el = host.querySelector(`[data-rk="${CSS.escape(keep)}"]`);
      if (el) el.focus();
    }
  }

  function formChanged(el) {
    const key = detailKey;
    const d = formData.get(key);
    if (!key || !d || d.error) return;
    const x = settingOf(d, el.dataset.rk);
    if (!x) return;
    if (!forms.has(key)) forms.set(key, { pending: {} });
    const f = forms.get(key);
    let entry, isSame;
    if (el.tagName === "SELECT") {
      const v = JSON.parse(el.value);
      entry = { value: v }; isSame = same(v, x.value);
    } else {
      entry = { raw: el.value }; isSame = el.value === (x.text == null ? "" : x.text);
    }
    if (isSame) delete f.pending[x.rk]; else f.pending[x.rk] = entry;
    if (!Object.keys(f.pending).length) forms.delete(key);
    // GATEWAY moved: SYMBOL's list follows (the form redrawn); else only the marks
    if (x.kind === "gateway" || x.kind === "hedge_gateway") { formVersion++; syncStrategyForm(); }
    else {
      const on = !!(forms.get(key) && forms.get(key).pending[x.rk]);
      el.classList.toggle("pending", on);
      el.classList.toggle("dflt", !on && x.source !== "file");
      const nm = el.closest("tr").querySelector("td.nm");
      if (nm) nm.classList.toggle("pending", on);
    }
    if (doc) drawRight();
  }
  $("side-form").addEventListener("change", (e) => { if (e.target.dataset.rk) formChanged(e.target); });
  $("side-form").addEventListener("input", (e) => { if (e.target.dataset.rk && e.target.tagName === "INPUT") formChanged(e.target); });

  function saveForm(key, liveConfirmed) {
    const f = forms.get(key), d = formData.get(key);
    if (!f || !d) return;
    const goingLive = Object.entries(f.pending).some(([rk, p]) => {
      const x = settingOf(d, rk);
      return x && x.kind === "live" && p.value === true;
    });
    if (goingLive && !liveConfirmed) {
      const s = doc.strategies.find((x) => x.key === key);
      openDlg({
        title: `Set ${esc(s ? s.label : key)} to LIVE?`,
        html: '<p><span class="live">LIVE</span>: its next start places real orders. It does not start it.</p>',
        go: "Yes, go LIVE", danger: true, run: () => saveForm(key, true),
      });
      return;
    }
    send({ what: "strategy", action: "save", id: key, digest: d.digest, changes: f.pending, live_confirmed: !!liveConfirmed },
      () => { forms.delete(key); formData.delete(key); formShown = ""; syncStrategyForm(); },
      () => { formData.delete(key); formShown = ""; syncStrategyForm(); });
  }

  // ── Gateways: the list (render_gateways) and the highlighted one's detail ──
  let gwDoc = null, gwErr = null, gwFor = "";
  const gwStatus = (g) => g.error ? `<span class="err">✕ ${esc(g.error)}</span>`
    : g.state === "unreachable" ? '<span class="warn">○ UNREACHABLE</span>'
    : g.running && g.halted && g.halted.length ? '<span class="err b">● RISK HALT</span>'
    : g.running ? '<span class="pos">● RUNNING</span>' : D("○ STOPPED");
  // an IBKR gateway on this server's IB Gateway (g.ib): the two as ONE gateway. RUNNING
  // only when it runs AND IB Gateway is logged in to its mode; a Start that waits for the
  // login, or a gateway that lost it (IBKR's weekly login), WAITING FOR LOGIN
  function ibkrStatus(g) {
    const ib = (gwDoc && gwDoc.ibgw) || {}, x = g.ib;
    if (g.error) return gwStatus(g);
    const inMode = ib.api_mode === x.mode;
    if (g.running) return inMode ? gwStatus(g) : '<span class="warn">● WAITING FOR LOGIN</span>';
    if (x.pending) return '<span class="warn">○ WAITING FOR LOGIN</span>';
    return gwStatus(g);
  }
  // IB Gateway's state in a word or two (ibgw_word)
  function ibWord(ib) {
    if (!ib) return D("—");
    if (!ib.supported && !ib.installed) return D("not available here");
    if (ib.installing) return '<span class="warn">installing…</span>';
    if (!ib.installed) return ib.error ? '<span class="err">install failed</span>' : D("not installed");
    if (ib.service === "active" || ib.service === "activating") {
      // logged in: its API is up, as RUNNING as the other gateways
      if (ib.api_up) return '<span class="pos">● RUNNING</span>';
      if (ib.api_mode) return `<span class="warn" title="logged in to ${esc(ib.api_mode)} (API port ${ib.api_mode === "live" ? 4001 : 4002}) while the panel is set to ${esc(ib.mode)}: switch it here">● RUNNING ${esc(ib.api_mode)}, set to ${esc(ib.mode)}</span>`;
      return ib.screen_up ? '<span class="warn">○ WAITING FOR LOGIN</span>' : '<span class="warn">○ STARTING</span>';
    }
    if (ib.service === "failed") return '<span class="err">✕ FAILED</span>';
    return D("○ STOPPED");
  }

  function drawGateways() {
    const sel = route().sel || "";
    if (!gwDoc) {
      $("gw-table").innerHTML = gwErr ? `<span class="err">${esc(gwErr)}</span>` : D("loading…");
      return;
    }
    if (!sel && gwDoc.gateways.length) { go("gw", gwDoc.gateways[0].id); return; }
    // fits its pane: GATEWAY and VENUE cut with …; narrow, CONNECTOR (o2) then NETWORK (o1)
    // are left out. The pid, clients and heartbeat are in the Detail pane.
    let h = '<table class="dt fit"><thead><tr><th class="fl half">GATEWAY</th><th class="o2">CONNECTOR</th><th class="fl half">VENUE</th><th class="r">PORT</th><th class="o1">NETWORK</th>'
      + '<th>STATUS</th></tr></thead><tbody>';
    const cells = (name, conn, venue, port, net, status, cls = "") =>
      `<td class="fl half${cls}" title="${esc(name)}">${esc(name)}</td><td class="o2">${esc(conn)}</td><td class="fl half" title="${esc(venue)}">${esc(venue)}</td>`
      + `<td class="r">${esc(port)}</td><td class="o1">${esc(net)}</td><td>${status}</td>`;
    // two sections, Execution then Feed: a gateway that is both is in each (one highlight)
    const ib = gwDoc.ibgw;
    // IB Gateway's own row: only while no IBKR gateway is set up on it (then that one is it)
    const ibAlone = ib && !gwDoc.gateways.some((g) => g.ib);
    for (const [role, label] of [["execution", "Execution"], ["feed", "Feed"]]) {
      const gs = gwDoc.gateways.filter((g) => (g.roles || ["execution", "feed"]).includes(role));
      const withIb = ibAlone;
      const n = gs.length + (withIb ? 1 : 0), shut = collapsed.has("gw:" + role);
      h += `<tr class="grp" data-grp="gw:${role}"><td colspan="6"><span class="pos">${shut ? "▸" : "▾"} ${label}</span>`
        + `<span class="n">  ${n} gateway${n === 1 ? "" : "s"}</span></td></tr>`;
      if (shut) continue;
      for (const g of gs) {
        h += `<tr class="row${sel === g.id ? " cur" : ""}" data-key="${esc(g.id)}">`
          + cells(g.name, g.remote_host ? `${g.kind} ↗ ${g.remote_host}` : g.kind, g.venue || "—", g.port || "—",
                  g.network || "—", g.ib ? ibkrStatus(g) : gwStatus(g)) + "</tr>";
      }
      if (withIb) {
        h += `<tr class="row${sel === "ibgw" ? " cur" : ""}" data-key="ibgw">`
          + cells("IB Gateway", "ibkr app", "Interactive Brokers", ib.installed && ib.api_port ? ib.api_port : "—",
                  ib.mode || "—", ibWord(ib)) + "</tr>";
      }
    }
    if (sel === "new") {
      h += '<tr class="row cur" data-key="new">'
        + cells("＋ " + (draft.name.trim() || "new gateway"), draft.kind, "—", "—", "—",
                '<span class="warn">not created</span>', " warn b") + "</tr>";
    }
    if (!gwDoc.gateways.length && !ib && sel !== "new") h += `<tr><td colspan="6">${D("no gateway in this workspace yet: New gateway sets one up")}</td></tr>`;
    $("gw-table").innerHTML = h + "</tbody></table>";
    drawGatewaySide();
  }

  function drawGatewaySide() {
    const sel = route().sel || "";
    const info = $("gw-info");
    const selRow = gwDoc.gateways.find((g) => g.id === sel);
    if (sel !== "ibgw" && !(selRow && selRow.ib)) ibScreen(false);
    if (sel === "ibgw") {
      const ib = gwDoc.ibgw || {};
      $("gw-ctl").innerHTML = ibCtl(ib);
      info.innerHTML = `<div class="t">${ibInfo(ib)}</div>`;
      gwLog("ibgw", ib.log || "", "no output yet");
      ibScreen(!!ib.installed, ib);
      return;
    }
    if (sel === "new") {
      $("gw-ctl").innerHTML = '<span class="state"></span><button disabled>Start</button><button disabled>Stop</button><button disabled>Delete</button>';
      info.innerHTML = '<span class="warn b">New gateway</span>';
      gwLog("new", "", "");
      return;
    }
    const row = gwDoc.gateways.find((g) => g.id === sel);
    const d = gwDoc.detail && gwDoc.detail.id === sel ? gwDoc.detail : null;
    const g = d || row;
    if (!g) {
      $("gw-ctl").innerHTML = '<span class="state"></span><button disabled>Start</button><button disabled>Stop</button><button disabled>Delete</button>';
      info.innerHTML = D(gwDoc.gateways.length ? "no such gateway in this workspace" : "No gateway in this workspace yet: New gateway sets one up.");
      gwLog("", "", "");
      return;
    }
    $("gw-ctl").innerHTML = gwCtl(g, d);
    info.innerHTML = `<div class="t">${gwInfo(g, d)}</div>`;
    if (row && row.ib) {
      // the same gateway's other half: IB Gateway, where IBKR's login lives
      const ib = gwDoc.ibgw || {};
      info.innerHTML += `<div class="ctl ibctl">${ibCtl(ib)}</div><div class="t">${ibInfo(ib, row)}</div>`;
      ibScreen(!!ib.installed, ib);
    }
    gwLog(g.id, d ? d.log || "" : null, "no output yet: the gateway has not run");
  }

  // the Detail pane's console: redrawn when it changed, kept at its end when it was there
  function gwLog(id, text, none) {
    const pre = $("gw-log");
    const want = id + "\n" + text;
    if (pre.dataset.shown === want) return;
    const atEnd = pre.dataset.key !== id || pre.scrollTop >= pre.scrollHeight - pre.clientHeight - 4;
    pre.dataset.shown = want;
    pre.dataset.key = id;
    pre.innerHTML = text ? esc(text) : text === null ? D("loading…") : none ? D(none) : "";
    if (atEnd) pre.scrollTop = pre.scrollHeight;
  }

  // the ctl row (gateway_buttons): its name and state; Start, Stop, the key pair's, the
  // risk halt's, Delete
  function gwCtl(g, d) {
    const far = !!g.remote_host, st = g.state;
    const kp = d && d.keypair;
    const waits = !!(g.ib && g.ib.pending);
    const word = g.ib ? ibkrStatus(g) : `<span class="${st === "running" ? "pos" : st === "starting" || st === "stopping" ? "warn" : "dim"}">${esc(st)}</span>`;
    let h = `<span class="state"><span class="pos b">${esc(g.name)}</span>  ${word}</span>`;
    h += btn("gateway", g.id, "start", "Start", "", !far && st === "stopped" && !waits, far ? "start it on its host's page" : "");
    h += btn("gateway", g.id, "stop", "Stop", "", !far && (st === "running" || st === "starting" || waits),
      far ? "stop it on its host's page" : g.ib ? "this gateway only: IB Gateway stays logged in" : "");
    if (kp) h += '<button data-cmd="gw-keys">Generate keys</button>' + `<button data-cmd="gw-copy" ${kp.public ? "" : "disabled"}>Copy public key</button>`;
    if (g.running && g.halted && g.halted.length) h += '<button class="-danger" data-cmd="gw-risk-reset">Reset risk halt</button>';
    h += `<button data-cmd="gw-delete" ${far || st === "stopped" ? "" : 'disabled title="stop it first"'}>Delete</button>`;
    return h;
  }

  // the Detail pane's text (render_gateway_detail): the gateway, its key pair, its risk
  // limits, its accounts
  function gwInfo(g, d) {
    let t = `<span class="h">${esc(g.name)}</span>\n` + D(`${esc(g.kind)}  ·  ${esc(d ? d.dir : "")}`) + "\n\n";
    const st = g.state;
    t += kvLine("status", esc(st), st === "running" ? "pos" : st === "starting" || st === "stopping" ? "warn" : "dim");
    t += kvLine("type", (g.roles || ["execution", "feed"]).map((r) => r === "feed" ? "feed" : "execution").join(" + "));
    if (g.running) {
      // the process, its bots and its heartbeat (amber when late)
      if (g.pid != null) t += kvLine("pid", esc(g.pid));
      if (g.clients != null) t += kvLine("clients", `${esc(g.clients)} connected`);
      if (g.age_s != null) t += kvLine("heartbeat", `${esc(age(g.age_s))} ago`, g.age_s > 30 ? "warn" : "");
    }
    if (d && d.remote) {
      t += kvLine("host", `${esc(d.remote.host)}:${esc(g.port)}  (remote, over Tailscale)`);
      t += kvLine("its page", `http://${esc(d.remote.host)}:${esc(d.remote.status_port)}/`);
      if (d.remote.source && d.remote.source !== g.name) t += kvLine("there", esc(d.remote.source));
      if (d.remote.error && !g.running) t += kvLine("unreachable", esc(d.remote.error), "warn");
    } else {
      t += kvLine("port", esc(g.port || "—"));
      if (d && d.host && d.host !== "127.0.0.1") t += kvLine("listens on", `${esc(d.host)} (the tailnet)`);
    }
    t += kvLine("network", esc(g.network || "—"));
    if (d && d.accounts_cfg && d.accounts_cfg.length) t += kvLine("accounts", esc(d.accounts_cfg.join(", ")));
    if (g.error) t += kvLine("error", esc(g.error), "err");
    if (!d) return t + "\n" + D("loading…");
    const kp = d.keypair;
    if (kp) {
      t += `\n<span class="hd">KEY PAIR  ${esc(kp.algorithm)}</span>\n`;
      if (kp.error) t += `<span class="err">${esc(kp.error)}. Generate keys makes a new one.</span>\n`;
      else if (kp.public) {
        t += D("The public key: copy it to the venue where its API key is made, then save that API key below. The private key stays in this gateway's gateway.env.") + "\n"
          + `<span class="pub">${esc(kp.public)}</span>\n`;
      } else t += '<span class="warn">None yet: Generate keys makes one. The venue\'s API key is made from its public key, shown here; the private key stays in this gateway\'s gateway.env.</span>\n';
    }
    t += riskText(d.risk, g.running);
    for (const a of d.accounts || []) {
      t += `\n<span class="hd">ACCOUNT ${esc(a.account)}</span>\n`;
      t += kvLine("equity", fmt(a.equity));
      for (const b of a.balances.slice(0, 4)) t += kvLine(b.ccy, fmt(b.total));
      for (const p of a.positions.slice(0, 8)) t += kvLine(p.symbol, `${esc(p.side)} ${qty(p.size)} @ ${px(p.entry)}  upnl ${fmt(p.upnl)}`);
      if (a.errors.length) t += kvLine("errors", esc(a.errors.join(", ")), "warn");
    }
    return t;
  }

  // RISK LIMITS (risk_text): each limit's figure, its limit and the share used
  function riskLine(label, v, lim) {
    let t = D(esc(pad(label, 16)));
    if (lim == null) return t + D("off") + "\n";
    const x = Number(v || 0), sh = lim ? x / lim : 0;
    const cls = sh >= 1 ? "neg" : sh >= 0.8 ? "warn" : "pos";
    return t + `<span class="${cls}">${fmt(x, 0)}</span><span class="t2"> of ${fmt(lim, 0)} USD  </span><span class="${cls}">${Math.round(sh * 100)}%</span>\n`;
  }
  function riskText(risk, running) {
    if (!risk) return "";
    let t = '\n<span class="hd">RISK LIMITS</span>\n';
    const accts = Object.entries(risk.accounts || {});
    if (!running || !accts.length) {
      return t + D("Configured: ") + `<span class="t2">${esc(Object.entries(risk.limits || {}).filter(([, v]) => v != null)
        .map(([k, v]) => `${k.replace(/_/g, " ")} ${v}`).join(", "))}</span>\n` + D("Checked while the gateway runs.") + "\n";
    }
    for (const [name, st] of accts) {
      t += `<b>${esc(name)}</b>\n`;
      if (st.halted) t += `<span class="err b">HALTED  </span><span class="err">${esc(st.halted)}</span>\n` + D("New orders refused until the next day or Reset risk halt.") + "\n";
      if (st.max_daily_drawdown != null) {
        if (st.drawdown_limit_usd == null) t += D(pad("drawdown", 16)) + '<span class="warn">not checked yet (no day NAV)</span>\n';
        else {
          t += riskLine("drawdown", Math.max(0, st.drawdown || 0), st.drawdown_limit_usd);
          t += D(pad("", 16) + "day PnL ") + signed(st.pnl) + D("  ·  high ") + signed(st.peak);
          if (st.nav_age_s) t += `<span class="${st.nav_age_s > 120 ? "warn" : "dim"}">  ·  NAV ${age(st.nav_age_s)} old</span>`;
          t += "\n";
        }
      }
      t += riskLine("daily volume", st.volume_usd, st.max_daily_volume_usd);
      t += riskLine("hourly volume", st.hour_volume_usd, st.max_hourly_volume_usd);
      if (st.unpriced && st.unpriced.length) t += `<span class="warn">No USD rate for ${esc(st.unpriced.join(", "))}: counted at par.</span>\n`;
    }
    return t;
  }

  // IB Gateway on this server: its ctl row and its lines (render_ibgw_detail, ibgw_info)
  function ibCtl(ib) {
    const ok = !!ib.supported, inst = !!ib.installed, busy = !!ib.installing;
    const running = ib.service === "active" || ib.service === "activating";
    const dis = (off) => off ? " disabled" : "";
    return `<span class="state"><span class="pos b">IB Gateway</span>  ${ibWord(ib)}</span>`
      + `<span class="seg2">${["paper", "live"].map((m) => `<button class="${ib.mode === m ? "on" : "off"}" data-cmd="ib-mode" data-mode="${m}"${dis(!ok || busy)}>${m[0].toUpperCase() + m.slice(1)}</button>`).join("")}</span>`
      + `<button data-cmd="ib" data-ib="install"${dis(!ok || busy || inst)}>Install</button>`
      + `<button data-cmd="ib" data-ib="start"${dis(!inst || busy || running)}>Start</button>`
      + `<button data-cmd="ib" data-ib="stop"${dis(!inst || !running)}>Stop</button>`
      + `<button data-cmd="ib" data-ib="restart"${dis(!inst || !running)}>Restart</button>`;
  }
  function ibInfo(ib, g) {
    let t = '<span class="h">IB Gateway on this server</span>\n'
      + D(g ? `Interactive Brokers' own app, where the login lives: ${esc(g.name)} trades and reads prices through it. Its Stop above stops ${esc(g.name)} only; Stop or Restart here logs you out of IBKR.`
        : "Interactive Brokers' own app, for the atjte IBKR gateway: run here, logged in on its screen below") + "\n\n";
    if (!ib.supported && !ib.installed) return t + kvLine("not here", esc(ib.why || "—"), "warn");
    t += kvLine("status", ibWord(ib));
    const m = ib.mode || "paper";
    t += kvLine("mode", `${esc(m)}  (API on 127.0.0.1:${esc(ib.api_port)}, this machine only)`, m === "live" ? "err" : "");
    if (ib.installed) {
      t += kvLine("version", `IB Gateway ${esc(ib.version || "—")}  ·  IBC ${esc(ib.ibc || "—")}`);
      t += kvLine("service", `atjte-ibgw: ${esc(ib.service)}`);
    }
    if (ib.mem_mb != null) t += kvLine("memory", `${ib.mem_mb} MB available`, ib.mem_mb < 1000 ? "warn" : "");
    if (ib.error) t += kvLine("error", esc(ib.error), "err");
    if (!ib.installed && !ib.installing) {
      t += "\n" + D("Install sets up IB Gateway with a virtual screen, shown here in the browser. You log in on that screen; no password is stored on the server. IBKR's two-factor approval comes to your phone.") + "\n";
    } else if (ib.installed) {
      t += "\n" + D(g ? `IB Gateway restarts daily and stays logged in; IBKR asks for a full login about once a week (${esc(g.name)} reconnects by itself after it).`
        : `Next: New gateway → venue ibkr, set up on this IB Gateway (its mode, port ${esc(ib.api_port)}): it and IB Gateway are then one gateway here. IB Gateway restarts daily and stays logged in; IBKR asks for a full login about once a week.`) + "\n";
      if (g && g.ib && g.ib.mode !== ib.mode) t += kvLine("mismatch", `${esc(g.name)} uses the ${esc(g.ib.mode)} port, IB Gateway is set to ${esc(ib.mode)}`, "warn");
    }
    return t;
  }

  // ── a gateway's settings form (#gw-form), or a new gateway's ───────────────
  // gwForms: id ("new" for the draft) -> {d: /api/gwform, base: {key: text}, vals: {key: text}}
  const gwForms = new Map();
  let gwFormShown = "";
  let draft = { kind: "ccxt", name: "", exchange: "" };

  function syncGatewayForm() {
    const host = $("gw-form");
    const r = route();
    const sel = r.tab === "gw" ? r.sel : null;
    const row = sel && gwDoc && gwDoc.gateways.find((g) => g.id === sel);
    if (!sel || sel === "ibgw" || (sel !== "new" && !row)) {
      if (gwFormShown) { host.innerHTML = ""; gwFormShown = ""; }
      return;
    }
    const f = gwForms.get(sel);
    if (!f || !f.d) {
      if (gwFormShown !== "loading:" + sel) {
        gwFormShown = "loading:" + sel;
        host.innerHTML = `<div class="sfh">${sel === "new" ? "NEW GATEWAY" : "SETTINGS"}</div>` + D("loading…");
        loadGwForm(sel);
      }
      return;
    }
    const want = `${sel}:${f.v}`;
    if (gwFormShown === want) return;
    gwFormShown = want;
    drawGwForm(sel);
  }

  async function loadGwForm(id, keep) {
    const url = id === "new" ? `/api/gwform?kind=${encodeURIComponent(draft.kind)}&exchange=${encodeURIComponent(draft.exchange || "")}`
      : `/api/gwform?id=${encodeURIComponent(id)}`;
    let d;
    try { d = await getJSON(url); } catch (e) { d = { error: e.message }; }
    const base = {};
    for (const x of d.fields || []) base[x.key] = x.value;
    const vals = Object.assign({}, base);
    if (keep) for (const [k, v] of Object.entries(keep)) if (k in vals) vals[k] = v;
    const old = gwForms.get(id);
    gwForms.set(id, { d, base, vals, v: (old ? old.v : 0) + 1 });
    syncGatewayForm();
  }

  const gwPending = (f) => Object.keys(f.vals).filter((k) => f.vals[k] !== f.base[k]);

  function drawGwForm(id) {
    const host = $("gw-form"), f = gwForms.get(id), d = f.d;
    const head = `<div class="sfh">${d.new ? "NEW GATEWAY" : "SETTINGS"}</div>`;
    if (d.error) { host.innerHTML = head + `<span class="err">${esc(d.error)}</span>`; return; }
    if (d.note) { host.innerHTML = head + D(esc(d.note)); return; }
    let w = 16;
    for (const x of d.fields) w = Math.max(w, String(f.vals[x.key] || "").length + 3, x.kind === "secret" ? 26 : 0,
      ...(x.options || []).map((o) => String(o).length + 4));
    w = Math.min(44, w);
    let h = head + `<div class="scroll"><table class="sf" style="--fw:${w}ch">`;
    if (d.new) {
      h += `<tr><td class="nm">Connector</td><td class="ed"><select data-gk="kind">${d.kinds.map(([k, l]) => `<option value="${esc(k)}"${k === d.kind ? " selected" : ""}>${esc(l)}</option>`).join("")}</select></td><td class="hint"></td></tr>`
        + `<tr><td class="nm">Name</td><td class="ed"><input data-gk="name" value="${esc(draft.name)}" autocomplete="off" spellcheck="false" placeholder="e.g. OKX"></td><td class="hint"></td></tr>`;
    }
    for (const x of d.fields) {
      const pend = !d.new && f.vals[x.key] !== f.base[x.key];
      let ed;
      if (x.fixed) ed = `<span class="fixed">${esc(x.value || "—")}</span>`;
      else if (x.kind === "select") {
        const opts = x.options.slice();
        if (f.vals[x.key] && !opts.includes(f.vals[x.key])) opts.unshift(f.vals[x.key]);
        ed = `<select class="${pend ? "pending" : ""}" data-gf="${esc(x.key)}">${(f.vals[x.key] ? [] : ['<option value="" selected>—</option>']).concat(opts.map((o) =>
          `<option value="${esc(o)}"${o === f.vals[x.key] ? " selected" : ""}>${esc(o)}</option>`)).join("")}</select>`;
      } else if (x.kind === "secret") {
        ed = `<input type="password" class="${pend ? "pending" : ""}" data-gf="${esc(x.key)}" value="${esc(f.vals[x.key])}" autocomplete="new-password" spellcheck="false" placeholder="${x.set ? "•••••••••••••••• saved" : ""}">`;
      } else {
        // an address comes starred but for its last characters: a paste replaces it whole
        ed = `<input class="${pend ? "pending" : ""}" data-gf="${esc(x.key)}" value="${esc(f.vals[x.key])}" autocomplete="off" spellcheck="false"${x.masked ? ' data-masked="1" title="starred: paste a new address to change it"' : ""}>`;
      }
      h += `<tr><td class="nm${pend ? " pending" : ""}" title="${esc(x.hint || x.key)}">${esc(x.label)}${x.required ? " *" : ""}</td><td class="ed">${ed}</td><td class="hint"></td></tr>`;
    }
    h += "</table></div>";
    if (d.new) {
      h += '<div class="ctl" id="gf-bar"><span class="state warn b">not created yet</span><button data-cmd="gwf-create">Create</button><button data-cmd="gwf-discard">Discard</button></div>';
    } else {
      const n = gwPending(f).length;
      h += `<div class="ctl" id="gf-bar"><span class="state ${n ? "warn b" : "dim"}">${n ? plural(n, "unsaved change") : "no unsaved changes"}</span>`
        + `<button data-cmd="gwf-save" ${n ? "" : "disabled"}>Save changes</button><button data-cmd="gwf-discard" ${n ? "" : "disabled"}>Discard</button></div>`;
    }
    host.innerHTML = h;
  }

  $("gw-form").addEventListener("input", (e) => gwFormInput(e.target));
  $("gw-form").addEventListener("focusin", (e) => {
    const el = e.target, f = gwForms.get(route().sel);
    if (el.dataset.masked && f && f.vals[el.dataset.gf] === f.base[el.dataset.gf]) el.select();
  });
  $("gw-form").addEventListener("change", (e) => gwFormInput(e.target, true));
  function gwFormInput(el, changed) {
    const id = route().sel, f = gwForms.get(id);
    if (!f) return;
    if (el.dataset.gk === "name") { draft.name = el.value; return; }
    if (el.dataset.gk === "kind" && changed) {
      draft = { kind: el.value, name: draft.name, exchange: "" };
      gwForms.delete("new"); gwFormShown = ""; syncGatewayForm();
      return;
    }
    const k = el.dataset.gf;
    if (!k) return;
    f.vals[k] = el.value;
    if (id === "new" && k === "exchange" && changed) {
      draft.exchange = el.value;
      loadGwForm("new", f.vals);                        // its fields follow the exchange
      return;
    }
    if (id !== "new") {
      const on = f.vals[k] !== f.base[k];
      el.classList.toggle("pending", on);
      const nm = el.closest("tr").querySelector("td.nm");
      if (nm) nm.classList.toggle("pending", on);
      const bar = $("gf-bar"), n = gwPending(f).length;
      bar.firstElementChild.className = "state " + (n ? "warn b" : "dim");
      bar.firstElementChild.textContent = n ? plural(n, "unsaved change") : "no unsaved changes";
      bar.querySelectorAll("button").forEach((b) => { b.disabled = !n; });
    }
  }

  // IB Gateway's screen: noVNC over the panel's /ibgw/vnc websocket, in #ib-screen
  let RFB = null, rfb = null, rfbWanted = false;
  function ibScreen(on, ib) {
    const box = $("ib-screen");
    if (!on) {
      if (rfb) { const r = rfb; rfb = null; try { r.disconnect(); } catch (e) { /* gone */ } }
      rfbWanted = false; box.hidden = true; box.innerHTML = "";
      return;
    }
    box.hidden = false;
    if (!ib.screen_up) {
      if (rfb) { const r = rfb; rfb = null; try { r.disconnect(); } catch (e) { /* gone */ } }
      rfbWanted = false;
      box.innerHTML = `<div class="title">IB Gateway screen</div>${D("The screen is not up: Start IB Gateway.")}`;
      return;
    }
    if (rfbWanted) return;
    rfbWanted = true;
    box.innerHTML = '<div class="title">IB Gateway screen</div><span class="dim" id="ib-status">connecting…</span><div id="ib-view"></div>';
    for (const t of ["keydown", "keyup", "keypress"]) box.addEventListener(t, (e) => e.stopPropagation());
    if (!box.dataset.numpad) {
      // the numpad: noVNC sends its keys as KP_1 …, which the virtual display (no NumLock)
      // reads as End, Down … so nothing is typed. Sent as the plain keys instead (the
      // character the browser made, so with NumLock off here they stay End, Down …),
      // caught before noVNC (capture, on its parent).
      box.dataset.numpad = "1";
      const held = new Map();                   // code → the keysym sent at its keydown
      const numpad = (e) => {
        if (!rfb || !e.code.startsWith("Numpad")) return;
        const down = e.type === "keydown";
        const ks = down ? (e.key === "Enter" ? 0xff0d : e.key.length === 1 ? e.key.charCodeAt(0) : null)
          : held.get(e.code);
        if (ks == null) return;
        e.preventDefault(); e.stopPropagation();
        if (down) held.set(e.code, ks); else held.delete(e.code);
        rfb.sendKey(ks, ks === 0xff0d ? "Enter" : "", down);
      };
      box.addEventListener("keydown", numpad, true);
      box.addEventListener("keyup", numpad, true);
    }
    const ready = RFB ? Promise.resolve(RFB) : import(new URL("ibgw-novnc/core/rfb.js", location.href).href).then((m) => (RFB = m.default));
    ready.then((R) => {
      if (!rfbWanted) return;
      const u = new URL("ibgw/vnc", location.href);
      u.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      rfb = new R($("ib-view"), u.href, { wsProtocols: ["binary"] });
      rfb.scaleViewport = true; rfb.resizeSession = false; rfb.background = "#1a1a1a";
      rfb.addEventListener("connect", () => { const s = $("ib-status"); if (s) { s.textContent = "● live"; s.className = "pos"; } });
      rfb.addEventListener("disconnect", () => { rfb = null; rfbWanted = false; const s = $("ib-status"); if (s) { s.textContent = "the screen closed: highlight IB Gateway again to reconnect"; s.className = "warn"; } });
    }).catch((e) => { const s = $("ib-status"); if (s) { s.textContent = "the viewer did not load: " + e; s.className = "err"; } });
  }

  async function loadGateways() {
    if (route().tab !== "gw") return;
    const id = route().sel || "";
    try {
      const d = await getJSON("/api/gateways?id=" + encodeURIComponent(id === "new" ? "" : id));
      if ((route().sel || "") === id) { gwDoc = d; gwErr = null; }
    } catch (e) {
      gwErr = e.message;
    }
    if (route().tab === "gw" && doc) { drawGateways(); syncGatewayForm(); }
  }

  // ── Strategies: the templates and the saved strategies (StrategyTree), the detail ──
  let strDoc = null, strErr = null, strDetail = null, strDetailFor = "", strDraft = {};
  const shutCats = new Set(JSON.parse(localStorage.getItem("atjWebCats") || "[]"));
  function toggleCat(c) {
    shutCats.has(c) ? shutCats.delete(c) : shutCats.add(c);
    localStorage.setItem("atjWebCats", JSON.stringify([...shutCats]));
    drawStrategiesTab();
  }
  async function loadStrategies(quiet) {
    try { strDoc = await getJSON("/api/strategies"); strErr = null; } catch (e) { strErr = e.message; }
    if (!quiet || route().tab === "str") drawStrategiesTab();
    drawMenu();
  }
  function strSelQuery(sel) {
    if (!sel) return "";
    if (sel.startsWith("t:")) return "?path=" + encodeURIComponent(sel.slice(2));
    if (sel.startsWith("p:")) {
      const rest = sel.slice(2), i = rest.indexOf("/");
      return `?template=${encodeURIComponent(rest.slice(0, i))}&name=${encodeURIComponent(rest.slice(i + 1))}`;
    }
    return "";
  }
  async function loadStrategyDetail(force) {
    const sel = route().sel || "";
    if (!force && sel === strDetailFor) return;
    strDetailFor = sel; strDetail = null;
    drawStrategiesTab();
    if (!sel) return;
    try {
      const d = await getJSON("/api/strategies" + strSelQuery(sel));
      if (route().sel === sel) { strDoc = d; strDetail = d.detail || { missing: true }; }
    } catch (e) {
      if (route().sel === sel) strDetail = { error: e.message };
    }
    drawStrategiesTab();
  }

  // a template's line (entry_label)
  function templateLabel(t) {
    if (t.broken) return `<span class="err">✗ ${esc(t.label)}  (strategy.json unreadable)</span>`;
    if (!t.name) return `${esc(t.label)}  (zip)`;
    const ok = t.single || t.cross;
    let h = t.fav ? '<span class="warn b">★ </span>' : `<span class="${ok ? "pos" : "dim"}">◆ </span>`;
    h += `<span class="${ok ? "b" : "dim"}">${esc(t.label)}</span>`;
    if (!ok) h += D("  not importable here");
    else if (t.users) h += `<span class="pos">  ${t.users} on Main</span>` + (t.cross ? D("  Cross-Exchange") : "");
    else if (t.cross) h += D("  Cross-Exchange");
    else if (t.state) h += D("  " + esc(t.state.split(" · ")[0]));
    if ((t.state || "").includes("other code")) h += '<span class="warn">  new code</span>';
    return h;
  }

  function drawStrategiesTab() {
    const tree = $("ns-tree"), right = $("ns-detail");
    if (!strDoc) { tree.innerHTML = strErr ? `<span class="err">${esc(strErr)}</span>` : D("loading…"); right.innerHTML = ""; return; }
    const sel = route().sel;
    const byName = new Map(strDoc.templates.filter((t) => t.name).map((t) => [t.name, t]));
    const leaf = (last) => `<span class="g">${last ? "└── " : "├── "}</span>`;
    let h = "";
    if (!strDoc.templates.length) {
      h += `<div class="note-t">${D(`No template yet: Import one, a strategy package (a folder holding strategy.json and its code, or its .zip), or put it in ${esc(strDoc.root)}.`)}</div>`;
    }
    const sec = (id, title, n, rows, none) => {
      const shut = shutCats.has(id);
      let s = `<div class="cat" data-cat="${id}"><span class="pos b">${shut ? "▶" : "▼"} ${title}</span>${D("  " + n)}</div>`;
      if (shut) return s;
      if (!rows.length) return s + `<div>${leaf(true)}${D(none)}</div>`;
      return s + rows.map(([key, html], i) => `<div class="${sel === key ? "cur" : ""}" data-key="${esc(key)}">${leaf(i === rows.length - 1)}${html}</div>`).join("");
    };
    h += sec("templates", "TEMPLATES", strDoc.templates.length,
      strDoc.templates.map((t) => ["t:" + t.path, templateLabel(t)]), "none yet: Import one");
    h += '<div class="sep"></div>';
    h += sec("presets", "STRATEGIES", strDoc.presets.length, strDoc.presets.map((p) => {
      const e = byName.get(p.template);
      return [`p:${p.template}/${p.name}`, `<span class="${e ? "pos" : "dim"}">↳ </span><b>${esc(p.name)}</b>`
        + `<span class="${e ? "dim" : "warn"}">  ${esc(e ? e.label : p.template)}</span>${D(" · " + esc(p.market))}`];
    }), "none yet: a strategy's Settings on Main → Save strategy");
    const top = tree.scrollTop;
    tree.innerHTML = `<div class="tree">${h}</div>`;
    tree.scrollTop = top;
    drawStrategyDetail(sel);
  }

  function drawStrategyDetail(sel) {
    const right = $("ns-detail");
    if (!sel) { right.innerHTML = D("Highlight a template (◆) or a strategy (↳) on the left."); return; }
    const d = strDetail;
    if (!d) { right.innerHTML = D("loading…"); return; }
    if (d.error || d.missing) { right.innerHTML = `<span class="${d.error ? "err" : "warn"}">${esc(d.error || "no longer in this workspace")}</span>`; return; }
    if (d.kind === "preset") {
      // preset_text
      let t = `<span class="h">${esc(d.name)}</span>\n` + D("Saved strategy of ") + esc(d.template_label || d.template);
      const meta = [d.created ? `saved ${d.created}` : "", d.source ? `from ${d.source}` : ""].filter(Boolean);
      if (meta.length) t += D("  ·  " + esc(meta.join("  ·  ")));
      t += "\n";
      if (d.notes) t += esc(d.notes) + "\n";
      if (d.code_note) t += `<span class="warn">${esc(d.code_note)}</span>\n`;
      if (!d.has_template) t += '\n<span class="warn">Its template is not in this workspace.</span>\n';
      t += "\n" + D("Market   ") + esc(d.market) + "\n";
      t += '\n<span class="hd">SETTINGS</span>\n';
      if (!d.inputs.length) t += D("none: every input at its default") + "\n";
      const w = Math.max(0, ...d.inputs.map(([k]) => String(k).length));
      for (const [k, v, known] of d.inputs) t += `<span class="${known ? "dim" : "warn"}">${esc(pad(k, w))}  </span>${esc(v)}\n`;
      right.innerHTML = `<div class="t">${t}</div><div class="row-btns"><button data-cmd="preset-add" ${d.has_template ? "" : "disabled"}>Add to Main</button>`
        + '<button data-cmd="preset-rename">Rename</button><button data-cmd="preset-export">Export</button><button class="-danger" data-cmd="preset-delete">Delete</button></div>';
      return;
    }
    // report_text
    if (d.error) { right.innerHTML = `<span class="err">${esc(d.error)}</span>`; return; }
    let t = `<span class="h">${esc(d.label || "")}</span>\n`;
    const meta = [d.version ? "v" + d.version : "", d.author ? "by " + d.author : "", d.created ? "created " + d.created : ""].filter(Boolean);
    if (meta.length) t += D(esc(meta.join("  ·  "))) + "\n";
    if (d.tags.length) t += `<span class="warn">${d.tags.map((x) => "#" + esc(x)).join("  ")}</span>\n`;
    if (d.description) t += esc(d.description) + "\n";
    if (d.active.length) {
      t += '\n<span class="hd">ACTIVE ON MAIN</span>\n' + d.active.map((a) => `<span class="${a.running ? "pos" : "dim"}">${a.running ? "● " : "○ "}</span><b>${esc(a.key.split("/")[0])}</b>`
        + `<span class="${a.running ? "pos" : "dim"}">  ${a.running ? "running" : "stopped"}</span><span class="${a.live ? "pos" : "warn"}">  ${a.live ? "LIVE" : "DRY"}</span>\n`).join("");
    }
    if (d.update) t += '\n<span class="warn">Different code from the installed type: every project running it gets this code at its next start.</span>\n';
    if (!d.single && !d.cross) {
      right.innerHTML = `<div class="t">${t}\n<span class="warn">This panel imports Single- and Cross-Exchange strategies only.</span>\n</div>`;
      return;
    }
    t += '\n<span class="hd">REQUIREMENTS</span>\n';
    t += D("Market   ") + esc(d.market) + (d.want ? D(`  (written on ${esc(d.want)})`) : "") + "\n";
    t += D("Gateway  ") + esc(d.gateway) + "\n";
    if (d.cross) t += D("Hedge    ") + esc(d.hedge) + D("  every fill hedged there (Cross-Exchange)") + "\n";
    t += D(d.cross ? "         all picked on Main → Settings once added" : "         both picked on Main → Settings once added") + "\n";
    if (d.required.length) t += D("You set  ") + d.required.map(esc).join("\n         ") + "\n";
    if (d.optional_n > 0) t += D(`         + ${d.optional_n} more with defaults`) + "\n";
    d.requirements.forEach((x, i) => { t += D(i ? "         " : "Also     ") + esc(x) + "\n"; });
    const dr = strDraft[d.path] || { name: d.suggest, trust: false };
    strDraft[d.path] = dr;
    let h = `<div class="t">${t}</div>`
      + `<div class="ln"><span class="lbl w16">Project name</span><input data-str="name" value="${esc(dr.name)}" autocomplete="off" spellcheck="false"></div>`
      + `<div class="ln"><label class="chk"><input type="checkbox" data-str="trust"${dr.trust ? " checked" : ""}> I trust this code</label></div>`
      + `<div class="ln"><button data-cmd="tpl-import" ${dr.trust ? "" : "disabled"}>Import strategy</button><span class="dim" id="tpl-msg">${dr.trust ? `code ${esc(d.digest.slice(0, 12))}: it runs with the bot's rights` : 'tick "I trust this code"'}</span></div>`
      + `<div class="row-btns"><button data-cmd="tpl-fav">${d.fav ? "★ Favorite" : "☆ Favorite"}</button>`
      + `${d.folder ? '<button data-cmd="tpl-export">Export with strategies</button>' : ""}</div>`;
    right.innerHTML = h;
  }
  $("ns-detail").addEventListener("input", (e) => {
    const el = e.target, d = strDetail;
    if (!el.dataset.str || !d || !d.path) return;
    const dr = strDraft[d.path];
    if (el.dataset.str === "name") dr.name = el.value;
    if (el.dataset.str === "trust") {
      dr.trust = el.checked;
      const b = $("ns-detail").querySelector('[data-cmd="tpl-import"]');
      if (b) b.disabled = !dr.trust;
      const m = $("tpl-msg");
      if (m) m.textContent = dr.trust ? `code ${d.digest.slice(0, 12)}: it runs with the bot's rights` : 'tick "I trust this code"';
    }
  });
  function askImport() {
    openDlg({ head: "Import", title: "Import a strategy package",
      html: '<p class="note">A folder holding strategy.json and its code, or its .zip, as a path <b>on the panel\'s machine</b>. It is copied to the workspace\'s packages/; nothing is installed or run until you import it from its template, "I trust this code" ticked.</p>',
      input: { placeholder: "/path/to/package or package.zip" }, go: "Import",
      run: (path) => send({ what: "template", action: "import_package", path }, () => loadStrategies(), (a) => {
        if (/Replace/.test(a.error || "")) {
          openDlg({ title: "Replace the package?", html: `<p>${esc(a.error)}</p>`, go: "Replace", danger: true,
            run: () => send({ what: "template", action: "import_package", path, replace: true }, () => loadStrategies()) });
        }
      }) });
  }

  // ── Reporting: the daily realized PnL of the last 30 days (render_pnl) ─────
  function drawReporting() {
    const daily = doc.daily || [];
    const nets = daily.map((r) => Number(r.net || 0));
    let cap = D(`${daily.length} days with fills   cumulative `) + signed(daily.length ? daily[daily.length - 1].cum : null);
    if (daily.length) cap += D(`   best ${Math.max(...nets) >= 0 ? "+" : ""}${fmt(Math.max(...nets))}   worst ${Math.min(...nets) >= 0 ? "+" : ""}${fmt(Math.min(...nets))}`);
    $("pnl-cap").innerHTML = cap;
    drawSpark($("pnl-spark"), nets);
    $("pnl-days-body").innerHTML = '<table class="dt"><thead><tr><th>DATE</th><th class="r">DAY NET</th><th class="r">CUMULATIVE</th></tr></thead><tbody>'
      + daily.slice().reverse().map((r) => `<tr><td>${esc(r.date)}</td><td class="r">${signed(r.net)}</td><td class="r">${signed(r.cum)}</td></tr>`).join("")
      + "</tbody></table>";
    const labels = new Map(doc.strategies.map((s) => [s.key, s.label]));
    const by = Object.entries(doc.by_strategy || {}).filter(([, b]) => b && b.days).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
    $("pnl-totals-body").innerHTML = '<table class="dt"><thead><tr><th>STRATEGY</th><th class="r">NET</th><th class="r">DAYS</th></tr></thead><tbody>'
      + by.map(([k, b]) => `<tr><td>${esc(labels.get(k) || k)}</td><td class="r">${signed(b.net)}</td><td class="r dim">${b.days}</td></tr>`).join("")
      + "</tbody></table>";
  }
  // the Textual Sparkline: a bar a day, its height from the lowest day to the highest, its
  // colour from #1f6b59 (the lowest) to the accent (the highest)
  function drawSpark(cv, vals) {
    if (!cv || !cv.clientWidth) return;
    const dpr = window.devicePixelRatio || 1, W = cv.clientWidth, H = cv.clientHeight;
    cv.width = W * dpr; cv.height = H * dpr;
    const c = cv.getContext("2d");
    c.scale(dpr, dpr);
    c.clearRect(0, 0, W, H);
    if (!vals.length) {
      c.fillStyle = "#9e9e9e"; c.textAlign = "center"; c.textBaseline = "middle";
      c.font = `${getComputedStyle(cv).fontSize} "Roboto Mono", Consolas, monospace`;
      c.fillText("no realized PnL in the last 30 days", W / 2, H / 2);
      return;
    }
    const lo = Math.min(...vals), hi = Math.max(...vals), span = hi - lo || 1;
    const step = W / vals.length;
    const mix = (u) => {
      const a = [0x1f, 0x6b, 0x59], b = [0x00, 0xff, 0xc2];
      return `rgb(${a.map((x, i) => Math.round(x + (b[i] - x) * u)).join(",")})`;
    };
    vals.forEach((v, i) => {
      const u = (v - lo) / span, h = Math.max(2, u * H);
      c.fillStyle = mix(u);
      c.fillRect(Math.floor(i * step), H - h, Math.max(1, Math.ceil(step) - 1), h);
    });
  }

  // ── System: the machine, its use, the atjte processes (system_text) ───────
  let sysDoc = null, sysErr = null, sysTimer = null;
  async function loadSystem() {
    clearTimeout(sysTimer);
    if (route().tab !== "sys") return;
    try { sysDoc = await getJSON("/api/system"); sysErr = null; } catch (e) { sysErr = e.message; }
    drawSystem();
    if (!document.hidden && route().tab === "sys") sysTimer = setTimeout(loadSystem, SYSTEM_MS);
  }
  const level = (pct) => pct >= 90 ? "neg" : pct >= 80 ? "warn" : "pos";
  // a use bar of 24 cells, in ▇ (the Textual _bar)
  const bar = (pct) => pct == null ? '<span class="g26">' + "─".repeat(24) + "</span>"
    : `<span class="${level(pct)}">${"▇".repeat(Math.max(0, Math.min(24, Math.round(24 * pct / 100))))}</span>`
      + `<span class="g26">${"▇".repeat(24 - Math.max(0, Math.min(24, Math.round(24 * pct / 100))))}</span>`;
  function drawSystem() {
    const el = $("sys-body");
    if (!sysDoc) { el.innerHTML = sysErr ? `<span class="err">cannot read the machine: ${esc(sysErr)}</span>` : D("loading…"); return; }
    const s = sysDoc;
    let h = '<div class="h">MACHINE</div><div class="mach">'
      + [["Region", s.region], ["System", s.os], ["Cores", s.cores], ["Up", age(s.uptime_s)]].map(([k, v]) => `<span>${k}</span><span>${esc(v)}</span>`).join("")
      + "</div>";
    const use = [];
    use.push(["CPU", s.cpu_pct, s.load ? "load " + s.load.map((x) => x.toFixed(2)).join(" · ") + " (1 · 5 · 15 min)" : ""]);
    if (s.mem_total) use.push(["Memory", 100 * s.mem_used / s.mem_total, `${size(s.mem_used)} of ${size(s.mem_total)} · ${size(s.mem_avail)} free`]);
    if (s.swap_total) { const u = s.swap_total - (s.swap_free || 0); use.push(["Swap", 100 * u / s.swap_total, `${size(u)} of ${size(s.swap_total)}`]); }
    for (const d of s.disks) use.push(["Disk", d.total ? 100 * d.used / d.total : null, `${size(d.used)} of ${size(d.total)} · ${size(d.total - d.used)} free · ${d.path}`]);
    h += '<div class="h gap">USE</div><div class="use">' + use.map(([l, p, det]) =>
      `<span class="lbl">${l}</span><span class="bar24">${bar(p)}</span><span class="pct ${p == null ? "dim" : level(p)}">${p == null ? "—" : Math.round(p) + "%"}</span><span class="det">${esc(det)}</span>`).join("") + "</div>";
    h += '<div class="h gap">ATJTE PROCESSES</div>';
    if (!s.procs.length) h += D("none found (only read on Linux)");
    else {
      h += '<table class="dt text sys"><thead><tr><th>PROCESS</th><th>ROLE</th><th class="r">PID</th><th class="r">CPU</th><th class="r">MEMORY</th><th class="r">RUNNING</th></tr></thead><tbody>'
        + s.procs.map((p) => `<tr><td class="t2">${esc(p.name)}</td><td class="dim">${esc(p.role)}</td><td class="r dim">${p.pid}</td>`
          + `<td class="r ${p.cpu_pct == null ? "dim" : level(p.cpu_pct / Math.max(1, s.cores))}">${p.cpu_pct == null ? "—" : p.cpu_pct.toFixed(1) + "%"}</td>`
          + `<td class="r t2">${size(p.rss)}</td><td class="r t2">${age(p.age_s)}</td></tr>`).join("")
        + `<tr class="total"><td>Total</td><td></td><td></td><td class="r">${s.procs.reduce((a, p) => a + (p.cpu_pct || 0), 0).toFixed(1)}%</td>`
        + `<td class="r">${size(s.procs.reduce((a, p) => a + p.rss, 0))}</td><td></td></tr></tbody></table>`;
    }
    h += `<div class="note-p">Read every ${SYSTEM_MS / 1000} s while this tab is open. CPU of a process: 100% = one core of ${s.cores}. Amber from 80% use, red from 90%.</div>`;
    el.innerHTML = h;
  }

  // ── Settings: the workspace, the font size, the timezone, the notifications; About ──
  let setDoc = null, setErr = null, setShown = "";
  async function loadSettings() {
    try { setDoc = await getJSON("/api/settings"); setErr = null; } catch (e) { setErr = e.message; }
    setShown = "";
    drawSettings();
    drawAbout();
  }
  function drawSettings() {
    const el = $("set-body");
    if (!setDoc) { el.innerHTML = setErr ? `<span class="err">${esc(setErr)}</span>` : D("loading…"); return; }
    const want = JSON.stringify(setDoc);
    if (setShown === want) return;
    setShown = want;
    const s = setDoc;
    const pw = Math.max(...s.workspaces.map((w) => w.name.length));
    let h = '<div class="h">WORKSPACE</div>'
      + `<div class="ln"><span class="lbl">Workspace</span><select id="ws-sel">${s.workspaces.map((w) =>
        `<option value="${esc(w.root)}"${w.root === s.workspace ? " selected" : ""}>${esc(pad(w.name, pw))}${w.where ? "   " + esc(w.where) : ""}${w.ok ? "" : "   (not a workspace any more)"}</option>`).join("")}</select></div>`
      + '<div class="ln tight"><span class="lbl">New name</span><input id="ws-new" maxlength="40" placeholder="the new workspace\'s name — Enter" autocomplete="off" spellcheck="false"><button data-cmd="ws-create">Create</button></div>'
      + `<div class="note-p">Everything here is this workspace's: its strategies/, data/, gateways/, strategy_types/ and env/. Bots and gateways that run elsewhere are not stopped by a switch. A new workspace is made by name in ${esc(s.home)}.\n\nThis one: ${esc(s.workspace)}</div>`;
    h += '<div class="h gap">DISPLAY</div><div class="ln"><b>Font size</b>' + D("  (pixels, the browser version)") + "</div>"
      + `<div class="ln tight fsz">${(s.font_sizes || []).map((z) => `<span data-cmd="fs" data-size="${z}" class="${z === s.font_size ? "on" : ""}">${z}</span>`).join("")}</div>`
      + '<div class="note-p">Click a size: it is saved for every browser tab and this page reloads at it.</div>'
      + '<div class="ln"><b>Base currency</b>' + D("  (the accounts' NAV and the totals on Main)") + "</div>"
      + `<div class="ln tight fsz">${(s.base_ccys || []).map((c) => `<span data-cmd="base-ccy" data-ccy="${esc(c)}" class="${c === s.base_ccy ? "on" : ""}">${esc(c)}</span>`).join("")}</div>`
      + '<div class="note-p">Each account\'s NAV is converted at the rate its gateway keeps with the day\'s NAV (OKX\'s own), or at a running bot\'s mid on a USD coin / that currency (e.g. USDC/EUR). The USD stable coins count as USD.</div>';
    h += '<div class="h gap">TIME</div>'
      + `<div class="ln"><span class="lbl">Timezone</span><input id="tz-in" list="dl-tz" value="${esc(s.timezone)}" placeholder="type a city to find it (empty: ${esc(s.tz_local)})" autocomplete="off" spellcheck="false">`
      + `<datalist id="dl-tz">${s.timezones.map((z) => `<option value="${esc(z)}">`).join("")}</datalist></div>`
      + `<div class="note-p">Now ${esc(s.tz_text)}. The workspace's ONE timezone: the clock above, "today" and PnL by day here and in ACP, and the bots' risk day (the daily loss and volume limits roll at its midnight; a bot reads it when it starts). Type a city's name to find it in the list.</div>`;
    h += '<div class="h gap">NOTIFICATIONS</div>';
    const n = s.notify;
    if (!n) h += '<div class="note-p">This atjte has no notifications.</div>';
    else if (n.error) h += `<div class="note-p err">✗ ${esc(n.error)}</div>`;
    else {
      for (const c of n.channels) {
        h += `<div class="ln tight nt"><span class="lbl">${esc(c.label)}</span>`
          + `<button class="${c.on ? "on" : "off"}" data-cmd="nt-on" data-ch="${c.id}" data-on="${!c.on}">${c.on ? "On" : "Off"}</button>`
          + `<button class="off lvl" data-cmd="nt-level" data-ch="${c.id}" data-level="${esc(n.levels[(n.levels.indexOf(c.level) + 1) % n.levels.length])}" title="click: the next level">${esc(c.level)}</button>`
          + c.secrets.map((x) => `<input type="password" data-secret="${esc(x.name)}" autocomplete="new-password" spellcheck="false" placeholder="${esc(c.set.includes(x.name) ? `${x.name}: set — type to replace` : x.name + (x.optional ? " (optional)" : ""))}">`).join("")
          + `<button class="off" data-cmd="nt-test" data-ch="${c.id}">Test</button>`
          + `<span class="${c.on && c.missing.length ? "warn" : c.on ? "pos" : "dim"}">${c.on && c.missing.length ? "needs " + esc(c.missing.join(", ")) : c.on ? "● on" : "○ off"}</span></div>`;
      }
      h += '<div class="ln tight"><button data-cmd="nt-save">Save</button></div>';
      let note = D("Alerts from the bots and gateways of this workspace: a bot that stops trading or reaches a daily limit, a gateway's risk halt. Each channel gets the alerts at its level or above (critical &gt; warning &gt; info); click a level to change it. The keys are saved to env/.env and never shown again. Save, then Test.");
      if (n.recent.length) {
        note += "\n\n" + '<span class="hd">Last sent</span>\n' + n.recent.map((a) => {
          const ok = Object.values(a.result).every((v) => v === "ok");
          const when = a.t ? new Date((a.t + (doc ? doc.tz_offset_s || 0 : 0)) * 1000).toISOString().slice(5, 16).replace("T", " ") : "";
          return D(esc(when) + "  ") + `<span class="${a.level === "critical" ? "err" : a.level === "warning" ? "warn" : "dim"}">${esc(pad(a.level || "", 9))}</span>`
            + `<span class="t2">${esc(String(a.title || "").slice(0, 70))}  </span>`
            + `<span class="${ok ? "pos" : "err"}">${Object.entries(a.result).map(([k, v]) => esc(`${k} ${v === "ok" ? "✓" : v}`.slice(0, 60))).join(", ")}</span>`;
        }).join("\n");
      }
      h += `<div class="note-p t">${note}</div>`;
    }
    el.innerHTML = h;
  }
  $("set-body").addEventListener("change", (e) => {
    const el = e.target;
    if (el.id === "ws-sel") {
      const root = el.value;
      if (!setDoc || root === setDoc.workspace) return;
      openDlg({ title: "Switch the workspace?", html: `<p>The panel works in ${esc(root)} from now on (and at its next start). Bots and gateways of this one keep running.</p>`,
        go: "Switch", run: () => send({ what: "settings", action: "workspace", root }, () => setTimeout(() => location.reload(), 600)),
        cancel: () => { el.value = setDoc.workspace; } });
    } else if (el.id === "tz-in") {
      const name = el.value.trim();
      if (!setDoc || name === setDoc.timezone) return;
      if (name && !setDoc.timezones.includes(name)) { flash(`✗ ${name}: not a timezone of the list`, false); return; }
      send({ what: "settings", action: "timezone", name }, () => { loadSettings(); load(); });
    }
  });
  $("set-body").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target.id === "ws-new") { e.preventDefault(); $("set-body").querySelector('[data-cmd="ws-create"]').click(); }
  });

  function drawAbout() {
    const a = setDoc && setDoc.about;
    const hd = (s) => `<span class="hd">${s}</span>\n`;
    const bullet = (head, body) => `<span class="pos"> • </span><b>${head}</b> — ${body}\n`;
    const link = (u) => `<a href="${esc(u)}" target="_blank" rel="noopener">${esc(String(u).replace(/^https?:\/\//, ""))}</a>`;
    let t = `<span class="h">${esc(a ? a.name : "Strategy Panel")}</span>` + D(`  ·  atjte ${esc(a ? a.version : "")}  ·  MIT`) + "\n"
      + `by <span class="h">${esc(a ? a.credit : "ATJ Research")}</span>\n\n`
      + "The workspace's strategies — Single-Exchange (one venue market, quoted by an imported strategy type's own code: atjte.sdk.single_exchange) and Cross-Exchange (a venue market quoted off a hedge, every fill hedged on an MT5, cTrader or IBKR gateway: atjte.sdk.cross_exchange) — and the way to add one: \"New Strategy\" on Main imports a strategy package (a folder holding strategy.json and its code).\n\n"
      + hd("WHAT IT READS")
      + bullet("Bots", "each strategy's heartbeat (bot_state.json), report/ and log")
      + bullet("Gateways", "gateway.json, the heartbeat and the accounts each one publishes")
      + bullet("Nothing else", "no venue, no gateway socket: it never sends an order")
      + "\n" + hd("RUNNING A STRATEGY")
      + "Start its gateway, then the strategy: its Start button on Main, or\n"
      + '<span class="pos">   atjte bot &lt;workspace&gt;/strategies/&lt;project&gt;/strategies/&lt;name&gt;</span>\n'
      + "A bot runs on its own: closing this page or the panel does not stop it. A new strategy is in DRY RUN (LIVE_TRADING = False) until its settings say otherwise.\n"
      + "\n" + hd("OPEN SOURCE")
      + "Part of atjte, MIT licensed: " + (a ? link(a.url) : "") + "\n"
      + "The browser version's charts are TradingView Lightweight Charts™ (Apache-2.0, © TradingView, Inc.): " + link("https://www.tradingview.com/lightweight-charts/") + "\n"
      + "\n" + hd("RISK")
      + D("Trading carries a risk of loss. Imported strategy code runs with the bot's rights: import only code you trust.") + "\n";
    $("about-body").innerHTML = `<div class="t">${t}</div>`;
  }

  // ── a small Markdown reader for the Docs tab (the strategy types' DOCS.md) ──
  function inline(t) {
    return esc(t).replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>").replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<i>$2</i>")
      .replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  }
  function markdown(md) {
    const lines = String(md || "").replace(/\r/g, "").split("\n");
    let h = "", i = 0;
    while (i < lines.length) {
      const l = lines[i];
      if (/^```/.test(l)) {
        const code = [];
        for (i++; i < lines.length && !/^```/.test(lines[i]); i++) code.push(lines[i]);
        h += `<pre class="log">${esc(code.join("\n"))}</pre>`; i++; continue;
      }
      const hm = /^(#{1,4})\s+(.*)$/.exec(l);
      if (hm) { const n = Math.min(4, hm[1].length + 1); h += `<h${n}>${inline(hm[2])}</h${n}>`; i++; continue; }
      if (/^\s*\|/.test(l)) {
        const rows = [];
        for (; i < lines.length && /^\s*\|/.test(lines[i]); i++) rows.push(lines[i]);
        const cells = (r) => r.trim().replace(/^\||\|$/g, "").split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
        const body = rows.filter((r, j) => !(j === 1 && /^[\s|:-]+$/.test(r)));
        h += "<table><thead><tr>" + cells(body[0]).map((c) => `<th>${inline(c)}</th>`).join("") + "</tr></thead><tbody>"
          + body.slice(1).map((r) => "<tr>" + cells(r).map((c) => `<td>${inline(c)}</td>`).join("") + "</tr>").join("") + "</tbody></table>";
        continue;
      }
      if (/^\s*[-*]\s+/.test(l)) {
        const items = [];
        for (; i < lines.length && /^\s*[-*]\s+/.test(lines[i]); i++) items.push(lines[i].replace(/^\s*[-*]\s+/, ""));
        h += "<ul>" + items.map((x) => `<li>${inline(x)}</li>`).join("") + "</ul>"; continue;
      }
      if (!l.trim()) { i++; continue; }
      const para = [];
      for (; i < lines.length && lines[i].trim() && !/^(#{1,4}\s|```|\s*\||\s*[-*]\s+)/.test(lines[i]); i++) para.push(lines[i]);
      h += `<p>${inline(para.join(" "))}</p>`;
    }
    return h;
  }

  function draw() {
    drawStrip();
    drawClock();
    if (!doc) return;
    const r = route();
    if (r.tab !== "main") chart(null);
    if (r.tab === "main") {
      // a row is always highlighted, as in the Textual table: the first strategy at first,
      // and for an address naming no strategy of this workspace (an old link, a deleted one)
      const known = r.sel && (r.sel.startsWith("a:") || doc.strategies.some((x) => "s:" + x.key === r.sel));
      if (!known) {
        const first = groups().find(([n]) => !collapsed.has(n));
        if (first && first[1].length) { go("main", "s:" + first[1][0].key); return; }
      }
      drawStrategyTable();
      drawAccounts();
      drawRight();
    } else if (r.tab === "pnl") drawReporting();
    else if (r.tab === "gw") drawGateways();
    else if (r.tab === "sys") drawSystem();
    else if (r.tab === "set") drawSettings();
    else if (r.tab === "about") drawAbout();
  }

  // ── the dialog: what will happen, and its own button to go (never Enter, but in a text box) ──
  let dlgOn = null;
  function openDlg(o) {
    dlgOn = o;
    const d = $("dlg");
    d.innerHTML = `<div class="pane dlg -active" role="dialog" aria-modal="true"><div class="title">${esc(o.head || "Confirm")}</div>`
      + `<p class="q">${o.title}</p>${o.html || ""}`
      + (o.input ? `<div class="dlg-in">${o.input.area ? `<textarea id="dlg-in" rows="4" spellcheck="false" placeholder="${esc(o.input.placeholder || "")}"></textarea>`
        : `<input id="dlg-in" value="${esc(o.input.value || "")}" autocomplete="off" spellcheck="false" placeholder="${esc(o.input.placeholder || "")}">`}</div>` : "")
      + `<div class="btns"><button class="plain" data-dlg="no">Cancel</button>`
      + `<button class="${o.danger ? "-danger" : ""}" data-dlg="yes">${o.go}</button></div></div>`;
    d.hidden = false;
    const inp = $("dlg-in");
    if (inp) { inp.focus(); if (inp.select) inp.select(); } else d.querySelector('[data-dlg="no"]').focus();
  }
  function closeDlg(cancelled) {
    const o = dlgOn;
    dlgOn = null; $("dlg").hidden = true; $("dlg").innerHTML = "";
    if (cancelled !== false && o && o.cancel) o.cancel();
  }
  $("dlg").addEventListener("click", (e) => {
    if (e.target === $("dlg") || e.target.closest('[data-dlg="no"]')) { closeDlg(); return; }
    if (e.target.closest('[data-dlg="yes"]') && dlgOn) {
      const o = dlgOn, inp = $("dlg-in");
      const v = inp ? inp.value : undefined;
      if (o.input && !o.input.area && !String(v || "").trim() && !o.input.empty) { inp.focus(); return; }
      closeDlg(false); o.run(v);
    }
  });

  let flashTimer = null;
  function flash(text, ok) {
    const f = $("flash");
    f.textContent = text; f.className = ok ? "ok" : "err"; f.hidden = false;
    clearTimeout(flashTimer);
    flashTimer = setTimeout(() => { f.hidden = true; }, ok ? 10000 : 20000);
  }

  // every change: POST /api/action with the page's token; the answer flashed; then a reload
  const TOKEN = (document.querySelector('meta[name="atj-token"]') || {}).content || "";
  const busy = new Set();                     // "<what>:<id>" while its request runs
  async function send(body, onOk, onErr) {
    const k = body.what + ":" + (body.id || body.path || body.name || "");
    busy.add(k); if (doc) draw();
    try {
      const r = await fetch("/api/action", {
        method: "POST", cache: "no-store", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-ATJ-Token": TOKEN },
        body: JSON.stringify(Object.assign({ ws: (doc && doc.ws_root) || "" }, body)),
      });
      if (r.status === 401) { location.reload(); return; }
      const text = await r.text().catch(() => "");
      let ans = {};
      try { ans = JSON.parse(text); } catch (e) { ans = {}; }
      if (r.ok) { flash(ans.message || "done", true); if (onOk) onOk(ans); }
      else { flash("✗ " + (ans.error || text || `the panel answered ${r.status}`), false); if (onErr) onErr(ans); }
    } catch (e) {
      flash("✗ " + (e.message || "no answer"), false);
      if (onErr) onErr({});
    } finally {
      busy.delete(k);
      load();
    }
  }

  // a start / stop / restart button: off while its request runs or when it does not apply
  const btn = (what, id, act, label, cls, on, why) => {
    const off = busy.has(what + ":" + id) || !on;
    return `<button class="${cls || ""}" data-act="${act}" data-what="${what}" data-id="${esc(id)}"`
      + `${off ? " disabled" : ""}${why ? ` title="${esc(why)}"` : ""}>${label}</button>`;
  };

  // start / stop / restart: what will happen, LIVE or DRY RUN, what is cancelled
  document.addEventListener("click", (e) => {
    const b = e.target.closest("button[data-act]");
    if (!b || b.disabled) return;
    e.stopPropagation();
    askAct(b.dataset.what, b.dataset.id, b.dataset.act);
  }, true);

  function askAct(what, id, act) {
    if (what === "strategy") {
      const s = doc.strategies.find((x) => x.key === id);
      if (!s) return;
      const mode = s.live ? "LIVE" : "DRY";
      const where = `${esc(s.market)}${s.gateway ? ` through ${esc(s.gateway)}` : ""}`;
      if (act === "start") {
        openDlg({ title: `Start ${esc(s.label)}?`,
          html: (s.live ? `<p><span class="live">LIVE</span>: it places real orders on ${where}.</p>`
            : `<p><b>DRY RUN</b>: it sends no orders, it only follows ${where}.</p>`)
            + '<p class="note">It runs on its own: closing this page or the panel does not stop it.</p>',
          go: s.live ? "Start LIVE" : "Start dry run", danger: s.live,
          run: () => send({ what, id, action: "start", mode }) });
      } else if (act === "restart") {
        openDlg({ title: `Restart ${esc(s.label)}?`,
          html: `<p>It cancels its open orders, stops, and starts again${s.live ? ' in <span class="live">LIVE</span>' : " in DRY RUN"} on its saved settings, within a minute.${s.position ? ` Its position (${qty(s.position)} ${esc(s.unit)}) stays open meanwhile.` : ""}</p>`,
          go: "Restart", danger: s.live, run: () => send({ what, id, action: "restart", mode }) });
      } else {
        openDlg({ title: `Stop ${esc(s.label)}?`,
          html: `<p>It cancels its open orders on the way out${s.position ? `; its position (${qty(s.position)} ${esc(s.unit)}) stays open` : ""}.</p>`,
          go: "Stop", danger: true, run: () => send({ what, id, action: "stop" }) });
      }
      return;
    }
    const g = (gwDoc && gwDoc.gateways || []).find((x) => x.id === id);
    if (!g) return;
    const bots = doc.strategies.filter((x) => x.gateway === g.name && x.running);
    if (act === "start") {
      openDlg({ title: `Start the gateway ${esc(g.name)}?`, html: `<p>It connects to ${esc(g.venue || g.kind)}${g.port ? ` and serves port ${g.port}` : ""}.</p>`,
        go: "Start", run: () => send({ what, id, action: "start" }) });
    } else {
      openDlg({ title: `Stop the gateway ${esc(g.name)}?`,
        html: "<p>Every client's open orders are cancelled on the way out.</p>"
          + (bots.length ? `<p class="warn">${plural(bots.length, "running bot")} use${bots.length > 1 ? "" : "s"} it: `
            + `${bots.map((x) => esc(x.label)).join(", ")}. They lose their venue until it is back.</p>` : ""),
        go: "Stop", danger: true, run: () => send({ what, id, action: "stop" }) });
    }
  }

  // the other buttons: data-cmd
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-cmd]");
    if (!b || b.disabled) return;
    const cmd = b.dataset.cmd, r = route(), key = detailKey;
    const s = key && doc ? doc.strategies.find((x) => x.key === key) : null;
    const gid = r.tab === "gw" ? r.sel : null;
    const g = gid && gwDoc ? gwDoc.gateways.find((x) => x.id === gid) : null;
    const sd = strDetail;
    switch (cmd) {
      case "new-strategy": if ($("ov-add-menu").hidden) openMenu(null); else closeMenu(); break;
      case "pkg-import": askImport(); break;
      case "form-save": if (key) saveForm(key); break;
      case "form-discard": if (key) { forms.delete(key); formVersion++; syncStrategyForm(); drawRight(); } break;
      case "duplicate":
        if (s) openDlg({ title: `Duplicate ${esc(s.label)}?`, html: `<p>A new project with the same settings, in DRY RUN, under Unassigned (pick its ${s.cross ? "QUOTE_GATEWAY, QUOTE_SYMBOL, HEDGE_GATEWAY and HEDGE_SYMBOL" : "GATEWAY and SYMBOL"} on its Settings tab).</p>`,
          go: "Duplicate", run: () => send({ what: "strategy", action: "duplicate", id: key }) });
        break;
      case "save-preset":
        if (s) openDlg({ head: "Save strategy", title: `Save ${esc(s.key.split("/")[0])}`,
          html: "<p class=\"note\">Saved to Strategies (its template's): its settings and its market, never its gateway, account or run mode. New Strategy offers it under the template. A name: 2–48 lower-case letters, digits and _, starting with a letter.</p>",
          input: { value: s.key.split("/")[0].toLowerCase().replace(/[^a-z0-9_]/g, "_").slice(0, 48), placeholder: "lower-case letters, digits and _" }, go: "Save",
          run: (name) => send({ what: "strategy", action: "save_preset", id: key, name }, () => { strDoc = null; }, (a) => {
            if (/exists|taken|already/i.test(a.error || "")) openDlg({ title: `Replace the saved strategy ${esc(name)}?`, html: "<p>Ones on Main made from it keep their settings either way.</p>", go: "Replace", danger: true,
              run: () => send({ what: "strategy", action: "save_preset", id: key, name, replace: true }, () => { strDoc = null; }) });
          }) });
        break;
      case "rename-folder":
        if (s) openDlg({ head: "Rename project", title: `Rename ${esc(s.key.split("/")[0])}`, html: "<p class=\"note\">The project's new name (its folder under strategies/; its settings, state and report move with it).</p>",
          input: { value: s.key.split("/")[0] }, go: "Rename",
          run: (name) => send({ what: "strategy", action: "rename_folder", id: key, name }, () => go("main")) });
        break;
      case "remove":
        if (s) openDlg({ title: `Remove ${esc(s.key.split("/")[0])}?`, html: "<p>Moved to archive/, nothing erased.</p>",
          go: "Yes, remove", danger: true, run: () => send({ what: "strategy", action: "remove", id: key }, () => go("main")) });
        break;
      case "gw-new": draft = { kind: "ccxt", name: "", exchange: "" }; gwForms.delete("new"); go("gw", "new"); break;
      case "gw-remote":
        openDlg({ head: "Add remote", title: "A gateway another machine serves", html: '<p class="note">Paste the connection string its gateway host\'s page shows (atjte gateway-host --show-key): its address, port and token.</p>',
          input: { area: true, placeholder: "atjgw://…" }, go: "Add",
          run: (text) => send({ what: "gateway", action: "add_remote", text }, () => loadGateways()) });
        break;
      case "gw-delete":
        if (g) openDlg({ title: g.remote_host ? `Remove the remote gateway ${esc(g.name)}?` : `Delete ${esc(g.name)}?`,
          html: g.remote_host ? "<p>It runs on, on its host; its token leaves env/.env (paste its connection string again to add it back).</p>"
            : "<p>Its folder moves to gateways/ removed/ (nothing is erased; moving it back restores it).</p>",
          go: g.remote_host ? "Remove" : "Delete", danger: true,
          run: () => send({ what: "gateway", action: "delete", id: gid }, () => go("gw")) });
        break;
      case "gw-keys": {
        const has = gwDoc.detail && gwDoc.detail.keypair && gwDoc.detail.keypair.public;
        if (!has) { send({ what: "gateway", action: "keys", id: gid }); break; }
        openDlg({ title: `Replace ${esc(g ? g.name : "")}'s key pair?`, html: "<p>Its private key replaces the one in gateway.env, which is gone for good: the venue's API key made from the current public key stops working, and a new one has to be made from the new public key.</p>",
          go: "Replace", danger: true, run: () => send({ what: "gateway", action: "keys", id: gid }) });
        break;
      }
      case "gw-copy": {
        const t = gwDoc.detail && gwDoc.detail.keypair && gwDoc.detail.keypair.public;
        if (t && navigator.clipboard) navigator.clipboard.writeText(t).then(() => flash("✓ public key copied", true), () => flash("✗ the browser refused the copy: select it in the detail", false));
        break;
      }
      case "gw-risk-reset":
        if (g) openDlg({ title: `Reset ${esc(g.name)}'s risk halt?`, html: `<p>It accepts orders again on ${esc(g.halted.join(", "))}. The day's figures are kept, so a limit still reached halts it again at once. The bots it halted stay stopped until each is restarted.</p>`,
          go: "Reset", danger: true, run: () => send({ what: "gateway", action: "risk_reset", id: gid }) });
        break;
      case "gwf-save": {
        const f = gwForms.get(gid);
        if (f) send({ what: "gateway", action: "save", id: gid, values: f.vals }, () => { gwForms.delete(gid); gwFormShown = ""; syncGatewayForm(); });
        break;
      }
      case "gwf-discard":
        if (gid === "new") { gwForms.delete("new"); go("gw"); } else { gwForms.delete(gid); gwFormShown = ""; syncGatewayForm(); }
        break;
      case "gwf-create": {
        const f = gwForms.get("new");
        if (!f) break;
        if (!draft.name.trim()) { flash("✗ a name for the gateway", false); break; }
        send({ what: "gateway", action: "create", kind: f.d.kind, name: draft.name.trim(), values: f.vals },
          () => { gwForms.delete("new"); go("gw"); });
        break;
      }
      case "ib": {
        const a = b.dataset.ib, ib = gwDoc.ibgw || {};
        const say = { install: [`Install IB Gateway (${esc(ib.mode || "paper")})?`, `<p>On this server: Ubuntu's Xvfb, x11vnc and noVNC packages, IBKR's stable IB Gateway (about 300 MB from interactivebrokers.com) and IBC (from github.com/IbcAlpha/IBC), as the atjte-ibgw service started at boot. It uses about 0.5–1 GB of memory${ib.mem_mb != null ? ` (${ib.mem_mb} MB available now)` : ""}. No password is stored: you log in on its screen.</p>`],
          start: ["Start IB Gateway?", "<p>It waits for a login on its screen.</p>"],
          stop: ["Stop IB Gateway?", "<p><b>This logs you out of IBKR.</b> The atjte IBKR gateway loses its connection, and a Start needs a full login again (password and IBKR Mobile).</p>"],
          restart: ["Restart IB Gateway?", "<p><b>This logs you out of IBKR.</b> IB Gateway starts again at its login screen: log in on it again (password and IBKR Mobile). Until then the atjte IBKR gateway has no connection.</p><p>Its own daily restart does not need this: it logs back in by itself.</p>"] }[a];
        openDlg({ title: say[0], html: say[1], go: a[0].toUpperCase() + a.slice(1), danger: a === "stop" || a === "restart",
          run: () => send({ what: "ibgw", action: a, id: "ibgw", mode: ib.mode || "paper" }, () => loadGateways()) });
        break;
      }
      case "ib-mode": {
        const m = b.dataset.mode, ib = gwDoc.ibgw || {};
        if (m === ib.mode) break;
        openDlg({ title: `Switch IB Gateway to ${m}?`, html: `<p><b>This logs you out of IBKR.</b> It restarts and waits for a ${m} login on its screen. Its API moves to port ${m === "live" ? 4001 : 4002}: point the atjte IBKR gateway there.</p>`,
          go: `Switch to ${m}`, danger: m === "live", run: () => send({ what: "ibgw", action: m, id: "ibgw" }, () => loadGateways()) });
        break;
      }
      case "str-reload": loadStrategies(); loadStrategyDetail(true); break;
      case "tpl-import": {
        const dr = sd && strDraft[sd.path];
        if (!dr) break;
        openDlg({ title: `Import ${esc(sd.label)} as ${esc(dr.name)}?`, html: "<p>Its code is installed and runs with the bot's rights. The new strategy is in DRY RUN, under Unassigned: pick its gateway and symbol in its Settings.</p>",
          go: "Import", run: () => send({ what: "template", action: "import", path: sd.path, digest: sd.digest, name: dr.name, trust: dr.trust === true },
            () => { delete strDraft[sd.path]; loadStrategies(); loadStrategyDetail(true); }) });
        break;
      }
      case "tpl-fav": if (sd) send({ what: "template", action: "favorite", path: sd.path }, () => { loadStrategies(); loadStrategyDetail(true); }); break;
      case "tpl-export": if (sd) send({ what: "template", action: "export", path: sd.path }); break;
      case "preset-add":
        if (sd) openDlg({ title: `Add a strategy from ${esc(sd.name)}?`, html: "<p>A new project with its settings, in DRY RUN, through the one gateway that can take its market (else under Unassigned).</p>",
          go: "Add to Main", run: () => send({ what: "preset", action: "add", template: sd.template, name: sd.name }) });
        break;
      case "preset-rename":
        if (sd) openDlg({ head: "Rename", title: `Rename ${esc(sd.name)}`, html: '<p class="note">The ones on Main made from it keep their names.</p>', input: { value: sd.name }, go: "Rename",
          run: (n) => send({ what: "preset", action: "rename", template: sd.template, name: sd.name, new: n }, () => { go("str", `p:${sd.template}/${n}`); loadStrategies(); }) });
        break;
      case "preset-export": if (sd) send({ what: "preset", action: "export", template: sd.template, name: sd.name }); break;
      case "preset-delete":
        if (sd) openDlg({ title: `Delete the saved strategy ${esc(sd.name)}?`, html: `<p>It leaves the ${esc(sd.template)} template's list (its file moves to presets/ removed/). The ones on Main made from it keep their settings.</p>`,
          go: "Delete", danger: true, run: () => send({ what: "preset", action: "delete", template: sd.template, name: sd.name }, () => { go("str"); loadStrategies(); }) });
        break;
      case "ws-create": {
        const name = $("ws-new").value.trim();
        if (!name) { flash("✗ type a name for the new workspace", false); break; }
        openDlg({ title: `Create the workspace ${esc(name)}?`, html: "<p>The panel switches to it.</p>", go: "Create",
          run: () => send({ what: "settings", action: "new_workspace", name }, () => setTimeout(() => location.reload(), 600)) });
        break;
      }
      case "fs": {
        const size = Number(b.dataset.size);
        if (setDoc && size === setDoc.font_size) break;
        send({ what: "settings", action: "font_size", size }, () => setTimeout(() => location.reload(), 300));
        break;
      }
      case "base-ccy": {
        const ccy = b.dataset.ccy;
        if (setDoc && ccy === setDoc.base_ccy) break;
        send({ what: "settings", action: "base_ccy", ccy }, () => { loadSettings(); load(); });
        break;
      }
      case "nt-on": send({ what: "notify", action: "set", channel: b.dataset.ch, on: b.dataset.on === "true" }, () => loadSettings()); break;
      case "nt-level": send({ what: "notify", action: "set", channel: b.dataset.ch, level: b.dataset.level }, () => loadSettings()); break;
      case "nt-test": send({ what: "notify", action: "test", channel: b.dataset.ch }, () => loadSettings()); break;
      case "nt-save": {
        const values = {};
        document.querySelectorAll("#set-body [data-secret]").forEach((el) => { if (el.value.trim()) values[el.dataset.secret] = el.value.trim(); });
        if (!Object.keys(values).length) { flash("✗ nothing typed to save: type a key into its field first", false); break; }
        send({ what: "notify", action: "secrets", values }, () => loadSettings());
        break;
      }
    }
  });

  // ── fetching ──────────────────────────────────────────────────────────────
  async function getJSON(url) {
    const r = await fetch(url, { cache: "no-store", credentials: "same-origin" });
    if (r.status === 401) { location.reload(); throw new Error("signed out"); }   // to the sign-in page
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.error || `the panel answered ${r.status}`);
    return body;
  }
  async function loadDetail() {
    const key = detailKey;
    if (!key) return;
    try {
      const d = await getJSON("/api/strategy?key=" + encodeURIComponent(key));
      if (key === detailKey) { detail = d; detailErr = null; }
    } catch (e) {
      if (key === detailKey) detailErr = e.message;
    }
    if (key === detailKey && doc && route().tab === "main") drawRight();
    syncStrategyForm();
  }
  async function loadAccount() {
    const key = acctKey;
    if (!key) return;
    try {
      const d = await getJSON("/api/account?key=" + encodeURIComponent(key));
      if (key === acctKey) { acctDoc = d; acctErr = null; }
    } catch (e) {
      if (key === acctKey) { if (/not found/.test(e.message)) { acctDoc = { missing: true }; acctErr = null; } else acctErr = e.message; }
    }
    if (key === acctKey && doc && route().tab === "main") drawRight();
  }
  let timer = null;
  async function load() {
    clearTimeout(timer);
    try {
      doc = await getJSON("/api/overview"); gotAt = Date.now(); failed = null;
    } catch (e) {
      failed = navigator.onLine === false ? "offline" : (e && e.message) || "no answer";
    }
    draw();
    if (detailKey) loadDetail();
    if (acctKey) loadAccount();
    loadGateways();
    if (!document.hidden) timer = setTimeout(load, REFRESH_MS);
  }
  setInterval(() => { if (doc) { drawStrip(); drawClock(); } }, 1000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { load(); if (route().tab === "sys") loadSystem(); } });
  window.addEventListener("resize", () => { if (doc && route().tab === "pnl") drawReporting(); });
  window.addEventListener("beforeunload", (e) => {
    if (forms.size || [...gwForms.values()].some((f) => f.d && !f.d.new && gwPending(f).length)) { e.preventDefault(); e.returnValue = ""; }
  });
  applyRoute();
  load();
})();
