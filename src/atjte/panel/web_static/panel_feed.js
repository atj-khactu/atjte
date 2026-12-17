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
    amber: "#fbbf24", purple: "#c792ea", blue: "#7aa2f7", font: '"Roboto Mono", Consolas, monospace',
  };
  // the RANGE shown and the TIMEFRAME (the last sample of each bar; 0 = every
  // sample). Past 15 min the gateway keeps one sample a minute: 1m only.
  const WINDOWS = [[60, "1m"], [300, "5m"], [900, "15m"], [3600, "1h"], [7200, "2h"], [21600, "6h"], [43200, "12h"], [86400, "24h"]];
  const TFS = [[0, "raw"], [1, "1s"], [5, "5s"], [15, "15s"], [60, "1m"]];
  const FINE_S = 900;
  const stored = (k, def, ok) => {
    const raw = localStorage.getItem(k), v = +raw;
    return raw !== null && ok.some((o) => o[0] === v) ? v : def;
  };
  const cur = { window: stored("atjFeedRange", 300, WINDOWS), tf: stored("atjFeedTf", 0, TFS),
                trades: localStorage.getItem("atjFeedTrades") !== "0" };
  const tfOf = () => cur.window > FINE_S ? Math.max(cur.tf, 60) : cur.tf;
  let doc = null, timer = null, busy = false, built = false, mouse = null;
  // the spinner over the chart while a new strategy's data loads: on while
  // any of the scripts (this one, panel_chart.js / panel_feed.js) waits
  const spinning = window.atjChartBusy || (window.atjChartBusy = new Set());
  function spin(who, on) {
    if (on) spinning.add(who); else spinning.delete(who);
    const s = document.getElementById("ch-spin");
    if (s) s.hidden = !spinning.size;
  }
  // zoom / pan, the two charts together: null = the whole range; else the
  // span shown (ms) and its right edge, or live: the right edge follows the
  // newest data. ext: the data's own [first, last] time, set by draw()
  let view = null, ext = null, drag = null, frame = 0;
  const redraw = () => { if (!frame) frame = requestAnimationFrame(() => { frame = 0; draw(); }); };
  function setView(a, b) {
    if (!ext) return;
    const full = ext[1] - ext[0], span = Math.max(10000, Math.min(full, b - a));
    if (span >= full) { view = null; redraw(); return; }
    let t1 = Math.min(ext[1], Math.max(ext[0] + span, a + span));
    if (b - a === span) t1 = Math.min(ext[1], Math.max(ext[0] + span, b));
    view = { span, t1, live: t1 >= ext[1] - span * 0.005 };
    redraw();
  }
  const viewRange = () => view && ext
    ? (view.live ? [ext[1] - view.span, ext[1]] : [view.t1 - view.span, view.t1]) : null;

  const el = (id) => document.getElementById(id);
  const esc = (x) => String(x).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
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
    const sel = el("chf-window"), tfSel = el("chf-tf");
    for (const [s, label] of WINDOWS) {
      const o = document.createElement("option");
      o.value = String(s); o.textContent = label; o.selected = s === cur.window;
      sel.appendChild(o);
    }
    for (const [s, label] of TFS) {
      const o = document.createElement("option");
      o.value = String(s); o.textContent = label;
      tfSel.appendChild(o);
    }
    const syncTf = () => {
      for (const o of tfSel.options) o.disabled = cur.window > FINE_S && +o.value < 60;
      tfSel.value = String(tfOf());
    };
    syncTf();
    sel.onchange = () => {
      cur.window = +sel.value; localStorage.setItem("atjFeedRange", String(cur.window));
      view = null; syncTf(); sel.blur(); poll(true);
    };
    tfSel.onchange = () => {
      cur.tf = +tfSel.value; localStorage.setItem("atjFeedTf", String(cur.tf));
      tfSel.blur(); poll(true);
    };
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
      // the wheel zooms the time axis around the cursor; a drag pans;
      // a double-click shows the whole range again
      cv.addEventListener("wheel", (e) => {
        const g = cv._geo, r = viewRange() || ext;
        if (!g || !r) return;
        e.preventDefault();
        const x = e.clientX - cv.getBoundingClientRect().left;
        const f = Math.min(1, Math.max(0, (x - g.padL) / g.pw));
        const k = Math.pow(1.0015, e.deltaY), at = r[0] + f * (r[1] - r[0]);
        const span = (r[1] - r[0]) * k;
        setView(at - f * span, at - f * span + span);
      }, { passive: false });
      const onAxis = (e) => cv._geo && e.clientX - cv.getBoundingClientRect().left > cv._geo.padL + cv._geo.pw + 12;
      cv.addEventListener("mousedown", (e) => {
        if (e.button !== 0 || !cv._geo || !cv._lohi) return;
        e.preventDefault();               // no text selection while dragging
        const g = cv._geo, [lo, hi] = cv._lohi;
        if (onAxis(e)) {                  // the price scale: down stretches, up squeezes
          drag = { cv, axis: true, y: e.clientY, lo, hi };
          cv.style.cursor = "ns-resize";
          return;
        }
        if (!ext) return;
        const r = viewRange() || ext;
        drag = { cv, x: e.clientX, y: e.clientY, r, per: (r[1] - r[0]) / g.pw, lo, hi,
                 perY: (hi - lo) / g.ph, moved: false };
        cv.style.cursor = "grabbing";
      });
      cv.addEventListener("dblclick", (e) => {
        if (onAxis(e)) { cv._ymanual = null; redraw(); return; }    // the scale fits again
        view = null;
        for (const id of ["chf-price", "chf-prem"]) el(id)._ymanual = null;
        redraw();
      });
      cv.addEventListener("mousemove", (e) => {
        if (!drag) cv.style.cursor = onAxis(e) ? "ns-resize" : "grab";
      });
      cv.style.cursor = "grab";
    }
    window.addEventListener("mousemove", (e) => {
      if (!drag) return;
      if (drag.axis) {
        const k = Math.exp((drag.y - e.clientY) * 0.005), mid = (drag.lo + drag.hi) / 2,
          half = (drag.hi - drag.lo) / 2 / k;
        drag.cv._ymanual = [mid - half, mid + half];
        redraw();
        return;
      }
      if (drag.cv._ymanual) {             // a scale set by hand: the drag moves it up and down too
        const dv = (e.clientY - drag.y) * drag.perY;
        drag.cv._ymanual = [drag.lo + dv, drag.hi + dv];
        drag.moved = true;
        redraw();
      }
      const dt = (drag.x - e.clientX) * drag.per;
      if (Math.abs(drag.x - e.clientX) > 2) drag.moved = true;
      if (drag.moved) setView(drag.r[0] + dt, drag.r[1] + dt);
    });
    window.addEventListener("mouseup", () => {
      if (!drag) return;
      drag = null;
      for (const id of ["chf-price", "chf-prem"]) el(id).style.cursor = "grab";
    });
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
            areas = [], keep = "", range = null, empty = "waiting for the feed…" } = opt || {};
    // a new window or strategy (keep): the kept scale and margin start again
    if (canvas._keep !== keep) { canvas._keep = keep; canvas._yr = null; canvas._padR = 0; canvas._ymanual = null; }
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
    for (const [t, v] of all) { t0 = Math.min(t0, t); t1 = Math.max(t1, t); }
    if (range) { t0 = range[0]; t1 = range[1]; }
    // the price scale fits what is shown: zoomed in, only the visible points
    // (a step line's value before the range is the one at its left edge)
    for (const s of series) {
      let prev = null;
      for (const [t, v] of s.pts) {
        if (v == null || !isFinite(v)) continue;
        if (t < t0) { prev = v; continue; }
        if (t > t1) break;
        if (prev != null) { lo = Math.min(lo, prev); hi = Math.max(hi, prev); prev = null; }
        lo = Math.min(lo, v); hi = Math.max(hi, v);
      }
    }
    for (const m of marks) if (m.t >= t0 && m.t <= t1 && isFinite(m.v)) { lo = Math.min(lo, m.v); hi = Math.max(hi, m.v); }
    for (const l of hlines) if (isFinite(l.v)) { lo = Math.min(lo, l.v); hi = Math.max(hi, l.v); }
    if (!isFinite(lo)) { for (const [, v] of all) { lo = Math.min(lo, v); hi = Math.max(hi, v); } }
    if (zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
    const pad = (hi - lo) * 0.08 || Math.abs(hi) * 1e-4 || 1; lo -= pad; hi += pad;
    // a steady scale: keep the last one while the data fits in it and fills
    // over half of it; else take the new one, widened 15 % so it holds a while
    if (canvas._ymanual) { lo = canvas._ymanual[0]; hi = canvas._ymanual[1]; }
    const kept = range || canvas._ymanual ? null : canvas._yr;      // zoomed: always fit
    if (range) canvas._yr = null;
    if (canvas._ymanual) { /* the hand-set scale, as it is */ }
    else if (kept && lo >= kept[0] && hi <= kept[1] && (hi - lo) >= 0.5 * (kept[1] - kept[0])) {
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
    // the newest point stops short of the scale: a small gap before the axis
    const gapR = 12;
    const X = (t) => padL + (t1 > t0 ? (t - t0) / (t1 - t0) : 1) * (pw - gapR);
    const Y = (v) => padT + (1 - (v - lo) / (hi - lo)) * ph;
    canvas._geo = { padL, pw: pw - gapR, ph };
    canvas._lohi = [lo, hi];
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
    // shaded areas (a band): between two series of the same times, under the lines
    for (const a of areas) {
      ctx.fillStyle = a.color; ctx.globalAlpha = a.alpha || 0.1;
      let seg = [];
      const flush = () => {
        if (seg.length > 1) {
          ctx.beginPath();
          seg.forEach(([t, u], k) => (k ? ctx.lineTo(X(t), Y(u)) : ctx.moveTo(X(t), Y(u))));
          for (let k = seg.length - 1; k >= 0; k--) ctx.lineTo(X(seg[k][0]), Y(seg[k][2]));
          ctx.closePath(); ctx.fill();
        }
        seg = [];
      };
      a.upper.forEach(([t, u], k) => {
        const l = a.lower[k] ? a.lower[k][1] : null;
        if (u == null || l == null || !isFinite(u) || !isFinite(l)) flush(); else seg.push([t, u, l]);
      });
      flush();
      ctx.globalAlpha = 1;
    }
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
      ctx.strokeStyle = l.color; ctx.globalAlpha = 0.8; ctx.lineWidth = l.width || 1; ctx.setLineDash(l.dash || []);
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
      ctx.setLineDash([]); ctx.globalAlpha = 1;
      if (l.note) {                     // what the line is, on it, at the right
        ctx.fillStyle = l.color; ctx.textAlign = "right"; ctx.textBaseline = l.below ? "top" : "bottom";
        ctx.fillText(l.note, padL + pw - 6, l.below ? y + 3 : y - 3);
      }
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
      ctx.fillStyle = s.tagColor || s.color; ctx.fillRect(padL + pw + 1, y - 8, tw + 12, 16);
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
    const q = d.quote || "", V = d.venue, sym = d.symbol, P = d.panel || {};
    // a type's own option: the two charts at even heights (else 60 / 40)
    el("chf-p1").style.flex = P.even_charts ? "1 1 0" : "";
    el("chf-p2").style.flex = P.even_charts ? "1 1 0" : "";
    const rows = [];
    for (let i = 0; i < d.t.length; i++) {
      const b = d.bid[i], a = d.ask[i], f = d.fair[i];
      if (b && a && f) rows.push({ t: d.t[i], f, b, a, m: (a + b) / 2 });
    }
    const last = rows[rows.length - 1];
    const pd = digitsFor(last ? last.m : 1000);
    const t0 = rows.length ? rows[0].t : Infinity;
    ext = rows.length > 1 ? [rows[0].t, last.t] : null;
    if (!ext) view = null;
    const range = viewRange();
    // the fill markers' bucket: a minute, or wider when the span shown would
    // put them closer than ~10 px (2026-12-17: 6 h of 1 min markers, 1.4 px apart)
    const spanMs = range ? range[1] - range[0] : ext ? ext[1] - ext[0] : cur.window * 1000;
    const plotW = Math.max(100, (el("chf-price").clientWidth || 600) - 70);
    const bucketMin = [1, 2, 5, 10, 15, 30, 60].find((k) => k * 60000 >= spanMs / (plotW / 10)) || 60;
    const shown = cur.trades ? d.trades.filter((x) => x[0] >= t0) : [];
    const bubbles = shown.map(([t, px, sz, side]) => ({
      t, v: px, color: side === "buy" ? C.green : C.red,
      // area by notional: 1k ≈ 6 px radius, 10k ≈ 12 px, 100k+ = 32 px (the cap)
      r: Math.min(32, 3 + 2.8 * Math.sqrt(px * sz / 1000)),
      info: { t, px, sz, side } }));
    const i = (c) => '<i style="background:' + c + '"></i>';
    const ring = (c) => '<i class="bub" style="border-color:' + c + '"></i>';
    // the bot's own fair value model and its Bollinger band (a type with
    // panel.band "bollinger"; the bot reports them in its state)
    const L0 = d.levels || { t: [] }, M = (L0.model || {});
    // band "fair": the bot's own fair value with no band (an oracle maker);
    // "bollinger": that and its Bollinger band
    // (a band of the type's own, or one the bot reports: an oracle maker in
    // its bollinger mode)
    const boll = P.band === "bollinger" || (M.bb_upper_bps || []).some((x) => x != null);
    const bandOn = (boll || P.band === "fair") && (M.fair || []).some((x) => x != null);
    // the purple line: the ATJ Feed's fair value, or the oracle a bot priced
    // off itself reads (d.own: its own state, no feed)
    const fairName = d.own ? (d.fair_label || "oracle") : "fair value (ATJ Feed " + (d.fair_symbol || "") + ")";
    el("chf-legend").innerHTML =
      "<span>" + i(C.purple) + esc(fairName) + "</span>" +
      (bandOn ? "<span>" + i(C.blue) + "bot fair value</span>" +
        (boll ? '<span><i class="dash" style="border-color:' + C.blue + '"></i>Bollinger band</span>' : "") : "") +
      "<span>" + i(C.amber) + V + " " + sym + " mid</span><span>" + i(C.faint) + "bid / ask</span>" +
      '<span><i class="dash" style="border-color:' + C.green + '"></i>our bid</span>' +
      '<span><i class="dash" style="border-color:' + C.red + '"></i>our ask</span>' +
      '<span class="faint">dashed: entry · dotted: exit</span>' +
      '<span><b style="color:' + C.green + '">▲</b> we bought</span><span><b style="color:' + C.red + '">▼</b> we sold</span>' +
      '<span class="faint">(one marker per ' + bucketMin + " min a side)</span>" +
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
    // the venue's mid 1 s after a fill, from the page's own samples: the
    // first at or after t + 1 s, within 2 s of it
    const midAfter = (t) => {
      let lo = 0, hi = rows.length - 1, at = -1;
      while (lo <= hi) { const m = (lo + hi) >> 1; if (rows[m].t >= t) { at = m; hi = m - 1; } else lo = m + 1; }
      return at >= 0 && rows[at].t - t <= 2000 ? rows[at].m : null;
    };
    const own = (d.fills || []).map(([t, side, px, sz, fee, liq, fair1, prem, mid1, mid0]) => {
      // the server's, from the full history (fixed); the page's own only as a fallback
      const f1 = fair1 != null ? fair1 : fairAfter(t + 1000);
      // the venue's mid 1 s later: the bot's own record of it, else the
      // page's samples; else (an older fill) the mid it was booked with
      const pm = mid1 != null ? null : midAfter(t + 1000);
      const ref = mid1 != null ? mid1 : pm != null ? pm : mid0;
      const refKind = mid1 != null || pm != null ? "mid +1s" : mid0 != null ? "mid at fill" : null;
      // the fill against that mid (bps): a buy below it is negative
      const bps = ref ? (px / ref - 1) * 1e4 : null;
      // markout: how far the fill is on our side of that mid (+ = in our favour)
      const markout = bps == null ? null : side === "buy" ? -bps : bps;
      return { t, side, px, f1, prem, bps, info: { own: true, t, px, sz, side, fee, liq, markout, refKind } };
    });
    // the premium chart's reference: the bot's OWN fair value where it draws
    // its band (the band is a premium over that one: over the feed's it
    // would carry every wiggle between the two fair values), else the feed's
    const botFair = (t) => {
      let lo = 0, hi = L0.t.length - 1, at = -1;
      while (lo <= hi) { const m = (lo + hi) >> 1; if (L0.t[m] <= t) { at = m; lo = m + 1; } else hi = m - 1; }
      for (let j = at; j >= 0 && t - L0.t[j] <= 120000; j--) if (M.fair[j] != null) return M.fair[j];
      return null;
    };
    const ref = bandOn ? (r) => botFair(r.t) : (r) => r.f;
    const prows = rows.map((r) => ({ ...r, f: ref(r) })).filter((r) => r.f);
    // the bot's OWN premium, per bar (the server's mean of its 1 s samples,
    // each over the fair value of its own moment): the amber line; OKX's bid
    // and ask are it plus the half spread of the same instant
    const PR = bandOn && d.premium && d.premium.t && d.premium.t.length ? d.premium : null;
    const premAt = (t) => {
      if (!PR) return null;
      let lo = 0, hi = PR.t.length - 1, at = -1;
      while (lo <= hi) { const m = (lo + hi) >> 1; if (PR.t[m] >= t) { at = m; hi = m - 1; } else lo = m + 1; }
      return at >= 0 && PR.t[at] - t < PR.bar_ms ? PR.v[at] : null;
    };
    const midAt = (t) => {
      let lo = 0, hi = rows.length - 1, at = -1;
      while (lo <= hi) { const m = (lo + hi) >> 1; if (rows[m].t <= t) { at = m; lo = m + 1; } else hi = m - 1; }
      return at >= 0 ? rows[at].m : (rows.length ? rows[0].m : null);
    };
    // our fills, one marker a bucket a side (bucketMin, above): at the
    // bucket's size-weighted time and level, its tooltip the bucket's count,
    // size, VWAP and fees
    const perMinute = (marks) => {
      const g = new Map();
      for (const m of marks) {
        const k = Math.floor(m.info.t / (bucketMin * 60000)) + m.side;
        let b = g.get(k);
        if (!b) {
          b = { side: m.side, w: 0, tw: 0, vw: 0, pxw: 0, fee: 0, feeN: 0, mo: 0, moW: 0, n: 0,
                liq: {}, t0: m.info.t, t1: m.info.t };
          g.set(k, b);
        }
        const x = m.info, w = x.sz > 0 ? x.sz : 1e-12;
        b.n += 1; b.w += w; b.tw += m.t * w; b.vw += m.v * w; b.pxw += x.px * w;
        if (x.fee != null) { b.fee += x.fee; b.feeN += 1; }
        if (x.markout != null) { b.mo += x.markout * w; b.moW += w; }
        if (x.liq) b.liq[x.liq] = (b.liq[x.liq] || 0) + 1;
        b.t0 = Math.min(b.t0, x.t); b.t1 = Math.max(b.t1, x.t);
      }
      return [...g.values()].map((b) => ({ t: b.tw / b.w, v: b.vw / b.w, side: b.side, info: {
        own: true, n: b.n, t: b.t0, t1: b.t1, px: b.pxw / b.w, sz: b.w, side: b.side,
        fee: b.feeN ? b.fee : null, markout: b.moW ? b.mo / b.moW : null,
        liq: Object.entries(b.liq).map(([k, c]) => (b.n > 1 ? c + " " : "") + k).join(", ") } }));
    };
    const priceMarks = perMinute(own.map((o) => ({ t: o.t, v: o.px, side: o.side, info: o.info })));
    // our fills on the premium chart: where they were against the band (the
    // bot's premium then plus the fill's distance from the mid); how each
    // did against the venue's mid 1 s later is in its tooltip (2026-12-16)
    const premMarks = perMinute(PR
      ? own.map((o) => {                  // the server's, at the fill's own second; else the bar's
          if (o.prem != null) return { t: o.t, v: o.prem, side: o.side, info: o.info };
          const p = premAt(o.t), m = midAt(o.t);
          return p == null || !m ? null : { t: o.t, v: p + (o.px / m - 1) * 1e4, side: o.side, info: o.info };
        }).filter(Boolean)
      : own.map((o) => {
        // the fill over the fair value the bot booked with it (exact); else
        // over the nearest one the page has (a minute apart from history)
        if (o.prem != null) return { t: o.t, v: o.prem, side: o.side, info: o.info };
        const f = bandOn ? botFair(o.t + 1000) : o.f1;
        return f ? { t: o.t + 1000, v: (o.px / f - 1) * 1e4, side: o.side, info: o.info } : null;
      }).filter(Boolean));
    // the band: in price on the first chart; on the second, the bot's own
    // figures (premium over its fair value: that chart's frame then)
    const band = [], bandBps = [], bandArea = [];
    if (bandOn) {
      const at = (k) => L0.t.map((t, j) => [t, M[k][j]]).filter((p) => p[0] >= t0lv);
      const px = (k) => L0.t.map((t, j) => [t, M.fair[j] != null && M[k][j] != null
        ? M.fair[j] * (1 + M[k][j] / 1e4) : null]).filter((p) => p[0] >= t0lv);
      const prem = (k) => at(k);
      band.push({ color: C.blue, pts: at("fair"), width: 1.4, tag: true, tagLabel: "fair" });
      if (boll) {
        band.push({ color: C.blue, pts: px("bb_upper_bps"), width: 1, dash: [4, 3], alpha: 0.75 },
                  { color: C.blue, pts: px("bb_lower_bps"), width: 1, dash: [4, 3], alpha: 0.75 });
        bandArea.push({ upper: prem("bb_upper_bps"), lower: prem("bb_lower_bps"), color: C.blue, alpha: 0.1 });
        bandBps.push({ color: C.blue, pts: prem("bb_upper_bps"), width: 1, dash: [1.5, 2.5], alpha: 0.6 },
                     { color: C.blue, pts: prem("bb_mean_bps"), width: 1.2, dash: [6, 4], alpha: 0.85 },
                     { color: C.blue, pts: prem("bb_lower_bps"), width: 1, dash: [1.5, 2.5], alpha: 0.6 });
        // the bot's further entry levels (bb_levels past the drawn band, e.g.
        // 2 σ): mean ± k·σ, thinner, on both charts
        const sd = M.bb_std_bps || [], mean = M.bb_mean_bps || [];
        const width1 = L0.t.map((t, j) => (M.bb_upper_bps[j] != null && mean[j] != null && sd[j]
          ? (M.bb_upper_bps[j] - mean[j]) / sd[j] : null)).find((x) => x != null);
        for (const k of (d.bb_levels || [])) {
          if (width1 != null && Math.abs(k - width1) < 1e-6) continue;    // the band itself
          for (const sign of [1, -1]) {
            const ptsBps = [], ptsPx = [];
            L0.t.forEach((t, j) => {
              if (t < t0lv) return;
              const v = mean[j] != null && sd[j] != null ? mean[j] + sign * k * sd[j] : null;
              ptsBps.push([t, v]);
              ptsPx.push([t, v != null && M.fair[j] != null ? M.fair[j] * (1 + v / 1e4) : null]);
            });
            bandBps.push({ color: C.blue, pts: ptsBps, width: 1, dash: [3, 3], alpha: 0.45,
                           tag: true, tagLabel: (sign > 0 ? "+" : "−") + k + "σ", tagColor: C.blue });
            band.push({ color: C.blue, pts: ptsPx, width: 1, dash: [3, 3], alpha: 0.4 });
          }
        }
      }
      // the bot's resting orders now: flat across, each over the fair value
      // it reported with them (where they sit in its band), tagged on the scale
      const k = L0.t.length - 1, unit = String(d.symbol || "").split("/")[0];
      if (L0.running && k >= 0 && M.fair[k]) {
        for (const [side, color, below] of [["sell", C.red, false], ["buy", C.green, true]]) {
          const px = L0[side][k];
          if (px == null) continue;
          const size = (L0[side + "_size"] || [])[k];
          hl.push({ v: (px / M.fair[k] - 1) * 1e4, color, width: 1.4, below, label: side,
                    note: side + (size != null ? " " + (Math.abs(size) >= 100 ? Math.round(size).toLocaleString("en-US")
                      : num(size, size >= 1 ? 2 : 3)) + " " + unit : "") +
                      " · " + (L0[side + "_purpose"][k] || "entry") + " @ " + num(px, pd) });
          lvBps.push(1);
        }
      }
    }
    const drawPrice = () => lineChart(el("chf-price"), [
      { color: C.faint, pts: rows.map((r) => [r.t, r.b]), width: 1 },
      { color: C.faint, pts: rows.map((r) => [r.t, r.a]), width: 1 },
      { color: C.amber, pts: rows.map((r) => [r.t, r.m]), width: 1.4, tag: true },
      { color: C.purple, pts: rows.map((r) => [r.t, r.f]), width: 1.6, tag: true },   // atj.css --s5
      ...band, ...lv,
    ], { digits: pd, bubbles, marks: priceMarks, range, keep: d.symbol + "|" + d.window + "|" + d.tf });
    drawPrice();
    const plast = prows[prows.length - 1];
    const perBp = plast ? plast.f / 1e4 : 0;
    // the scale in bps and, after it, the same distance in price ("0.50 · 0.00005")
    const absPx = (v) => {
      const t = (v * perBp).toFixed(pd);
      return Number(t) === 0 ? (0).toFixed(pd) : (Number(t) > 0 ? "+" : "") + minus(t);
    };
    el("chf-p2-title").textContent = "Spread";
    el("chf-legend2").innerHTML = "<span>" + i(C.amber) + (PR ? "mid (the bot's 1 s samples, mean per bar)" : "mid") +
      "</span><span>" + i(C.faint) + "bid, ask</span>" +
      (bandOn && boll ? '<span><i class="dash" style="border-color:' + C.blue + '"></i>Bollinger band (mean, ±σ' +
        (d.bb_levels || []).filter((k) => k !== 1).map((k) => ", ±" + k + "σ").join("") + ")</span>" : "") +
      (lvBps.length ? '<span><i class="dash" style="border-color:' + C.green + '"></i>our bid</span>' +
        '<span><i class="dash" style="border-color:' + C.red + '"></i>our ask</span>' : "") +
      (premMarks.length ? '<span class="faint">▲▼ our fills, ' + (PR
        ? "the bot's premium then plus the fill's distance from the mid"
        : own.some((o) => o.prem != null)
          ? "priced against the bot's fair value at the fill (older fills: the nearest one on file)"
          : "priced against the " + (bandOn ? "bot's " : "") + "fair value 1 s later") +
        "; the tooltip: vs the " + V + " mid 1 s later</span>" : "") +
      '<span class="faint">1 bp ≈ ' + money(perBp) + " " + q + " at " + num(plast ? plast.f : null, pd) + "</span>";
    const side = (k) => PR
      ? rows.map((r) => { const p = premAt(r.t); return [r.t, p == null ? null : p + (r[k] / r.m - 1) * 1e4]; })
      : prows.map((r) => [r.t, (r[k] / r.f - 1) * 1e4]);
    const drawPrem = () => lineChart(el("chf-prem"), [
      // the bid and ask: lines only, no tag on the scale (the mid's is the one read)
      { color: C.faint, pts: side("b"), width: 1 },
      { color: C.faint, pts: side("a"), width: 1 },
      { color: C.amber, pts: PR ? PR.t.map((t, j) => [t, PR.v[j]]) : prows.map((r) => [r.t, (r.m / r.f - 1) * 1e4]),
        width: 1.4, tag: true },
      ...bandBps,
    ], { zero: true, alt: (v) => absPx(v), marks: premMarks, hlines: hl, areas: bandArea, range,
         keep: d.symbol + "|" + d.window + "|" + d.tf });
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
    st.textContent = (bot ? bot + " · " : "") +
      (d.own ? (d.fair_label || "oracle") + " (the bot's own)"
        : "ATJ Feed :" + d.port + (d.n_used ? " · " + d.n_used + " markets" : "")) +
      (last ? " · premium " + (d.own ? "vs the oracle " : "") + minus(((last.m / last.f - 1) * 1e4).toFixed(2)) + " bps" : "") +
      (range ? " · zoomed" + (view.live ? "" : ", paused") + ": double-click for all" : "");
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
      const many = x.n > 1;
      t.innerHTML = '<b style="color:' + (buy ? C.green : C.red) + '">' + (buy ? "▲ we bought" : "▼ we sold") +
        (many ? " · " + x.n + " fills" : "") +
        '</b> <span style="color:' + C.dim + '">' + d.venue + " " + d.symbol + (x.liq ? " · " + x.liq : "") + "</span><br>" +
        '<span class="k">time</span>' + fmtTime(x.t) + (many ? "–" + fmtTime(x.t1)
          : "." + String(x.t % 1000).padStart(3, "0")) + "<br>" +
        '<span class="k">' + (many ? "VWAP" : "price") + "</span>" + num(x.px, pd) + " " + q + "<br>" +
        '<span class="k">size</span>' + num(x.sz, szd) + " " + unit + "<br>" +
        '<span class="k">fee</span>' + (x.fee == null ? "—" : num(x.fee, 3) + " USD") + "<br>" +
        '<span class="k">vs ' + (x.refKind || "mid +1s") + "</span>" + (mo == null ? "—" : '<span style="color:' + (mo >= 0 ? C.green : C.red) + '">' +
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
    timer = setTimeout(poll, cur.window > FINE_S ? 5000 : 1000);
    if (!active()) { spin("feed", false); return; }
    if (busy) return;
    build();
    const b = box(), want = { key: b.dataset.key || "", ws: b.dataset.ws || "", window: String(cur.window), tf: String(tfOf()) };
    if (!want.key) return;
    if (now) { doc = null; view = null; spin("feed", true); draw(); }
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
    if ((box().dataset.key || "") === want.key) spin("feed", false);
    draw();
  }
  // a strategy change: forget the last one's data at once (a write of the
  // same key is not one)
  // ... and these charts switched on (the chart's -feed class: a strategy
  // without them left for one with them): at once, not at the next poll
  new MutationObserver((recs) => {
    const key = recs.some((r) => r.attributeName === "data-key"
      && r.oldValue !== r.target.getAttribute("data-key"));
    const on = recs.some((r) => r.attributeName === "class" && r.target.id === "ch"
      && !/(^|\s)-feed(\s|$)/.test(r.oldValue || "") && r.target.classList.contains("-feed"));
    if (!key && !on) return;
    doc = null; poll(true);
  }).observe(document.documentElement,
             { subtree: true, attributes: true, attributeOldValue: true, attributeFilter: ["data-key", "class"] });
  poll();
})();
