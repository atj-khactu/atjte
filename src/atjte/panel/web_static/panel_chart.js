// The Strategy Panel's chart (atjte panel --web): a TradingView Lightweight
// Chart laid OVER the Overview's right half, which the TUI leaves for it.
//
// EMBEDDED (a page with no terminal: the web panel, web.html): #ch sits in the
// page's own flow, the page says what to show through window.atjChart
// (show(key, ws, view) / hide()), and no click or focus goes to a terminal.
//
// The TUI (atjte.panel.app) says where that half is and which strategy is
// highlighted through Textual's open_url — textual-serve hands it to this
// page as window.open("atjte-panel:<json>"), caught here and never opened:
//   {v: 1, show, key, view, x, y, w, h, cols, rows}   (cells of the terminal grid;
//   view "chart": the price chart, "pnl": the PnL by day)
// The data is the panel server's /api/chart (same origin): the strategy's
// candles (through its gateway, cached), its fills as arrows, its PnL by day.
// The PnL tab: three charts, the daily PnL, the cumulative PnL and the NAV
// at each midnight, from the account's NAV net of transfers where its
// gateway keeps one (else the realized PnL of the fills), in USD or EUR.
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

  //: no terminal on the page: the chart is the page's own (window.atjChart)
  const EMBED = !document.getElementById("terminal");
  let msg = null;                       // the TUI's last word
  const cur = { tf: "1h", days: 30, ccy: "USD" };   // the chart's own choice
  let shownKey = null, shownTf = null, shownDays = null;
  let timer = null, seq = 0, loading = false;
  let price = null, candles = null, marks = null, pnl = null, hist = null, cum = null;
  let cumc = null, navc = null, navs = null, navNow = null, pnlDoc = null;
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

  // the embedding page's word: the same message the TUI sends, without a place
  window.atjChart = {
    show(key, ws, view) {
      onMessage({ v: 1, show: !!key, key: key || "", ws: ws || "", view: view === "pnl" ? "pnl" : "chart" });
    },
    hide() { onMessage({ v: 1, show: false }); },
  };

  function el(id) { return document.getElementById(id); }
  // the spinner over the chart while a new strategy's data loads: on while
  // any of the scripts (this one, panel_chart.js / panel_feed.js) waits
  const spinning = window.atjChartBusy || (window.atjChartBusy = new Set());
  function spin(who, on) {
    if (on) spinning.add(who); else spinning.delete(who);
    const s = document.getElementById("ch-spin");
    if (s) s.hidden = !spinning.size;
  }

  function onMessage(m) {
    const was = msg && msg.view;
    msg = m;
    place();
    if (m.show && m.view !== was) viewChanged();
    if (!m.show) { stop(); return; }
    if (m.key !== shownKey) {
      shownKey = null;
      // the key at once, so the fair value charts (panel_feed.js) fetch theirs
      // beside this one's, not after it (2026-12-16: one after the other)
      if (m.key) {
        spin("chart", true);
        const ws = m.ws || "";
        if (el("ch").dataset.ws !== ws) el("ch").dataset.ws = ws;
        if (el("ch").dataset.key !== m.key) el("ch").dataset.key = m.key;
      }
      load();
    }
    // shown again after a hide (a dialog, another screen): the hide stopped
    // the polling, and the same strategy is no reason for a reload: restart it
    else if (!timer && !loading) load();
  }

  function place() {
    const box = el("ch");
    if (EMBED) {                          // in the page's flow: shown or not, that is all
      box.hidden = !(msg && msg.show);
      if (box.hidden) return;
      build();
      box.classList.toggle("-view-chart", msg.view !== "pnl");
      box.classList.toggle("-view-pnl", msg.view === "pnl");
      return;
    }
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
      for (const c of (msg && msg.view === "pnl" ? [pnl, cumc, navc] : [price])) c.timeScale().fitContent();
      alignSoon();
    }, 0);
  }
  window.addEventListener("resize", place);
  new MutationObserver(place).observe(document.body, { attributes: true,
                                                        attributeFilter: ["class"] });

  // the chart takes the mouse; the keys go back to the TUI after each click
  function refocus() {
    if (EMBED) return;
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

    const dayChart = (id) => L.createChart(el(id), base({
      timeScale: { borderColor: C.border, timeVisible: false,
                   tickMarkFormatter: (t, type) => ticks(FU)(t, Math.min(type, 2)) },
      localization: { timeFormatter: (t) => FU.day.format(new Date(t * 1000)) },
    }));
    const money2 = { type: "price", precision: 2, minMove: 0.01 };
    pnl = dayChart("ch-pnl");                      // 1: the daily PnL
    hist = pnl.addSeries(L.HistogramSeries, { priceLineVisible: false, lastValueVisible: false,
                                              priceFormat: money2 });
    cumc = dayChart("ch-cum");                     // 2: the cumulative PnL
    cum = cumc.addSeries(L.LineSeries, { color: C.amber, lineWidth: 2, priceLineVisible: false,
                                         priceFormat: money2 });
    navc = dayChart("ch-nav");                     // 3: the NAV at each midnight
    navs = navc.addSeries(L.LineSeries, { color: C.green, lineWidth: 2, priceLineVisible: false,
                                          pointMarkersVisible: true, priceFormat: money2 });
    // today's NAV now, beside its midnight figure (amber: the second series)
    navNow = navc.addSeries(L.LineSeries, { color: C.amber, lineWidth: 2, pointMarkersVisible: true,
                                            pointMarkersRadius: 4, priceLineVisible: true,
                                            priceLineStyle: 2, priceLineColor: C.amber,
                                            title: "now", priceFormat: money2 });
    for (const c of [pnl, cumc, navc]) c.subscribeCrosshairMove((p) => pnlLegend(p && p.time));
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
    const ccys = seg("the PnL in");
    ccys.classList.add("-ccy");          // the PnL tab's only
    ["USD", "EUR"].forEach((c) => ccys.appendChild(tool(c, () => cur.ccy === c,
                                                        () => { cur.ccy = c; })));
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
      if (EMBED || e.button !== 0 || control(e)) return;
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
    // realized, fees and funding cover every fill on file, not the day: say
    // since when (2026-12-17: read against the header's day PnL)
    const t0 = (p.totals || {}).since;
    const since = t0 ? new Date(t0 * 1000) : null;
    const sinceTxt = since ? ' <span class="dim">· realized, fees, funding since '
      + since.toLocaleDateString(undefined, { day: "numeric", month: "short" }) + " "
      + since.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }) + "</span>" : "";
    head.innerHTML = "POSITIONS · " + (p.live ? '<span class="live">live</span>'
      : '<span class="stale">bot stopped: sizes from the fills on file, no mark</span>') + sinceTxt;
    let h = "<tr><th>Market</th><th>Symbol</th><th>Size " + esc(unit) + "</th><th>Avg entry</th>"
      + "<th>Mark</th><th>Value</th><th>uPnL</th><th>Realized</th><th>Fees</th><th>Funding</th></tr>";
    for (const r of p.rows) {
      const pr = precision(r.mark || r.avg || 1);
      h += "<tr><td>" + esc(r.leg) + "</td><td>" + esc(r.symbol) + "</td><td>" + size(r.size)
        + "</td><td>" + num(r.avg, pr) + "</td><td>" + num(r.mark, pr) + "</td><td>"
        + num(r.value, 2) + "</td><td>" + money(r.upnl) + "</td><td>" + money(r.realized)
        + "</td><td>" + fee(r.fees) + "</td><td>" + money(r.funding) + "</td></tr>";
    }
    const t = p.totals || {};
    h += '<tr class="total"><td>Total</td><td></td><td>'
      + (t.net_size === null || t.net_size === undefined ? '<span class="dim">—</span>' : size(t.net_size))
      + "</td><td></td><td></td><td>" + num(t.value, 2)
      + (t.gross !== null && t.gross !== undefined && p.rows.length > 1
         ? ' <span class="dim">(gross ' + n(t.gross, 2) + ")</span>" : "")
      + "</td><td>" + money(t.upnl) + "</td><td>" + money(t.realized) + "</td><td>"
      + fee(t.fees) + "</td><td>" + money(t.funding) + "</td></tr>";
    table.innerHTML = h;
    alignSoon();
  }

  // a spot maker's two currencies in place of positions (its type's
  // "holdings": "assets"): the account's balances, valued in the quote currency
  function assets(a) {
    const head = el("ch-pos-head"), table = el("ch-pos-table");
    const ageTxt = (s) => s < 60 ? s.toFixed(0) + "s" : s < 3600 ? (s / 60).toFixed(0) + " min"
      : (s / 3600).toFixed(1) + " h";
    head.innerHTML = "ASSETS · " + esc(a.gateway) + " · " + esc(a.account) + " · "
      + (a.live ? '<span class="live">live</span>'
        : '<span class="stale">balances ' + (a.age_s == null ? "not read" : ageTxt(a.age_s) + " old")
          + "</span>")
      + (a.mark ? "" : ' <span class="dim">· no mark: the bot is stopped</span>');
    const q = esc(a.quote);
    const num = (v, d) => (v === null || v === undefined) ? dash : n(v, d);
    const pct = (v) => (v === null || v === undefined) ? dash : n(100 * v, 1) + "%";
    let h = "<tr><th>Asset</th><th>Total</th><th>Free</th><th>In orders</th><th>Mark " + q
      + "</th><th>Value " + q + "</th><th>Share</th></tr>";
    for (const r of a.rows) {
      const isQuote = r.ccy === a.quote;
      h += "<tr><td>" + esc(r.ccy) + "</td><td>" + num(r.total, 2) + "</td><td>" + num(r.free, 2)
        + "</td><td>" + (r.used ? n(r.used, 2) : dash) + "</td><td>"
        + (isQuote ? '<span class="dim">1</span>' : num(a.mark, precision(a.mark || 1)))
        + "</td><td>" + num(r.value, 2) + "</td><td>" + pct(r.share) + "</td></tr>";
    }
    h += '<tr class="total"><td>Total</td><td></td><td></td><td></td><td></td><td>'
      + num(a.totals.value, 2) + "</td><td></td></tr>";
    // the whole account's NAV today, net of the money moved in or out
    const d = a.nav_day;
    if (d && d.nav != null) {
      const sig = (x) => (x === null || x === undefined) ? dash
        : '<span class="' + (x >= 0 ? "pos" : "neg") + '">' + (x >= 0 ? "+" : "−") + n(Math.abs(x), 2) + "</span>";
      const since = d.midnight ? "00:00 UTC"
        : new Date(d.since * 1000).toISOString().slice(11, 16) + " UTC (the gateway started then)";
      const fl = d.flows || [];
      const flTxt = fl.length ? fl.length + " transfer" + (fl.length > 1 ? "s" : "") + " net " + sig(d.flows_net)
        : "no transfers";
      h += '<tr class="nav"><td colspan="7">NAV today ' + sig(d.pnl) + " " + esc(d.currency)
        + ' <span class="dim">= NAV ' + n(d.nav, 2) + " − " + n(d.nav0, 2) + " at " + since
        + " − " + "</span>" + flTxt
        + (d.flows_error ? ' <span class="stale">· transfers not read: ' + esc(d.flows_error) + "</span>" : "")
        + (d.unpriced && d.unpriced.length ? ' <span class="stale">· not priced: ' + esc(d.unpriced.join(", ")) + "</span>" : "")
        + "</td></tr>";
    }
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
    head.innerHTML = "VWAP · sizes in " + unit + ", prices in " + q
      + ' · <span class="dim">gain = sell VWAP − buy VWAP (per ' + unit + "), spread = sell VWAP / buy VWAP − 1</span>";
    let h = "<tr><th>Period</th><th>Fills</th><th>Bought</th><th>Buy VWAP</th><th>Sold</th>"
      + "<th>Sell VWAP</th><th>Net size</th><th>VWAP gain</th><th>Spread</th></tr>";
    for (const r of v.rows) {
      const inactive = !r.fills;
      h += "<tr" + (inactive ? ' class="dim"' : "") + "><td>" + esc(r.label) + "</td><td>" + r.fills
        + "</td><td>" + (r.buy_size ? kM(r.buy_size) : dash) + "</td><td>" + fx(r.buy_vwap, pr)
        + "</td><td>" + (r.sell_size ? kM(r.sell_size) : dash) + "</td><td>" + fx(r.sell_vwap, pr)
        + "</td><td>" + (r.fills ? '<span class="' + (r.net_size > 0 ? "pos" : r.net_size < 0 ? "neg" : "") + '">'
          + (r.net_size > 0 ? "+" : "") + kM(r.net_size) + "</span>" : dash) + "</td><td>"
        // the average gain a unit: bought at the buy VWAP, sold at the sell VWAP
        + (r.buy_vwap && r.sell_vwap ? signedCell(r.sell_vwap - r.buy_vwap, pr) : dash) + "</td><td>"
        + (r.spread_bps === null || r.spread_bps === undefined ? dash : signedCell(r.spread_bps, 2) + " bps")
        + "</td></tr>";
    }
    table.innerHTML = h;
  }
  const fx = (v, d) => (v === null || v === undefined) ? dash : n(v, d);
  // a size or a volume in thousands or millions: 950k, 8.88M
  const kM = (v) => {
    if (v === null || v === undefined) return dash;
    const a = Math.abs(v), s = v < 0 ? "−" : "";
    return a >= 1e6 ? s + n(a / 1e6, 2) + "M" : a >= 1e3 ? s + n(a / 1e3, a >= 1e5 ? 0 : 1) + "k" : s + n(a, 0);
  };

  // the day's risk limits: each one, where today stands, what is left before
  // it trips, and a bar of the share used (amber from 75 %, red when reached)
  function risk(r) {
    const head = el("ch-risk-head"), table = el("ch-risk-table");
    if (!r || !r.rows || !r.rows.length) { head.innerHTML = ""; table.innerHTML = ""; return; }
    const ccy = esc(r.ccy || "");
    const stop = r.disabled || r.halted;
    head.innerHTML = "RISK LIMITS · today" + (r.day ? " (" + esc(r.day) + ")" : "")
      + (stop ? ' · <span class="neg">' + esc(r.disabled || r.halted) + "</span>"
              : ' · <span class="dim">amounts in ' + ccy + "</span>");
    let h = "<tr><th>Limit</th><th>Now</th><th>Max</th><th>Left</th><th>Used</th><th></th><th>Note</th></tr>";
    for (const x of r.rows) {
      const pct = x.used_pct, d = /Volume/.test(x.name) ? 0 : 2;
      const cls = pct === null || pct === undefined ? "" : pct >= 100 ? "hit" : pct >= 75 ? "warn" : "";
      const w = pct === null || pct === undefined ? 0 : Math.max(0, Math.min(100, pct));
      const amt = d ? (v) => (v === null || v === undefined ? dash : (v < 0 ? "−" : "") + n(Math.abs(v), d))
        : kM;
      const left = x.left === null || x.left === undefined ? dash
        : '<span class="' + (x.left > 0 ? "pos" : "neg") + '">' + amt(x.left) + "</span>";
      h += "<tr><td>" + esc(x.name) + "</td><td>" + amt(x.now) + "</td><td>" + amt(x.limit)
        + "</td><td>" + left + "</td><td>" + (pct === null || pct === undefined ? dash : n(pct, 1) + " %")
        + '</td><td class="rbar-cell"><span class="rbar"><i class="' + cls + '" style="width:' + w + '%"></i></span></td>'
        + '<td class="note">' + esc(x.note || "") + "</td></tr>";
    }
    table.innerHTML = h;
  }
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
    // written only when they change: the fair value charts and the order book
    // start over on a new key (a write of the same one used to blank them)
    const ws = (msg && msg.ws) || "";
    if (el("ch").dataset.ws !== ws) el("ch").dataset.ws = ws;
    if (el("ch").dataset.key !== doc.key) el("ch").dataset.key = doc.key;
    if (doc.assets) assets(doc.assets); else positions(doc.positions, doc.unit || "");
    vwap(doc.vwap);
    risk(doc.risk);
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
    paintPnl(doc);
    if (fresh) for (const c of [price, pnl, cumc, navc]) c.timeScale().fitContent();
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
  // the PnL tab's days, in the chosen currency: from the account's NAV net
  // of transfers (doc.nav), else the fills' realized PnL (no NAV then)
  function pnlDays(doc) {
    const nav = doc.nav && doc.nav.days && doc.nav.days.length ? doc.nav : null;
    if (!nav) {
      return { src: "realized", ccy: "", days: doc.daily.map((d) => ({
        date: d.date, pnl: d.net, cum: d.cum, nav: null })) };
    }
    // a USD figure in EUR: at that day's own rate, else the nearest known
    const rates = nav.days.map((d) => d.usd_per_eur);
    const rateAt = (i) => {
      for (let k = 0; k < rates.length; k++) {
        for (const j of [i - k, i + k]) if (j >= 0 && j < rates.length && rates[j]) return rates[j];
      }
      return null;
    };
    const eur = cur.ccy === "EUR";
    const conv = (v, i) => {
      if (v === null || v === undefined) return null;
      if (!eur) return v;
      const r = rateAt(i);
      return r ? v / r : null;
    };
    let run = 0;
    const days = nav.days.map((d, i) => {
      const p = conv(d.pnl, i);
      run += p || 0;
      return { date: d.date, pnl: p, cum: run, nav: conv(d.nav0, i), midnight: d.midnight,
               since: d.since, live: d.live, flows: conv(d.flows_net, i),
               close: conv(d.nav_close, i) };
    });
    return { src: "nav", ccy: eur ? "EUR" : nav.currency || "USD", days, tz: nav.tz || "UTC",
             noRate: eur && !rates.some((r) => r) };
  }
  function paintPnl(doc) {
    pnlDoc = doc;
    const P = pnlDays(doc);
    const ok = P.days.filter((d) => d.pnl !== null);
    hist.setData(ok.map((d) => ({ time: dayTs(d.date), value: d.pnl,
      color: d.pnl >= 0 ? "rgba(0,255,194,0.55)" : "rgba(255,107,107,0.55)" })));
    cum.setData(ok.map((d) => ({ time: dayTs(d.date), value: d.cum })));
    navs.setData(P.days.filter((d) => d.nav !== null).map((d) => ({ time: dayTs(d.date), value: d.nav })));
    const today = P.days.length ? P.days[P.days.length - 1] : null;
    navNow.setData(today && today.live && today.close !== null && today.close !== undefined
      ? [{ time: dayTs(today.date), value: today.close }] : []);
    daily = new Map(P.days.map((d) => [dayTs(d.date), d]));
    daily.src = P.src; daily.ccy = P.ccy; daily.noRate = P.noRate; daily.tz = P.tz || "UTC";
    el("ch-pnl-empty").hidden = ok.length > 0;
    el("ch-pnl-empty").textContent = P.noRate ? "no EUR rate from the gateway yet: USD only"
      : P.src === "nav" ? "no NAV days yet" : "no realized PnL in this window";
    el("ch-nav-empty").hidden = P.src === "nav";
    pnlLegend(null);
  }
  function pnlLegend(t) {
    const d = t != null ? daily.get(t) : null;
    const day = d || [...daily.values()].pop();
    const ccy = daily.ccy ? " " + daily.ccy : "";
    const col = (v) => (v >= 0 ? C.green : C.red);
    const sig = (v) => v === null || v === undefined ? "—"
      : '<span style="color:' + col(v) + '">' + signed(v) + "</span>";
    const src = daily.src === "nav" ? "NAV change net of deposits and withdrawals"
      : "realized PnL of the fills (the gateway keeps no NAV)";
    if (!day) {
      el("ch-pnl-legend").innerHTML = "DAILY PnL" + ccy + ' · <span class="dim">' + src + "</span>";
      el("ch-cum-legend").innerHTML = "CUMULATIVE PnL" + ccy;
      el("ch-nav-legend").innerHTML = "NAV AT MIDNIGHT" + ccy;
      return;
    }
    el("ch-pnl-legend").innerHTML = "DAILY PnL" + ccy + " · " + day.date + (day.live ? " (so far)" : "")
      + " " + sig(day.pnl)
      + (day.flows ? ' <span class="dim">· transfers ' + signed(day.flows) + " left out</span>" : "")
      + ' · <span class="dim">' + src + "</span>";
    el("ch-cum-legend").innerHTML = "CUMULATIVE PnL" + ccy + " · to " + day.date + " " + sig(day.cum);
    const at = day.nav === null || day.nav === undefined ? "—" : n(day.nav, 2);
    const zone = daily.tz || "UTC";
    const when = day.midnight === false && day.since
      ? ' <span class="stale">at ' + formatter(zone, { hour: "2-digit", minute: "2-digit" })
          .format(new Date(day.since * 1000))
        + " " + esc(zone) + ": the gateway started then, not at midnight</span>"
      : day.nav !== null && day.nav !== undefined ? ' <span class="dim">at 00:00 ' + esc(zone) + "</span>" : "";
    el("ch-nav-legend").innerHTML = "NAV AT MIDNIGHT" + ccy + " · " + day.date + " " + at + when
      + (day.live && day.close
        ? ' · <span style="color:' + C.amber + '">now ' + n(day.close, 2) + "</span>"
          + (day.nav !== null && day.nav !== undefined ? " " + sig(day.close - day.nav) : "")
        : "");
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
    if (fresh) { el("ch-status").textContent = "loading…"; spin("chart", true); }
    const mine = ++seq;
    let doc;
    try {
      const r = await fetch("api/chart?" + new URLSearchParams(want), { cache: "no-store" });
      if (r.status === 401) { location.href = "auth/login"; return; }   // the session ended
      doc = await r.json();
      if (!r.ok) throw new Error(doc.error || ("HTTP " + r.status));
    } catch (e) {
      if (mine === seq) { spin("chart", false); el("ch-status").textContent = "chart: " + e.message; el("ch-status").className = "err"; later(15000); }
      return;
    }
    if (mine !== seq || !msg || msg.key !== want.key) return;   // overtaken
    spin("chart", false);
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
