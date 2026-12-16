// The Overview's ORDER BOOK and TIME & SALES (atjte panel --web), beside the fair value
// charts of a strategy priced off the ATJ Feed (panel_feed.js): the venue's
// book for the strategy's market, best prices next to the spread, with the
// strategy's own resting orders marked (filled green rows, "◂ bid" / "◂ ask").
// Time & sales: the venue's latest public trades, the price coloured by the
// taker's side (green: a buyer lifted the ask, red: a seller hit the bid), the
// strategy's own fills marked like its orders. Only the open tab is read.
// Data: /api/book?key=&ws=&what=book|trades (the panel server reads it
// through the gateway).
(function () {
  "use strict";
  const el = (id) => document.getElementById(id);
  const box = () => el("ch");
  const active = () => {
    const b = box();
    return b && !b.hidden && b.classList.contains("-feed") && b.classList.contains("-view-chart");
  };
  const ROW_PX = 16;                      // a ladder row's height (the CSS line-height)
  // levels a side: as many as the pane holds, the spread line in its middle
  function depth() {
    const pane = el("chf-book"), tbl = el("chb-table");
    if (!pane || !tbl) return 12;
    const used = el("chb-head").offsetHeight + el("chb-status").offsetHeight
      + (tbl.tHead ? tbl.tHead.offsetHeight : 18) + 24 /* the spread line */ + 20 /* padding */;
    return Math.max(3, Math.min(25, Math.floor((pane.clientHeight - used) / ROW_PX / 2)));
  }
  let timer = null, busy = false, doc = null;
  let tab = (localStorage.getItem("atj.marketTab") === "trades") ? "trades" : "book";
  let seen = new Set();                   // trade rows already drawn (the new ones flash)

  function setTab(t) {
    if (t === tab) return;
    tab = t;
    localStorage.setItem("atj.marketTab", t);
    showTab();
    doc = null; seen = new Set();
    poll(true);
  }
  function showTab() {
    const tabs = el("chb-tabs");
    if (!tabs) return;
    for (const b of tabs.querySelectorAll("[data-tab]")) b.classList.toggle("on", b.dataset.tab === tab);
    el("chb-table").hidden = tab !== "book";
    el("chs-wrap").hidden = tab !== "trades";
    if (!tabs.dataset.wired) {
      tabs.dataset.wired = "1";
      tabs.addEventListener("click", (e) => {
        const b = e.target.closest("[data-tab]");
        if (b) setTab(b.dataset.tab);
      });
    }
  }

  const minus = (s) => s.replace("-", "−");
  const fmt = (x, d) => (x == null || !isFinite(x)) ? "—"
    : minus(x.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }));
  const decimals = (xs) => {
    let d = 0;
    for (const x of xs) {
      const s = String(x), i = s.indexOf(".");
      if (i >= 0) d = Math.max(d, s.length - i - 1);
    }
    return Math.min(d, 8);
  };
  // a strategy type that asks for it (its manifest's panel.book_sizes "k": a
  // USDC/EUR maker) reads its sizes in thousands, one decimal: 9.5k, 374.7k;
  // a size under 50 reads <0.1k. Every other keeps its decimals.
  const fmtK = (x) => (x == null || !isFinite(x)) ? "—"
    : x < 50 ? "<0.1k" : fmt(x / 1000, 1) + "k";
  const sizeFmt = (d, sd) => (d && d.panel && d.panel.book_sizes === "k") ? fmtK
    : (x) => fmt(x, sd);
  const same = (a, b) => Math.abs(a - b) <= Math.max(1e-9, Math.abs(a) * 1e-12);

  // the levels a side, our orders merged in: a level of ours the book does not
  // show (beyond its depth, or the book a moment behind) is added as a row
  function levels(book, ours, side, n) {
    const rows = book.map(([p, q]) => ({ p, q, ours: [] }));
    for (const o of ours) {
      if (o.side !== (side === "bids" ? "buy" : "sell")) continue;
      let r = rows.find((x) => same(x.p, o.price));
      if (!r) { r = { p: o.price, q: o.size || 0, ours: [], only: true }; rows.push(r); }
      r.ours.push(o);
    }
    rows.sort((a, b) => side === "bids" ? b.p - a.p : a.p - b.p);
    // keep the best DEPTH, and every row of ours
    return rows.filter((r, i) => i < n || r.ours.length);
  }

  // the row's fill says "ours": the tag names its side (the tooltip has the
  // rest: key, size, price)
  function tag(r) {
    if (!r.ours.length) return "";
    // the account's other orders read the same, in amber (tr.acct)
    return [...new Set(r.ours.map((o) => o.side === "buy" ? "bid" : "ask"))].join(", ");
  }

  function rowHtml(r, pd, sz, maxCum, side) {
    const w = maxCum > 0 ? Math.min(100, 100 * r.cum / maxCum) : 0;
    const bar = side === "asks" ? "rgba(255,107,107,0.13)" : "rgba(0,255,194,0.10)";
    const bg = r.ours.length ? "" : ` style="background:linear-gradient(to left, ${bar} ${w}%, transparent ${w}%)"`;
    const t = tag(r);
    const title = r.ours.length
      ? ` title="${r.ours.map((o) => `${o.acct ? "account (not this bot) " + o.side : o.key || o.side} ${sz(o.size)} @ ${fmt(o.price, pd)}`).join("; ")}`
        + (r.only ? " (not in the book read)" : "") + `"` : "";
    const cls = !r.ours.length ? "" : r.ours.some((o) => !o.acct) ? "ours" : "acct";
    return `<tr class="${cls}"${title}${bg}><td class="px">${fmt(r.p, pd)}</td>`
      + `<td>${sz(r.q)}</td><td class="cum">${sz(r.cum)}</td>`
      + `<td class="tag">${t ? "◂ " + t : ""}</td></tr>`;
  }

  const hms = (ms) => {
    const d = new Date(ms);
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getUTCHours())}:${p(d.getUTCMinutes())}:${p(d.getUTCSeconds())}`;
  };

  // our fill: a print at its price and size within 2 s (the venue's public
  // trade has its own id: matched by price, size and time)
  function ourFill(t, ours, used) {
    for (let i = 0; i < ours.length; i++) {
      if (used.has(i)) continue;
      const o = ours[i];
      if (same(o.price, t[1]) && Math.abs(o.amount - t[2]) <= 1e-9 && Math.abs(o.t - t[0]) <= 2000) {
        used.add(i);
        return o;
      }
    }
    return null;
  }

  function drawTrades() {
    const st = el("chb-status"), body = el("chs-rows");
    if (!doc) { st.textContent = "loading…"; st.className = ""; body.innerHTML = ""; return; }
    for (const u of document.querySelectorAll(".chb-unit")) u.textContent = doc.unit ? "Size " + doc.unit : "Size";
    const tr = doc.trades || [], ours = doc.ours || [], used = new Set();
    const pd = decimals(tr.map((t) => t[1])), sd = Math.max(4, Math.min(8, decimals(tr.map((t) => t[2]))));
    const sz = sizeFmt(doc, sd);
    const keyOf = (t) => t.join("|");
    const fresh = seen.size > 0;
    const html = tr.map((t) => {
      const o = ourFill(t, ours, used), k = keyOf(t);
      const cls = [t[3] || "", o ? "ours" : "", fresh && !seen.has(k) ? "new" : ""].join(" ").trim();
      const tagTxt = o ? `◂ ${o.side === "buy" ? "bought" : "sold"}` : "";
      const tip = o ? ` title="we ${o.side === "buy" ? "bought" : "sold"} ${sz(o.amount)} @ ${fmt(o.price, pd)}${o.role ? " (" + o.role + ")" : ""}"` : "";
      return `<tr class="${cls}"${tip}><td class="l">${hms(t[0])}</td><td class="px">${fmt(t[1], pd)}</td>`
        + `<td>${sz(t[2])}</td><td class="tag">${tagTxt}</td></tr>`;
    }).join("");
    body.innerHTML = html || `<tr><td colspan="4" class="l">no trades yet</td></tr>`;
    seen = new Set(tr.map(keyOf));
    const age = doc.t ? Math.max(0, Date.now() / 1000 - doc.t) : null;
    if (doc.error) {
      st.textContent = "trades: " + doc.error; st.className = "err";
    } else {
      st.textContent = `${doc.exchange || ""} ${doc.symbol || ""} · last ${tr.length} trades · ${used.size} of ours`
        + (age != null && age > 5 ? ` · ${age.toFixed(0)}s old` : "");
      st.className = age != null && age > 5 ? "err" : "";
    }
  }

  function draw() {
    const st = el("chb-status");
    if (!st) return;
    showTab();
    if (tab === "trades") { drawTrades(); return; }
    const asksEl = el("chb-asks"), bidsEl = el("chb-bids"), midEl = el("chb-mid");
    if (!doc) { st.textContent = "loading…"; st.className = ""; return; }
    for (const u of document.querySelectorAll(".chb-unit")) u.textContent = doc.unit ? "Size " + doc.unit : "Size";
    const mine = doc.ours || [];
    // the account's other open orders (another program's): marked apart
    const acct = (doc.account || []).map((o) => ({ ...o, acct: true }));
    const ours = mine.concat(acct);
    const n = depth();
    const bids = levels(doc.bids || [], ours, "bids", n), asks = levels(doc.asks || [], ours, "asks", n);
    const pd = decimals([...bids, ...asks].map((r) => r.p));
    const sd = Math.max(4, Math.min(8, decimals([...bids, ...asks].map((r) => r.q))));
    const sz = sizeFmt(doc, sd);
    let c = 0; for (const r of bids) { c += r.q; r.cum = c; }
    c = 0; for (const r of asks) { c += r.q; r.cum = c; }
    const maxCum = Math.max(bids.length ? bids[bids.length - 1].cum : 0, asks.length ? asks[asks.length - 1].cum : 0);
    // asks: best at the bottom, next to the spread
    asksEl.innerHTML = asks.slice().reverse().map((r) => rowHtml(r, pd, sz, maxCum, "asks")).join("");
    bidsEl.innerHTML = bids.map((r) => rowHtml(r, pd, sz, maxCum, "bids")).join("");
    const bb = (doc.bids || [])[0], ba = (doc.asks || [])[0];
    if (bb && ba) {
      const mid = (bb[0] + ba[0]) / 2, spr = ba[0] - bb[0];
      midEl.innerHTML = `<tr><td colspan="4">spread ${fmt(spr, pd)} · ${fmt(1e4 * spr / mid, 2)} bps · mid ${fmt(mid, pd)}</td></tr>`;
    } else {
      midEl.innerHTML = `<tr><td colspan="4">—</td></tr>`;
    }
    const age = doc.t ? Math.max(0, Date.now() / 1000 - doc.t) : null;
    if (doc.error) {
      st.textContent = "book: " + doc.error; st.className = "err";
    } else {
      st.textContent = `${doc.exchange || ""} ${doc.symbol || ""} · ${mine.length} order${mine.length === 1 ? "" : "s"} of ours`
        + (acct.length ? ` · ${acct.length} other${acct.length === 1 ? "" : "s"} on the account` : "")
        + (age != null && age > 5 ? ` · ${age.toFixed(0)}s old` : "");
      st.className = age != null && age > 5 ? "err" : "";
    }
  }

  async function poll(now) {
    clearTimeout(timer);
    timer = setTimeout(poll, 1000);
    if (!active() || busy) return;
    const b = box(), want = { key: b.dataset.key || "", ws: b.dataset.ws || "", what: tab };
    if (!want.key) return;
    if (now) { doc = null; draw(); }
    busy = true;
    try {
      const r = await fetch("api/book?" + new URLSearchParams(want), { cache: "no-store" });
      if (r.status === 401) { location.href = "auth/login"; return; }
      const txt = await r.text();
      let d;
      try { d = JSON.parse(txt); } catch (_) {
        throw new Error(r.status === 404 ? "the panel server has no order book yet: restart the panel"
          : "HTTP " + r.status);
      }
      if (!r.ok) throw new Error(d.error || "HTTP " + r.status);
      if ((box().dataset.key || "") === want.key && want.what === tab) doc = d;
    } catch (e) {
      doc = { bids: [], asks: [], trades: [], ours: [], error: e.message };
    } finally {
      busy = false;
    }
    draw();
  }
  // a strategy change: forget the last one's data at once (a write of the
  // same key is not one)
  new MutationObserver((recs) => {
    if (!recs.some((r) => r.oldValue !== r.target.getAttribute("data-key"))) return;
    doc = null; poll(true);
  }).observe(document.documentElement,
             { subtree: true, attributes: true, attributeOldValue: true, attributeFilter: ["data-key"] });
  poll();
})();
