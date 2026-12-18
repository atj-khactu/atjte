// The read-only phone page (/mobile): Main's strategies by gateway and its accounts, from
// /api/overview every REFRESH_MS (paused while the page is hidden). No action token: it reads only.
(() => {
  "use strict";
  const REFRESH_MS = 5000;
  const LIVE_S = 15;                        // older than this: the strip says so, amber
  let doc = null, gotAt = 0, failed = null, timer = null;

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const fmt = (v, nd = 2) => v == null ? "—" : Number(v).toLocaleString("en-US",
    { minimumFractionDigits: nd, maximumFractionDigits: nd }).replace("-", "−");
  const signed = (v, nd = 2) => v == null ? '<span class="dim">—</span>'
    : `<span class="${v >= 0 ? "pos" : "neg"}">${v >= 0 ? "+" : ""}${fmt(v, nd)}</span>`;
  const age = (s) => s == null ? "—" : s < 90 ? `${Math.round(s)}s`
    : s < 5400 ? `${Math.round(s / 60)} min` : s < 172800 ? `${(s / 3600).toFixed(1)} h`
    : `${(s / 86400).toFixed(1)} d`;
  const D = (s) => `<span class="dim">${s}</span>`;           // s: html

  // the live dot, the accounts' NAV and uPnL in the base currency, today's PnL per currency
  function drawStrip() {
    const since = gotAt ? (Date.now() - gotAt) / 1000 : null;
    const dot = failed ? '<span class="neg">●</span>' : since != null && since > LIVE_S
      ? '<span class="warn">●</span>' : '<span class="pos">●</span>';
    if (!doc) {
      $("strip").innerHTML = failed ? `${dot} <span class="err">${esc(failed)}</span>` : D("reading the workspace…");
      return;
    }
    const b = doc.base || { ccy: "USD", nav: null, upnl: null };
    const today = (doc.totals || []).filter((t) => t.today != null);
    let h = `<span>${dot} ${D("equity")} <b>${fmt(b.nav)}</b> ${D(esc(b.ccy))}</span>`
      + `<span>${D("uPnL")} ${signed(b.upnl)}</span>`
      + `<span>${D("today")} ${today.length ? today.map((t) => `${signed(t.today)} ${D(esc(t.ccy))}`).join("  ") : signed(null)}</span>`;
    if (failed) h += `<span class="err">✕ ${esc(failed)} · read ${age(since)} ago</span>`;
    else if (since > LIVE_S) h += `<span class="warn">read ${age(since)} ago</span>`;
    $("strip").innerHTML = h;
  }

  // the gateway groups, as Main orders them: by name, Unassigned last
  function groups() {
    const m = new Map();
    for (const s of doc.strategies) {
      const g = s.assigned ? s.gateway || "" : "";
      if (!m.has(g)) m.set(g, []);
      m.get(g).push(s);
    }
    const lc = (s) => s.toLowerCase();
    return [...m.keys()].sort((a, b) => (a === "") - (b === "") || (lc(a) < lc(b) ? -1 : lc(a) > lc(b) ? 1 : 0))
      .map((n) => [n, m.get(n)]);
  }
  const statusText = (s) => !s.running ? D('○<span class="sw"> STOPPED</span>')
    : s.quoting === false ? '<span class="warn">●<span class="sw"> NOT QUOTING</span></span>'
    : '<span class="pos">●<span class="sw"> RUNNING</span></span>';

  function drawStrategies() {
    const gws = new Map(doc.gateways.map((g) => [g.name, g]));
    let h = '<table class="st"><thead><tr><th>STRATEGY</th><th><span class="sw">STATUS</span></th>'
      + '<th class="o1">MODE</th><th class="r">TODAY</th></tr></thead><tbody>';
    for (const [name, rows] of groups()) {
      const g = gws.get(name);
      const st = g ? (g.running ? '<span class="pos">●<span class="sw"> RUNNING</span></span>'
        : D('○<span class="sw"> STOPPED</span>')) : "";
      h += `<tr class="grp"><td class="nm"><span class="${name ? "pos" : "warn"}">${esc(name || "Unassigned")}</span>`
        + `<span class="n">  ${rows.length}</span></td><td>${st}</td><td class="o1"></td><td></td></tr>`;
      for (const s of rows) {
        const mode = s.live ? '<span class="pos">LIVE</span>' : '<span class="warn">DRY</span>';
        h += `<tr class="row${s.running ? "" : " off"}"><td class="nm">${esc(s.label)}</td><td>${statusText(s)}</td>`
          + `<td class="o1">${mode}</td><td class="r">${signed(s.today)} <span class="ccy">${esc(s.ccy || "")}</span></td></tr>`;
      }
    }
    if (!doc.strategies.length) h += `<tr><td colspan="4">${D("no strategies in this workspace")}</td></tr>`;
    $("strat").innerHTML = h + "</tbody></table>";
  }

  // one line per account: its NAV in the base currency; a rule; the total
  function drawAccounts() {
    const b = doc.base || { ccy: "USD", nav: null, missing: [], unpriced: [] };
    const nav = (v, approx) => `<span class="eq"><b>${approx ? "≈ " : ""}${fmt(v)}</b> ${D(esc(b.ccy))}</span>`;
    let h = "", any = false;
    for (const a of doc.accounts) {
      if (a.total) continue;
      any = true;
      const warn = a.stale || a.errors.length;
      h += `<div class="acct"><span class="nm"><span class="${warn ? "warn" : "pos"}">●</span> <b>${esc(a.name)}</b></span>`
        + `${nav(a.nav_base, a.unpriced.length)}</div>`;
    }
    if (!any) h += `<div class="acct">${D("no running gateway publishes an account")}</div>`;
    else h += `<hr><div class="acct tot"><span class="nm">Total${(b.missing || []).length ? D(" (partial)") : ""}</span>`
      + `${nav(b.nav, (b.unpriced || []).length)}</div>`;
    $("acct").innerHTML = h;
  }

  async function load() {
    clearTimeout(timer);
    try {
      const r = await fetch("/api/overview", { cache: "no-store", credentials: "same-origin" });
      if (r.status === 401) { location.reload(); return; }        // signed out: the sign-in page
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      doc = await r.json(); gotAt = Date.now(); failed = null;
    } catch (e) {
      failed = navigator.onLine === false ? "offline" : (e && e.message) || "no answer";
    }
    drawStrip();
    if (doc) { drawStrategies(); drawAccounts(); }
    if (!document.hidden) timer = setTimeout(load, REFRESH_MS);
  }
  setInterval(drawStrip, 1000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
  load();
})();
