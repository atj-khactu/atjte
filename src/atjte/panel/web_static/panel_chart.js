// The Strategy Panel's chart (atjte panel --web): a TradingView Lightweight
// Chart laid OVER the Overview's right half, which the TUI leaves for it.
//
// The TUI (atjte.panel.app) says where that half is and which strategy is
// highlighted through Textual's open_url — textual-serve hands it to this
// page as window.open("atjte-panel:<json>"), caught here and never opened:
//   {v: 1, show, key, view, x, y, w, h, cols, rows}   (cells of the terminal grid;
//   view "chart": the price chart, "pnl": the PnL by day)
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
  let timer = null, seq = 0, loading = false;
  let price = null, candles = null, marks = null, pnl = null, hist = null, cum = null;
  let byTime = new Map(), daily = new Map(), bars = new Map(), tz = "";
  let plines = [], plinesOn = null;      // the strategy's price lines, on that series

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
    const was = msg && msg.view;
    msg = m;
    place();
    if (m.show && m.view !== was) viewChanged();
    if (!m.show) { stop(); return; }
    if (m.key !== shownKey) { shownKey = null; load(); }
    // shown again after a hide (a dialog, another screen): the hide stopped
    // the polling, and the same strategy is no reason for a reload: restart it
    else if (!timer && !loading) load();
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
    const view = msg.view === "pnl" ? "pnl" : "chart";
    box.classList.toggle("-view-chart", view === "chart");
    box.classList.toggle("-view-pnl", view === "pnl");
  }

  // the plot just shown had no size while hidden: fit it to its data again
  function viewChanged() {
    if (!price) return;
    setTimeout(() => {
      (msg && msg.view === "pnl" ? pnl : price).timeScale().fitContent();
      alignSoon();
    }, 0);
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
    tfs.classList.add("-tf");            // the PnL tab has no candles: no timeframe
    TIMEFRAMES.forEach((tf) => tfs.appendChild(tool(tf.toUpperCase(), () => cur.tf === tf,
                                                    () => { cur.tf = tf; })));
    const days = seg("days shown");
    DAYS.forEach((d) => days.appendChild(tool(d + "D", () => cur.days === d,
                                              () => { cur.days = d; })));
    // a form control (the fair value charts' window select, a checkbox) keeps
    // the focus: taking it away on mouseup shut a select's list as it opened.
    // Its change hands the keys back instead
    const control = (e) => e.target instanceof Element &&
      e.target.closest("select, option, input, textarea, label");
    el("ch").addEventListener("mouseup", (e) => { if (!control(e)) refocus(); });
    el("ch").addEventListener("change", refocus);
    // the chart sits over the terminal: hand a click to the terminal too, so
    // the panel focuses the pane underneath (its border lights up). Only once
    // the button is RELEASED, as a whole click at the press: a press handed
    // over while the chart's drag starts broke the drag (dragging an axis or
    // the plot did nothing)
    el("ch").addEventListener("mousedown", (e) => {
      if (e.button !== 0 || control(e)) return;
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
    if (msg && msg.view) {               // one plot shown: nothing to line up with
      el("ch-price").style.marginLeft = "";
      for (const c of [price, pnl]) c.priceScale("right").applyOptions({ minimumWidth: 0 });
      return;
    }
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

  // the strategy's own horizontal lines (state()["chart_lines"]): a grid's
  // levels, its high, a stop. Live ones in colour, a stopped bot's last ones dim.
  function drawLines(doc) {
    if (plinesOn === candles) {
      for (const l of plines) { try { candles.removePriceLine(l); } catch (e) { /* gone */ } }
    }
    plines = [];
    plinesOn = candles;
    const live = !!doc.lines_live;
    for (const x of doc.lines || []) {
      const col = !live ? C.dim : x.kind === "high" ? C.amber : x.kind === "stop" ? C.red
        : x.kind === "low" ? C.dim : C.green;
      plines.push(candles.createPriceLine({
        price: x.price, color: col, lineWidth: 1, lineStyle: x.kind === "high" ? 0 : 2,
        axisLabelVisible: true, title: x.label,
      }));
    }
  }

  // the Chart tab's bottom half: every market's position, then the totals
  function positions(p, unit) {
    const head = el("ch-pos-head"), table = el("ch-pos-table");
    if (!p || !p.rows) { head.textContent = ""; table.innerHTML = ""; return; }
    const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;",
                                                               ">": "&gt;", '"': "&quot;" })[c]);
    const num = (v, d) => (v === null || v === undefined) ? '<span class="dim">—</span>' : n(v, d);
    const money = (v) => (v === null || v === undefined) ? '<span class="dim">—</span>'
      : '<span class="' + (v > 0 ? "long" : v < 0 ? "short" : "") + '">' + signed(v) + "</span>";
    // fees come as a cost (> 0): shown as what they do to the PnL, −cost (a rebate +)
    const fee = (v) => (v === null || v === undefined) ? money(v) : money(-v);
    const size = (v) => '<span class="' + (v > 0 ? "long" : v < 0 ? "short" : "dim") + '">'
      + (v > 0 ? "+" : v < 0 ? "−" : "") + n(Math.abs(v), 6) + "</span>";
    head.innerHTML = "POSITIONS · " + (p.live ? '<span class="live">live</span>'
      : '<span class="stale">bot stopped: sizes from the fills on file, no mark</span>');
    let h = "<tr><th>Market</th><th>Symbol</th><th>Size " + esc(unit) + "</th><th>Avg entry</th>"
      + "<th>Mark</th><th>Value</th><th>uPnL</th><th>Realized</th><th>Fees</th></tr>";
    for (const r of p.rows) {
      const pr = precision(r.mark || r.avg || 1);
      h += "<tr><td>" + esc(r.leg) + "</td><td>" + esc(r.symbol) + "</td><td>" + size(r.size)
        + "</td><td>" + num(r.avg, pr) + "</td><td>" + num(r.mark, pr) + "</td><td>"
        + num(r.value, 2) + "</td><td>" + money(r.upnl) + "</td><td>" + money(r.realized)
        + "</td><td>" + fee(r.fees) + "</td></tr>";
    }
    const t = p.totals || {};
    h += '<tr class="total"><td>Total</td><td></td><td>'
      + (t.net_size === null || t.net_size === undefined ? '<span class="dim">—</span>' : size(t.net_size))
      + "</td><td></td><td></td><td>" + num(t.value, 2)
      + (t.gross !== null && t.gross !== undefined && p.rows.length > 1
         ? ' <span class="dim">(gross ' + n(t.gross, 2) + ")</span>" : "")
      + "</td><td>" + money(t.upnl) + "</td><td>" + money(t.realized) + "</td><td>"
      + fee(t.fees) + "</td></tr>";
    table.innerHTML = h;
    alignSoon();
  }

  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;",
                                                             ">": "&gt;", '"': "&quot;" })[c]);
  const dash = '<span class="dim">—</span>';

  // bought and sold at their VWAPs, and the nets: today and every fill on file
  function vwap(v) {
    const head = el("ch-vwap-head"), table = el("ch-vwap-table");
    if (!v || !v.rows) { head.textContent = ""; table.innerHTML = ""; return; }
    const unit = esc(v.unit || ""), q = esc((v.symbol || "").split("/")[1] || "");
    const pr = precision(v.rows.map((r) => r.buy_vwap || r.sell_vwap).find((x) => x) || 1);
    const signedCell = (x, d) => (x === null || x === undefined) ? dash
      : '<span class="' + (x > 0 ? "pos" : x < 0 ? "neg" : "") + '">' + (x > 0 ? "+" : x < 0 ? "−" : "")
        + n(Math.abs(x), d) + "</span>";
    head.innerHTML = "VWAP · sizes in " + unit + ", prices and net cash in " + q
      + ' · <span class="dim">spread = sell VWAP / buy VWAP − 1</span>';
    let h = "<tr><th>Period</th><th>Fills</th><th>Bought</th><th>Buy VWAP</th><th>Sold</th>"
      + "<th>Sell VWAP</th><th>Net size</th><th>Net cash</th><th>Spread</th></tr>";
    for (const r of v.rows) {
      const inactive = !r.fills;
      h += "<tr" + (inactive ? ' class="dim"' : "") + "><td>" + esc(r.label) + "</td><td>" + r.fills
        + "</td><td>" + (r.buy_size ? n(r.buy_size, 6) : dash) + "</td><td>" + fx(r.buy_vwap, pr)
        + "</td><td>" + (r.sell_size ? n(r.sell_size, 6) : dash) + "</td><td>" + fx(r.sell_vwap, pr)
        + "</td><td>" + (r.fills ? signedCell(r.net_size, 6) : dash) + "</td><td>"
        + (r.fills ? signedCell(r.net_cash, 2) : dash) + "</td><td>"
        + (r.spread_bps === null || r.spread_bps === undefined ? dash : signedCell(r.spread_bps, 2) + " bps")
        + "</td></tr>";
    }
    table.innerHTML = h;
  }
  const fx = (v, d) => (v === null || v === undefined) ? dash : n(v, d);
  const sideCell = (s) => '<span class="' + (s === "buy" ? "long" : s === "sell" ? "short" : "")
    + '">' + esc(s.toUpperCase()) + "</span>";

  function orders(o, unit) {
    const head = el("ch-ord-head"), table = el("ch-ord-table");
    if (!o) { head.innerHTML = ""; table.innerHTML = ""; return; }
    head.innerHTML = "<span>ORDERS · " + o.rows.length + " open</span>";
    if (!o.rows.length) {
      table.innerHTML = '<tr><td class="empty">' + (o.live ? "no open orders"
        : "bot stopped: no open orders") + "</td></tr>";
      return;
    }
    let h = "<tr><th>Market</th><th>Symbol</th><th>Side</th><th>Price</th><th>Size "
      + esc(unit) + "</th><th>Value</th><th>Purpose</th></tr>";
    for (const r of o.rows) {
      const pr = precision(r.price || 1);
      h += "<tr><td>" + esc(r.leg) + "</td><td>" + esc(r.symbol) + "</td><td>" + sideCell(r.side)
        + "</td><td>" + fx(r.price, pr) + "</td><td>" + fx(r.size, 6) + "</td><td>"
        + fx(r.value, 2) + "</td><td>" + esc(r.purpose) + "</td></tr>";
    }
    table.innerHTML = h;
  }

  // today's fills, 10 a page: the page kept while the same strategy refreshes
  const FILLS_PER_PAGE = 10;
  let fillPage = 0, fillKey = null, fillDoc = null, fillUnit = "";
  function fills(f, unit) {
    if (fillKey !== (msg && msg.key)) { fillKey = msg && msg.key; fillPage = 0; }
    fillDoc = f; fillUnit = unit;
    paintFills();
  }
  function paintFills() {
    const head = el("ch-fill-head"), table = el("ch-fill-table"), f = fillDoc;
    if (!f) { head.innerHTML = ""; table.innerHTML = ""; return; }
    const pages = Math.max(1, Math.ceil(f.rows.length / FILLS_PER_PAGE));
    fillPage = Math.min(fillPage, pages - 1);
    head.innerHTML = "<span>TODAY'S FILLS · " + f.total + " since 00:00 UTC"
      + (f.more ? " (newest " + f.rows.length + " shown)" : "") + "</span>"
      + (pages > 1 ? '<span class="grow"></span><span class="pager"><button id="ch-fill-prev">'
         + "‹ Newer</button><span>page " + (fillPage + 1) + " / " + pages
         + '</span><button id="ch-fill-next">Older ›</button></span>' : "");
    if (pages > 1) {                      // the pager only when there is a second page
      const prev = el("ch-fill-prev"), next = el("ch-fill-next");
      prev.disabled = fillPage <= 0; next.disabled = fillPage >= pages - 1;
      prev.onclick = () => { fillPage = Math.max(0, fillPage - 1); paintFills(); };
      next.onclick = () => { fillPage = Math.min(pages - 1, fillPage + 1); paintFills(); };
    }
    if (!f.rows.length) { table.innerHTML = '<tr><td class="empty">no fills today</td></tr>'; return; }
    let h = "<tr><th>Time</th><th>Market</th><th>Symbol</th><th>Side</th><th>Price</th><th>Size "
      + esc(fillUnit) + "</th><th>Value</th><th>Fee</th><th>Purpose</th></tr>";
    for (const r of f.rows.slice(fillPage * FILLS_PER_PAGE, (fillPage + 1) * FILLS_PER_PAGE)) {
      const pr = precision(r.price || 1);
      const when = r.ts ? new Date(r.ts * 1000).toLocaleTimeString([], { hour12: false }) : "";
      h += "<tr><td>" + esc(when) + "</td><td>" + esc(r.leg) + "</td><td>" + esc(r.symbol)
        + "</td><td>" + sideCell(r.side) + "</td><td>" + fx(r.price, pr) + "</td><td>"
        + fx(r.size, 6) + "</td><td>" + fx(r.value, 2) + "</td><td>" + fx(r.fee, 4)
        + "</td><td>" + esc(r.purpose + (r.maker ? " · " + r.maker : "")) + "</td></tr>";
    }
    table.innerHTML = h;
  }

  function render(doc, fresh) {
    build();
    if (!price) return;
    tz = doc.tz || "";
    F = fmts(tz);
    el("ch-title").textContent = doc.label + "  ·  " + doc.market;
    // a strategy priced off the ATJ Feed: its fair value charts (panel_feed.js)
    // take the candles' place
    el("ch").classList.toggle("-feed", !!doc.feed);
    el("ch").dataset.ws = (msg && msg.ws) || "";
    el("ch").dataset.key = doc.key;
    positions(doc.positions, doc.unit || "");
    vwap(doc.vwap);
    orders(doc.orders, doc.unit || "");
    fills(doc.fills_today, doc.unit || "");
    const last = doc.bars.length ? doc.bars[doc.bars.length - 1].close : 0;
    const pr = precision(last);
    candles.applyOptions({ priceFormat: { type: "price", precision: pr, minMove: Math.pow(10, -pr) } });
    candles.setData(doc.bars);
    drawLines(doc);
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
    if ((doc.lines || []).length && !doc.lines_live) st += "  ·  lines from the last run";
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
    loading = true;
    try { await loadOnce(); } finally { loading = false; }
  }

  async function loadOnce() {
    paintTools();
    const want = { key: msg.key, ws: msg.ws || "", tf: cur.tf, days: String(cur.days) };
    const fresh = want.key !== shownKey || want.tf !== shownTf || want.days !== shownDays;
    if (fresh) el("ch-status").textContent = "loading…";
    const mine = ++seq;
    let doc;
    try {
      const r = await fetch("api/chart?" + new URLSearchParams(want), { cache: "no-store" });
      if (r.status === 401) { location.href = "auth/login"; return; }   // the session ended
      doc = await r.json();
      if (!r.ok) throw new Error(doc.error || ("HTTP " + r.status));
    } catch (e) {
      if (mine === seq) { el("ch-status").textContent = "chart: " + e.message; el("ch-status").className = "err"; later(15000); }
      return;
    }
    if (mine !== seq || !msg || msg.key !== want.key) return;   // overtaken
    shownKey = want.key; shownTf = want.tf; shownDays = want.days;
    try {
      render(doc, fresh);
    } catch (e) {                    // one bad redraw must not stop the polling
      console.error("panel chart: render failed", e);
      el("ch-status").textContent = "chart: " + e.message;
      el("ch-status").className = "err";
    }
    // positions, orders and fills move with every fill: 5 s (a poll is ~10 ms)
    later(doc.fetch && doc.fetch.running ? 3000 : 5000);
  }
})();
