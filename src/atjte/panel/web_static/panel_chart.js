// The Strategy Panel's chart (atjte panel --web): a TradingView Lightweight
// Chart laid OVER the Overview's right half, which the TUI leaves for it.
//
// The TUI (atjte.panel.app) says where that half is and which strategy is
// highlighted through Textual's open_url — textual-serve hands it to this
// page as window.open("atjte-panel:<json>"), caught here and never opened:
//   {v: 1, show, key, x, y, w, h, cols, rows}   (cells of the terminal grid)
// The data is the panel server's /api/chart (same origin): the strategy's
// candles (through its gateway, cached), its fills as arrows, its PnL by day.
(function () {
  "use strict";
  const PREFIX = "atjte-panel:";
  const TIMEFRAMES = ["15m", "1h", "4h", "1d"];
  const DAYS = [7, 30, 90];
  const C = {
    bg: "#1a1a1a", grid: "#262626", border: "#555555", text: "#b3b3b3",
    green: "#00ffc2", red: "#ff6b6b", amber: "#fbbf24", dim: "#9e9e9e",
    up: "#4f8a7c", down: "#8a4f4f",
  };

  let msg = null;                       // the TUI's last word
  const cur = { tf: "1h", days: 30 };   // the chart's own choice
  let shownKey = null, shownTf = null, shownDays = null;
  let timer = null, seq = 0;
  let price = null, candles = null, marks = null, pnl = null, hist = null, cum = null;
  let byTime = new Map(), daily = new Map(), bars = new Map(), tz = "";

  // ── the TUI's messages ────────────────────────────────────────────────────
  const realOpen = window.open.bind(window);
  window.open = function (url, target, features) {
    if (typeof url === "string" && url.startsWith(PREFIX)) {
      try { onMessage(JSON.parse(decodeURIComponent(url.slice(PREFIX.length)))); }
      catch (e) { console.warn("atjte-panel message", e); }
      return null;
    }
    return realOpen(url, target, features);
  };

  function el(id) { return document.getElementById(id); }

  function onMessage(m) {
    msg = m;
    place();
    if (!m.show) { stop(); return; }
    if (m.key !== shownKey) { shownKey = null; load(); }
  }

  function place() {
    const box = el("ch");
    const screen = document.querySelector("#terminal .xterm-screen");
    const closed = document.body.classList.contains("-closed");
    if (!msg || !msg.show || !screen || closed || !msg.cols || !msg.rows) {
      box.hidden = true;
      return;
    }
    const r = screen.getBoundingClientRect();
    const cw = r.width / msg.cols, chh = r.height / msg.rows;
    box.style.left = (r.left + msg.x * cw) + "px";
    box.style.top = (r.top + msg.y * chh) + "px";
    box.style.width = Math.max(0, msg.w * cw) + "px";
    box.style.height = Math.max(0, msg.h * chh) + "px";
    box.hidden = false;
    build();
  }
  window.addEventListener("resize", place);
  new MutationObserver(place).observe(document.body, { attributes: true,
                                                        attributeFilter: ["class"] });

  // the chart takes the mouse; the keys go back to the TUI after each click
  function refocus() {
    const ta = document.querySelector("#terminal .xterm-helper-textarea");
    if (ta) setTimeout(() => ta.focus(), 0);
  }

  // ── the charts ────────────────────────────────────────────────────────────
  function formatter(zone, opts) {
    try { return new Intl.DateTimeFormat("en-GB", Object.assign({ timeZone: zone || undefined,
                                                                   hourCycle: "h23" }, opts)); }
    catch (e) { return new Intl.DateTimeFormat("en-GB", Object.assign({ hourCycle: "h23" }, opts)); }
  }
  function fmts(zone) {
    return {
      full: formatter(zone, { day: "2-digit", month: "short", year: "2-digit",
                              hour: "2-digit", minute: "2-digit" }),
      day: formatter(zone, { day: "2-digit", month: "short" }),
      month: formatter(zone, { month: "short" }),
      year: formatter(zone, { year: "numeric" }),
      time: formatter(zone, { hour: "2-digit", minute: "2-digit" }),
    };
  }
  let F = fmts(""), FU = fmts("UTC");
  function ticks(f) {
    // LightweightCharts.TickMarkType: Year 0, Month 1, DayOfMonth 2, Time 3, TimeWithSeconds 4
    return (t, type) => {
      const d = new Date(t * 1000);
      return [f.year, f.month, f.day, f.time, f.time][type].format(d);
    };
  }
  function base(extra) {
    return Object.assign({
      autoSize: true,
      layout: { background: { type: "solid", color: C.bg }, textColor: C.text,
                fontFamily: "'Roboto Mono', Consolas, monospace", fontSize: 11 },
      grid: { vertLines: { color: C.grid }, horzLines: { color: C.grid } },
      rightPriceScale: { borderColor: C.border },
      crosshair: { mode: 0 },
    }, extra);
  }

  function build() {
    if (price || typeof LightweightCharts === "undefined") return;
    const L = LightweightCharts;
    price = L.createChart(el("ch-price"), base({
      timeScale: { borderColor: C.border, timeVisible: true, secondsVisible: false,
                   tickMarkFormatter: (t, type) => ticks(F)(t, type) },
      localization: { timeFormatter: (t) => F.full.format(new Date(t * 1000)) },
    }));
    candles = price.addSeries(L.CandlestickSeries, {
      upColor: C.up, downColor: C.down, borderVisible: false,
      wickUpColor: C.up, wickDownColor: C.down, priceLineColor: C.dim,
    });
    marks = L.createSeriesMarkers(candles, []);
    price.subscribeCrosshairMove((p) => legend(p && p.time));

    pnl = L.createChart(el("ch-pnl"), base({
      leftPriceScale: { visible: true, borderColor: C.border },
      timeScale: { borderColor: C.border, timeVisible: false,
                   tickMarkFormatter: (t, type) => ticks(FU)(t, Math.min(type, 2)) },
      localization: { timeFormatter: (t) => FU.day.format(new Date(t * 1000)) },
    }));
    hist = pnl.addSeries(L.HistogramSeries, {
      priceScaleId: "right", priceLineVisible: false, lastValueVisible: false,
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    });
    cum = pnl.addSeries(L.LineSeries, {
      priceScaleId: "left", color: C.amber, lineWidth: 2, priceLineVisible: false,
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    });
    pnl.subscribeCrosshairMove((p) => pnlLegend(p && p.time));
    // the two plots share their left and right edges: an axis label that
    // widens (a scroll, new data) realigns them on the next frame
    price.timeScale().subscribeVisibleLogicalRangeChange(alignSoon);
    pnl.timeScale().subscribeVisibleLogicalRangeChange(alignSoon);
    window.addEventListener("resize", alignSoon);

    // two segmented controls: the timeframe, then the days shown
    const bar = el("ch-tools");
    const seg = (title) => bar.appendChild(Object.assign(document.createElement("span"),
                                                         { className: "ch-seg", title }));
    const tfs = seg("timeframe");
    TIMEFRAMES.forEach((tf) => tfs.appendChild(tool(tf.toUpperCase(), () => cur.tf === tf,
                                                    () => { cur.tf = tf; })));
    const days = seg("days shown");
    DAYS.forEach((d) => days.appendChild(tool(d + "D", () => cur.days === d,
                                              () => { cur.days = d; })));
    el("ch").addEventListener("mouseup", refocus);
    // the chart sits over the terminal: hand a click to the terminal too, so
    // the panel focuses the pane underneath (its border lights up). Only once
    // the button is RELEASED, as a whole click at the press: a press handed
    // over while the chart's drag starts broke the drag (dragging an axis or
    // the plot did nothing)
    el("ch").addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      const at = { bubbles: true, cancelable: true, clientX: e.clientX, clientY: e.clientY,
                   screenX: e.screenX, screenY: e.screenY, button: 0 };
      window.addEventListener("mouseup", () => setTimeout(() => {
        const screen = document.querySelector("#terminal .xterm-screen");
        if (!screen) return;
        screen.dispatchEvent(new MouseEvent("mousedown", Object.assign({ buttons: 1 }, at)));
        screen.dispatchEvent(new MouseEvent("mouseup", Object.assign({ buttons: 0 }, at)));
      }, 0), { once: true, capture: true });
    });
  }

  // Align the plots: the price chart has no left axis, so it is inset by
  // the PnL chart's left axis width; both right axes take the wider width.
  let alignPending = false;
  function alignSoon() {
    if (alignPending) return;
    alignPending = true;
    // a timer, not requestAnimationFrame: a background tab never runs that
    setTimeout(() => { alignPending = false; align(); }, 80);
  }
  function align() {
    if (!price) return;
    const left = pnl.priceScale("left").width();
    const box = el("ch-price");
    const inset = left + "px";
    if (box.style.marginLeft !== inset) box.style.marginLeft = inset;
    const right = Math.max(price.priceScale("right").width(), pnl.priceScale("right").width());
    for (const c of [price, pnl]) {
      if (c.priceScale("right").width() !== right)
        c.priceScale("right").applyOptions({ minimumWidth: right });
    }
  }

  function tool(label, isOn, set) {
    const b = document.createElement("span");
    b.className = "ch-tool";
    b.textContent = label;
    b.addEventListener("click", () => { set(); shownKey = null; paintTools(); load(); });
    b._on = isOn;
    return b;
  }
  function paintTools() {
    document.querySelectorAll("#ch-tools .ch-tool").forEach((b) =>
      b.classList.toggle("on", b._on()));
  }

  function precision(p) {
    return p >= 1000 ? 2 : p >= 10 ? 3 : p >= 1 ? 4 : p >= 0.01 ? 6 : 8;
  }
  function n(v, d) {
    return Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  }
  function signed(v) { return (v >= 0 ? "+" : "−") + n(Math.abs(v), 2); }
  function dayTs(date) { return Date.UTC(+date.slice(0, 4), +date.slice(5, 7) - 1, +date.slice(8, 10)) / 1000; }

  function render(doc, fresh) {
    build();
    if (!price) return;
    tz = doc.tz || "";
    F = fmts(tz);
    el("ch-title").textContent = doc.label + "  ·  " + doc.market;
    const last = doc.bars.length ? doc.bars[doc.bars.length - 1].close : 0;
    const pr = precision(last);
    candles.applyOptions({ priceFormat: { type: "price", precision: pr, minMove: Math.pow(10, -pr) } });
    candles.setData(doc.bars);
    bars = new Map(doc.bars.map((b) => [b.time, b]));
    byTime = new Map();
    const have = new Set(doc.bars.map((b) => b.time));
    const ms = [];
    for (const m of doc.markers) {
      if (!have.has(m.time)) continue;        // no bar to stand on
      const buy = m.side === "buy";
      ms.push({ time: m.time, position: buy ? "atPriceBottom" : "atPriceTop", price: m.price,
                shape: buy ? "arrowUp" : "arrowDown", color: buy ? C.green : C.red });
      const at = byTime.get(m.time) || [];
      at.push(m);
      byTime.set(m.time, at);
    }
    marks.setMarkers(ms);
    hist.setData(doc.daily.map((d) => ({ time: dayTs(d.date), value: d.net,
      color: d.net >= 0 ? "rgba(0,255,194,0.55)" : "rgba(255,107,107,0.55)" })));
    cum.setData(doc.daily.map((d) => ({ time: dayTs(d.date), value: d.cum })));
    daily = new Map(doc.daily.map((d) => [dayTs(d.date), d]));
    if (fresh) { price.timeScale().fitContent(); pnl.timeScale().fitContent(); }
    el("ch-pnl-empty").hidden = doc.daily.length > 0;
    const f = doc.fetch || {};
    let st = doc.fills + " fills";
    if (f.running) st = "fetching candles…  ·  " + st;
    else if (!doc.bars.length && !f.error) st = "no candles yet  ·  " + st;
    const s = el("ch-status");
    s.textContent = st;
    s.className = "";
    legend(null);
    pnlLegend(null);
    alignSoon();
  }

  function legend(t) {
    const out = el("ch-legend");
    const b = t != null ? bars.get(t) : null;
    if (!b) { out.textContent = cur.tf.toUpperCase() + " · " + cur.days + " days · " + (tz || "local time"); return; }
    const pr = precision(b.close);
    let html = F.full.format(new Date(t * 1000)) + "  O " + n(b.open, pr) + " H " + n(b.high, pr) +
      " L " + n(b.low, pr) + " C " + n(b.close, pr);
    for (const m of byTime.get(t) || []) {
      const buy = m.side === "buy";
      html += '  <span style="color:' + (buy ? C.green : C.red) + '">' + (buy ? "▲ " : "▼ ") +
        m.n + " " + m.side + (m.n > 1 ? "s " : " ") + n(m.amount, 4) + " @ " + n(m.price, pr) + "</span>";
    }
    out.innerHTML = html;
  }
  function pnlLegend(t) {
    const out = el("ch-pnl-legend");
    const d = t != null ? daily.get(t) : null;
    const lastDay = d || [...daily.values()].pop();
    if (!lastDay) { out.innerHTML = "DAILY PnL · <span style='color:" + C.amber + "'>CUMULATIVE</span>"; return; }
    const col = (v) => (v >= 0 ? C.green : C.red);
    out.innerHTML = "DAILY PnL " + lastDay.date + ' <span style="color:' + col(lastDay.net) + '">' +
      signed(lastDay.net) + '</span>  ·  <span style="color:' + C.amber + '">CUMULATIVE</span> ' +
      '<span style="color:' + col(lastDay.cum) + '">' + signed(lastDay.cum) + "</span>";
  }

  // ── the data ──────────────────────────────────────────────────────────────
  function stop() { if (timer) { clearTimeout(timer); timer = null; } }
  function later(ms) { stop(); timer = setTimeout(load, ms); }

  async function load() {
    stop();
    if (!msg || !msg.show || !msg.key) return;
    paintTools();
    const want = { key: msg.key, ws: msg.ws || "", tf: cur.tf, days: String(cur.days) };
    const fresh = want.key !== shownKey || want.tf !== shownTf || want.days !== shownDays;
    if (fresh) el("ch-status").textContent = "loading…";
    const mine = ++seq;
    let doc;
    try {
      const r = await fetch("api/chart?" + new URLSearchParams(want), { cache: "no-store" });
      doc = await r.json();
      if (!r.ok) throw new Error(doc.error || ("HTTP " + r.status));
    } catch (e) {
      if (mine === seq) { el("ch-status").textContent = "chart: " + e.message; el("ch-status").className = "err"; later(15000); }
      return;
    }
    if (mine !== seq || !msg || msg.key !== want.key) return;   // overtaken
    shownKey = want.key; shownTf = want.tf; shownDays = want.days;
    render(doc, fresh);
    later(doc.fetch && doc.fetch.running ? 3000 : 30000);
  }
})();
