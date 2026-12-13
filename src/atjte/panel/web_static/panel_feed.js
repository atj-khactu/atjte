// The Overview's FAIR VALUE charts (atjte panel --web), for a strategy priced
// off the ATJ Feed gateway: shown in place of the candle chart (panel_chart.js
// marks the overlay #ch with -feed when /api/chart says doc.feed).
//
//   1. the strategy's market (mid, bid / ask) against the feed's fair value,
//      its public trades as bubbles (green: a buyer took the ask, red: a seller
//      hit the bid; area by notional), a hover box per trade;
//   2. the premium: market / fair value − 1, in bps (and in quote currency).
//
// Data: /api/feed?key=&ws=&window= (the panel server reads the feed gateway).
(function () {
  "use strict";
  const C = {
    bg: "#1a1a1a", field: "#262626", line: "#333333", border: "#555555", text: "#ededed",
    muted: "#b3b3b3", dim: "#9e9e9e", faint: "#6b6b6b", green: "#00ffc2", red: "#ff6b6b",
    amber: "#fbbf24", purple: "#c792ea", font: '"Roboto Mono", Consolas, monospace',
  };
  const WINDOWS = [[60, "1m"], [300, "5m"], [900, "15m"]];
  const cur = { window: 300, trades: localStorage.getItem("atjFeedTrades") !== "0" };
  let doc = null, timer = null, busy = false, built = false, mouse = null;

  const el = (id) => document.getElementById(id);
  const box = () => el("ch");
  const active = () => {
    const b = box();
    return b && !b.hidden && b.classList.contains("-feed") && b.classList.contains("-view-chart");
  };

  // ── numbers ───────────────────────────────────────────────────────────────
  const minus = (s) => s.replace("-", "−");
  const num = (v, d) => v == null || !isFinite(v) ? "—"
    : minus(v.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }));
  const digitsFor = (p) => p >= 1000 ? 2 : p >= 10 ? 3 : p >= 1 ? 4 : 5;
  const fmtTime = (t) => new Date(t).toTimeString().slice(0, 8);
  const money = (v) => {
    const a = Math.abs(v), sgn = v < -1e-12 ? "−" : "";
    return sgn + (a >= 100 ? a.toFixed(0) : a >= 1 ? a.toFixed(2) : a.toFixed(3));
  };

  // ── the page parts ────────────────────────────────────────────────────────
  function build() {
    if (built) return;
    built = true;
    const sel = el("chf-window");
    for (const [s, label] of WINDOWS) {
      const o = document.createElement("option");
      o.value = String(s); o.textContent = label; o.selected = s === cur.window;
      sel.appendChild(o);
    }
    sel.onchange = () => { cur.window = +sel.value; sel.blur(); poll(true); };
    const cb = el("chf-trades");
    cb.checked = cur.trades;
    cb.onchange = () => {
      cur.trades = cb.checked;
      localStorage.setItem("atjFeedTrades", cur.trades ? "1" : "0");
      draw();
    };
    for (const id of ["chf-price", "chf-prem"]) {
      const cv = el(id);
      cv.addEventListener("mousemove", (e) => {
        const r = cv.getBoundingClientRect();
        mouse = { id, x: e.clientX - r.left, y: e.clientY - r.top, cx: e.clientX, cy: e.clientY };
        tip();
      });
      cv.addEventListener("mouseleave", () => { mouse = null; tip(); });
    }
    window.addEventListener("resize", () => draw());
  }

  // ── a step-line chart on a canvas, the panel's colours, the price scale on
  //    the right with last-value tags; trade bubbles over it ────────────────
  function niceTicks(lo, hi, n) {
    const span = hi - lo, raw = span / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((k) => k * mag).find((s) => span / s <= n) || 10 * mag;
    const out = [];
    for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(+v.toFixed(10));
    return out;
  }
  function setup(canvas) {
    const dpr = window.devicePixelRatio || 1, w = canvas.clientWidth, h = canvas.clientHeight;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    ctx.font = "11px " + C.font;
    return { ctx, w, h };
  }
  function lineChart(canvas, series, opt) {
    const { zero = false, digits = 2, alt = null, bubbles = [], marks = [], hlines = [],
            keep = "", empty = "waiting for the feed…" } = opt || {};
    // a new window or strategy (keep): the kept scale and margin start again
    if (canvas._keep !== keep) { canvas._keep = keep; canvas._yr = null; canvas._padR = 0; }
    const { ctx, w, h } = setup(canvas);
    canvas._bubbles = [];
    const padL = 6, padT = 6, padB = 20, ph = h - padT - padB;
    const fmtV = (v) => minus((Math.abs(v) < 1e-9 ? 0 : v).toFixed(digits));
    const all = series.flatMap((s) => s.pts).filter((p) => p[1] != null && isFinite(p[1]));
    const t0s = all.length ? Math.min(...all.map((p) => p[0])) : 0;
    for (const m of marks) if (m.t >= t0s && isFinite(m.v)) all.push([m.t, m.v]);   // in the range
    for (const l of hlines) if (isFinite(l.v)) all.push([t0s, l.v]);
    if (all.length < 2 || ph < 20) {
      ctx.fillStyle = C.faint; ctx.fillText(empty, padL + 6, padT + 14); return;
    }
    let t0 = Infinity, t1 = -Infinity, lo = Infinity, hi = -Infinity;
    for (const [t, v] of all) { t0 = Math.min(t0, t); t1 = Math.max(t1, t); lo = Math.min(lo, v); hi = Math.max(hi, v); }
    if (zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
    const pad = (hi - lo) * 0.08 || Math.abs(hi) * 1e-4 || 1; lo -= pad; hi += pad;
    // a steady scale: keep the last one while the data fits in it and fills
    // over half of it; else take the new one, widened 15 % so it holds a while
    const kept = canvas._yr;
    if (kept && lo >= kept[0] && hi <= kept[1] && (hi - lo) >= 0.5 * (kept[1] - kept[0])) {
      lo = kept[0]; hi = kept[1];
    } else {
      const more = (hi - lo) * 0.15; lo -= more; hi += more;
      canvas._yr = [lo, hi];
    }
    const ticks = niceTicks(lo, hi, Math.max(2, Math.floor(ph / 40)));
    const lastOf = (s) => { const p = s.pts[s.pts.length - 1]; return p && p[1] != null ? p[1] : null; };
    const tagVals = series.filter((s) => s.tag && lastOf(s) != null).map(lastOf);
    ctx.font = "700 11px " + C.font;
    const label = (v) => fmtV(v) + (alt ? " " + alt(v) : "");
    const tagTexts = series.filter((s) => s.tag && lastOf(s) != null)
      .map((s) => (s.tagLabel ? s.tagLabel + " " : "") + fmtV(lastOf(s)) + (alt ? " · " + alt(lastOf(s)) : ""))
      .concat(hlines.map((l) => l.label + " " + fmtV(l.v) + (alt ? " · " + alt(l.v) : "")));
    const widest = Math.max(...ticks.map((v) => ctx.measureText(label(v)).width),
                            ...tagTexts.map((t) => ctx.measureText(t).width + 8));
    ctx.font = "11px " + C.font;
    canvas._padR = Math.max(canvas._padR || 0, 70, Math.ceil(widest) + 20);   // never narrows
    const padR = canvas._padR, pw = w - padL - padR;
    const X = (t) => padL + (t1 > t0 ? (t - t0) / (t1 - t0) : 1) * pw;
    const Y = (v) => padT + (1 - (v - lo) / (hi - lo)) * ph;
    ctx.lineWidth = 1; ctx.textBaseline = "middle"; ctx.textAlign = "left";
    for (const v of ticks) {
      const y = Math.round(Y(v)) + 0.5;
      ctx.strokeStyle = C.field; ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
      ctx.fillStyle = C.muted; ctx.fillText(fmtV(v), padL + pw + 8, y);
      if (alt) { ctx.fillStyle = C.faint; ctx.fillText(" " + alt(v), padL + pw + 8 + ctx.measureText(fmtV(v)).width, y); }
    }
    ctx.strokeStyle = C.border;
    ctx.beginPath(); ctx.moveTo(padL + pw + 0.5, padT); ctx.lineTo(padL + pw + 0.5, padT + ph);
    ctx.lineTo(padL, padT + ph + 0.5); ctx.stroke();
    ctx.fillStyle = C.muted; ctx.textAlign = "center"; ctx.textBaseline = "top";
    // time labels on round times (they slide with the data, not relabelled)
    const nx = Math.max(2, Math.min(6, Math.floor(pw / 90)));
    const step = [5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600].map((x) => x * 1000)
      .find((x) => (t1 - t0) / x <= nx) || 3600000;
    for (let t = Math.ceil(t0 / step) * step; t <= t1; t += step) {
      const x = X(t);
      if (x < padL + 28 || x > padL + pw - 28) continue;
      ctx.fillText(fmtTime(t), x, h - padB + 5);
    }
    if (zero) {
      ctx.strokeStyle = C.border; ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(padL, Y(0)); ctx.lineTo(padL + pw, Y(0)); ctx.stroke(); ctx.setLineDash([]);
    }
    ctx.save(); ctx.beginPath(); ctx.rect(padL, padT, pw, ph); ctx.clip();
    for (const s of series) {
      if (!s.pts.length) continue;
      ctx.strokeStyle = s.color; ctx.lineWidth = s.width || 1.3; ctx.setLineDash(s.dash || []);
      ctx.globalAlpha = s.alpha || 1;
      ctx.beginPath();
      let px = null, mn, mx, lastV;
      for (const [t, v] of s.pts) {
        if (v == null || !isFinite(v)) {          // a gap: end the step line here
          if (px !== null) { ctx.lineTo(px, Y(mn)); ctx.lineTo(px, Y(mx)); ctx.lineTo(px, Y(lastV)); }
          px = null;
          continue;
        }
        const x = Math.round(X(t));
        if (px === null) { ctx.moveTo(x, Y(v)); px = x; mn = mx = v; }
        else if (x !== px) { ctx.lineTo(px, Y(mn)); ctx.lineTo(px, Y(mx)); ctx.lineTo(px, Y(lastV)); ctx.lineTo(x, Y(lastV)); px = x; mn = mx = v; }
        else { mn = Math.min(mn, v); mx = Math.max(mx, v); }
        lastV = v;
      }
      if (px !== null) { ctx.lineTo(px, Y(mn)); ctx.lineTo(px, Y(mx)); ctx.lineTo(px, Y(lastV)); }
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.globalAlpha = 1;
    }
    for (const b of bubbles) {
      if (b.t < t0 || b.t > t1) continue;
      canvas._bubbles.push({ x: X(b.t), y: Y(b.v), r: b.r, info: b.info });
      ctx.beginPath(); ctx.arc(X(b.t), Y(b.v), b.r, 0, 2 * Math.PI);
      ctx.globalAlpha = 0.35; ctx.fillStyle = b.color; ctx.fill();
      ctx.globalAlpha = 0.9; ctx.strokeStyle = b.color; ctx.lineWidth = 1; ctx.stroke();
      ctx.globalAlpha = 1;
    }
    // the current levels, flat across the plot
    for (const l of hlines) {
      const y = Math.round(Y(l.v)) + 0.5;
      ctx.strokeStyle = l.color; ctx.globalAlpha = 0.8; ctx.lineWidth = 1; ctx.setLineDash(l.dash || []);
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
      ctx.setLineDash([]); ctx.globalAlpha = 1;
    }
    // our own fills: ▲ under a buy's price, ▼ over a sell's (the tip at the price)
    for (const m of marks) {
      if (m.t < t0 || m.t > t1) continue;
      const x = X(m.t), y = Y(m.v), up = m.side === "buy", s = 7, dy = up ? 1 : -1;
      canvas._bubbles.push({ x, y: y + dy * s, r: s + 2, info: m.info });
      ctx.beginPath();
      ctx.moveTo(x, y);
      ctx.lineTo(x - s, y + dy * s * 1.6);
      ctx.lineTo(x + s, y + dy * s * 1.6);
      ctx.closePath();
      ctx.fillStyle = up ? C.green : C.red; ctx.fill();
      ctx.strokeStyle = C.bg; ctx.lineWidth = 1; ctx.stroke();
    }
    ctx.restore();
    const used = [];
    const tagged = series.map((s) => [s, s.tag ? lastOf(s) : null, false])
      .concat(hlines.map((l) => [{ color: l.color, tagLabel: l.label }, l.v, true]));
    for (const [s, v, flat] of tagged) {
      if (v == null) continue;
      const yLine = Math.round(Math.min(padT + ph, Math.max(padT, Y(v)))) + 0.5;
      let y = yLine;
      for (const u of used.sort((a, b) => a - b)) if (Math.abs(y - u) < 17) y = u + (y >= u ? 17 : -17);
      used.push(y);
      if (!flat) {                      // a level line is drawn already
        ctx.strokeStyle = s.color; ctx.setLineDash([1, 3]); ctx.lineWidth = 1;
        ctx.globalAlpha = s.alpha || 1;
        ctx.beginPath(); ctx.moveTo(padL, yLine); ctx.lineTo(padL + pw, yLine); ctx.stroke(); ctx.setLineDash([]);
        ctx.globalAlpha = 1;
      }
      ctx.font = "700 11px " + C.font;
      const text = (s.tagLabel ? s.tagLabel + " " : "") + fmtV(v) + (alt ? " · " + alt(v) : ""),
        tw = ctx.measureText(text).width;
      ctx.fillStyle = s.color; ctx.fillRect(padL + pw + 1, y - 8, tw + 12, 16);
      ctx.fillStyle = C.bg; ctx.textAlign = "left"; ctx.textBaseline = "middle";
      ctx.fillText(text, padL + pw + 7, y + 0.5);
      ctx.font = "11px " + C.font;
    }
  }

  // ── draw what the feed sent ───────────────────────────────────────────────
  function draw() {
    if (!active() || !built) return;
    const d = doc, st = el("chf-status");
    if (!d || d.error || !d.t) {
      st.textContent = d && d.error ? d.error : "loading…";
      st.className = d && d.error ? "err" : "";
      lineChart(el("chf-price"), [], {}); lineChart(el("chf-prem"), [], {});
      el("chf-legend").innerHTML = ""; el("chf-legend2").innerHTML = "";
      return;
    }
    const q = d.quote || "", V = d.venue, sym = d.symbol;
    const rows = [];
    for (let i = 0; i < d.t.length; i++) {
      const b = d.bid[i], a = d.ask[i], f = d.fair[i];
      if (b && a && f) rows.push({ t: d.t[i], f, b, a, m: (a + b) / 2 });
    }
    const last = rows[rows.length - 1];
    const pd = digitsFor(last ? last.m : 1000);
    const t0 = rows.length ? rows[0].t : Infinity;
    const shown = cur.trades ? d.trades.filter((x) => x[0] >= t0) : [];
    const bubbles = shown.map(([t, px, sz, side]) => ({
      t, v: px, color: side === "buy" ? C.green : C.red,
      // area by notional: 1k ≈ 6 px radius, 10k ≈ 12 px, 100k+ = 32 px (the cap)
      r: Math.min(32, 3 + 2.8 * Math.sqrt(px * sz / 1000)),
      info: { t, px, sz, side } }));
    const i = (c) => '<i style="background:' + c + '"></i>';
    const ring = (c) => '<i class="bub" style="border-color:' + c + '"></i>';
    el("chf-legend").innerHTML =
      "<span>" + i(C.purple) + "fair value (ATJ Feed " + (d.fair_symbol || "") + ")</span>" +
      "<span>" + i(C.amber) + V + " " + sym + " mid</span><span>" + i(C.faint) + "bid / ask</span>" +
      '<span><i class="dash" style="border-color:' + C.green + '"></i>our bid</span>' +
      '<span><i class="dash" style="border-color:' + C.red + '"></i>our ask</span>' +
      '<span class="faint">dashed: entry · dotted: exit</span>' +
      '<span><b style="color:' + C.green + '">▲</b> we bought</span><span><b style="color:' + C.red + '">▼</b> we sold</span>' +
      (cur.trades ? "<span>" + ring(C.green) + "buy taker</span><span>" + ring(C.red) + "sell taker</span>" +
        '<span class="faint">' + (shown.length ? shown.length + " trades" : "no trades in the window") + "</span>" : "");
    // the bot's own orders: entry dashed, exit dotted; a gap while it quotes nothing
    const L = d.levels || { t: [] }, lv = [], lvBps = [];
    const t0lv = rows.length ? rows[0].t : 0;
    for (const [side, color, name] of [["buy", C.green, "bid"], ["sell", C.red, "ask"]]) {
      for (const [purpose, dash] of [["entry", [5, 3]], ["exit", [1.5, 2.5]]]) {
        const pts = L.t.map((t, i) => [t, L[side + "_purpose"][i] === purpose ? L[side][i] : null])
          .filter((p) => p[0] >= t0lv);
        if (pts.some((p) => p[1] != null)) {
          lv.push({ color, dash, width: 1, alpha: 0.55, pts, tag: true, tagLabel: name + " " + purpose });
        }
      }
    }
    // the premium chart: each order's CURRENT level, flat: its band from the
    // fair value (the bot's own setting), on the side and purpose it quotes now
    const hl = [], B = L.bands, n = L.t.length;
    if (B && n) {
      for (const [side, color, name, sign] of [["buy", C.green, "bid", -1], ["sell", C.red, "ask", 1]]) {
        const purpose = L[side + "_purpose"][n - 1];
        if (!purpose || L[side][n - 1] == null) continue;
        hl.push({ v: sign * (purpose === "exit" ? B.exit : B.entry), color, label: name + " " + purpose,
                  dash: purpose === "exit" ? [1.5, 2.5] : [5, 3] });
        lvBps.push(1);
      }
    }
    // our fills: the fair value 1 s after each (the last sample at or before t + 1 s)
    const fairAfter = (t) => {
      let lo = 0, hi = rows.length - 1, at = -1;
      while (lo <= hi) { const m = (lo + hi) >> 1; if (rows[m].t <= t) { at = m; lo = m + 1; } else hi = m - 1; }
      return at >= 0 ? rows[at].f : null;
    };
    const own = (d.fills || []).map(([t, side, px, sz, fee, liq, fair1]) => {
      // the server's, from the full history (fixed); the page's own only as a fallback
      const f1 = fair1 != null ? fair1 : fairAfter(t + 1000);
      // markout: how far the fill is on our side of the fair value 1 s later
      const markout = f1 ? (side === "buy" ? (f1 / px - 1) : (px / f1 - 1)) * 1e4 : null;
      return { t, side, px, f1, info: { own: true, t, px, sz, side, fee, liq, markout } };
    });
    const priceMarks = own.map((o) => ({ t: o.t, v: o.px, side: o.side, info: o.info }));
    const premMarks = own.filter((o) => o.f1).map((o) => ({
      t: o.t + 1000, v: (o.px / o.f1 - 1) * 1e4, side: o.side, info: o.info }));
    const drawPrice = () => lineChart(el("chf-price"), [
      { color: C.faint, pts: rows.map((r) => [r.t, r.b]), width: 1 },
      { color: C.faint, pts: rows.map((r) => [r.t, r.a]), width: 1 },
      { color: C.amber, pts: rows.map((r) => [r.t, r.m]), width: 1.4, tag: true },
      { color: C.purple, pts: rows.map((r) => [r.t, r.f]), width: 1.6, tag: true },   // atj.css --s5
      ...lv,
    ], { digits: pd, bubbles, marks: priceMarks, keep: d.symbol + "|" + d.window });
    drawPrice();
    const perBp = last ? last.f / 1e4 : 0;
    el("chf-legend2").innerHTML = "<span>" + i(C.amber) + "mid</span><span>" + i(C.faint) + "bid, ask</span>" +
      (lvBps.length ? '<span><i class="dash" style="border-color:' + C.green + '"></i>our bid</span>' +
        '<span><i class="dash" style="border-color:' + C.red + '"></i>our ask</span>' : "") +
      (premMarks.length ? '<span class="faint">▲▼ our fills, priced against the fair value 1 s later</span>' : "") +
      '<span class="faint">1 bp ≈ ' + money(perBp) + " " + q + " at " + num(last ? last.f : null, pd) + "</span>";
    const drawPrem = () => lineChart(el("chf-prem"), [
      { color: C.faint, pts: rows.map((r) => [r.t, (r.b / r.f - 1) * 1e4]), width: 1 },
      { color: C.faint, pts: rows.map((r) => [r.t, (r.a / r.f - 1) * 1e4]), width: 1 },
      { color: C.amber, pts: rows.map((r) => [r.t, (r.m / r.f - 1) * 1e4]), width: 1.4, tag: true },
    ], { zero: true, alt: (v) => money(v * perBp), marks: premMarks, hlines: hl,
         keep: d.symbol + "|" + d.window });
    drawPrem();
    // the two plots end at the same x: both take the wider price scale
    const cp = el("chf-price"), cq = el("chf-prem");
    const padR = Math.max(cp._padR || 0, cq._padR || 0);
    if ((cp._padR || 0) < padR) { cp._padR = padR; drawPrice(); }
    if ((cq._padR || 0) < padR) { cq._padR = padR; drawPrem(); }
    const bot = !L.running ? "bot stopped: no levels"
      : !L.quoting ? "bot not quoting: " + (L.message || "no reason given") : "";
    st.className = bot ? "err" : "";
    st.title = bot;
    st.textContent = (bot ? bot + " · " : "") + "ATJ Feed :" + d.port + (d.n_used ? " · " + d.n_used + " markets" : "") +
      (last ? " · premium " + minus(((last.m / last.f - 1) * 1e4).toFixed(2)) + " bps" : "");
    tip();
  }

  // the hover box over a trade bubble (the smallest when they overlap)
  function tip() {
    const t = el("chf-tip"), cv = el(mouse ? mouse.id : "chf-price");
    const hit = mouse && active() && (cv._bubbles || [])
      .filter((b) => Math.hypot(b.x - mouse.x, b.y - mouse.y) <= Math.max(b.r, 4))
      .sort((a, b) => a.r - b.r)[0];
    if (!hit) { t.hidden = true; return; }
    const x = hit.info, buy = x.side === "buy", d = doc || {}, unit = (d.symbol || "").split("/")[0];
    const q = d.quote || "", pd = digitsFor(x.px), szd = x.sz >= 100 ? 2 : x.sz >= 1 ? 4 : 6;
    if (x.own) {                                 // one of our fills
      const mo = x.markout;
      t.innerHTML = '<b style="color:' + (buy ? C.green : C.red) + '">' + (buy ? "▲ we bought" : "▼ we sold") +
        '</b> <span style="color:' + C.dim + '">' + d.venue + " " + d.symbol + (x.liq ? " · " + x.liq : "") + "</span><br>" +
        '<span class="k">time</span>' + fmtTime(x.t) + "." + String(x.t % 1000).padStart(3, "0") + "<br>" +
        '<span class="k">price</span>' + num(x.px, pd) + " " + q + "<br>" +
        '<span class="k">size</span>' + num(x.sz, szd) + " " + unit + "<br>" +
        '<span class="k">fee</span>' + (x.fee == null ? "—" : num(x.fee, 3) + " USD") + "<br>" +
        '<span class="k">vs fair +1s</span>' + (mo == null ? "—" : '<span style="color:' + (mo >= 0 ? C.green : C.red) + '">' +
          (mo >= 0 ? "+" : "−") + Math.abs(mo).toFixed(2) + " bps</span> (in our favour when +)");
    } else
    t.innerHTML = '<b style="color:' + (buy ? C.green : C.red) + '">' + (buy ? "buy taker" : "sell taker") +
      '</b> <span style="color:' + C.dim + '">' + d.venue + " " + d.symbol + "</span><br>" +
      '<span class="k">time</span>' + fmtTime(x.t) + "." + String(x.t % 1000).padStart(3, "0") + "<br>" +
      '<span class="k">price</span>' + num(x.px, pd) + " " + q + "<br>" +
      '<span class="k">size</span>' + num(x.sz, szd) + " " + unit + "<br>" +
      '<span class="k">notional</span>' + num(x.px * x.sz, x.px * x.sz >= 100 ? 0 : 2) + " " + q;
    t.hidden = false;
    const w = t.offsetWidth, h = t.offsetHeight;
    t.style.left = Math.min(innerWidth - w - 8, mouse.cx + 14) + "px";
    t.style.top = (mouse.cy + 14 + h > innerHeight ? mouse.cy - h - 10 : mouse.cy + 14) + "px";
  }

  // ── polling: once a second while shown ────────────────────────────────────
  async function poll(now) {
    clearTimeout(timer);
    timer = setTimeout(poll, 1000);
    if (!active() || busy) return;
    build();
    const b = box(), want = { key: b.dataset.key || "", ws: b.dataset.ws || "", window: String(cur.window) };
    if (!want.key) return;
    if (now) { doc = null; draw(); }
    busy = true;
    try {
      const r = await fetch("api/feed?" + new URLSearchParams(want), { cache: "no-store" });
      if (r.status === 401) { location.href = "auth/login"; return; }
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || "HTTP " + r.status);
      if ((box().dataset.key || "") === want.key) doc = d;
    } catch (e) {
      doc = { error: "fair value: " + e.message };
    } finally {
      busy = false;
    }
    draw();
  }
  // a strategy change: forget the last one's data at once
  new MutationObserver(() => { doc = null; poll(true); })
    .observe(document.documentElement, { subtree: true, attributes: true, attributeFilter: ["data-key"] });
  poll();
})();
