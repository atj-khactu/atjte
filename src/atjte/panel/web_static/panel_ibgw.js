// IB Gateway's screen on the Gateways page (atjte panel --web): the VNC view
// of the virtual display IB Gateway runs on (atjte.panel.ibgw), laid OVER the
// Detail pane's "IB Gateway screen", which the TUI leaves for it.
//
// The TUI says where that pane is through Textual's open_url, as the chart
// does: window.open("atjte-ibgw:<json>"), caught here and never opened:
//   {v: 1, show, up, x, y, w, h, cols, rows}   (cells of the terminal grid)
// The stream is the panel server's /ibgw/vnc websocket (same origin, behind
// the panel's sign-in), relayed to the VNC server on the server's loopback.
// The viewer is noVNC's RFB module, from the server's novnc package.
(function () {
  "use strict";
  const PREFIX = "atjte-ibgw:";
  const RETRY_MS = 3000;
  let msg = null, rfb = null, RFB = null, loading = null, retry = null, wanted = false;

  const prevOpen = window.open;
  window.open = function (url, target, features) {
    if (typeof url === "string" && url.startsWith(PREFIX)) {
      try { onMessage(JSON.parse(decodeURIComponent(url.slice(PREFIX.length)))); }
      catch (e) { console.warn("atjte-ibgw message", e); }
      return null;
    }
    return prevOpen.call(window, url, target, features);
  };

  const el = (id) => document.getElementById(id);
  const here = (path) => new URL(path, document.baseURI);

  function status(text, kind) {
    const s = el("ibgw-status");
    s.textContent = text;
    s.className = kind || "";
  }

  function place() {
    const box = el("ibgw");
    const screen = document.querySelector("#terminal .xterm-screen");
    const closed = document.body.classList.contains("-closed");
    if (!msg || !msg.show || !screen || closed || !msg.cols || !msg.rows) {
      box.hidden = true;
      return;
    }
    const r = screen.getBoundingClientRect();
    const cw = r.width / msg.cols, ch = r.height / msg.rows;
    box.style.left = (r.left + msg.x * cw) + "px";
    box.style.top = (r.top + msg.y * ch) + "px";
    box.style.width = Math.max(0, msg.w * cw) + "px";
    box.style.height = Math.max(0, msg.h * ch) + "px";
    box.hidden = false;
  }

  function onMessage(m) {
    msg = m;
    place();
    const want = !!(m.show && m.up);
    if (want && !wanted) connect();
    if (!want && wanted) disconnect(m.show ? "IB Gateway's screen is not up: Start it" : "");
    if (m.show && !m.up && !rfb) status("IB Gateway's screen is not up: Start it", "dim");
    wanted = want;
  }

  function loadViewer() {
    if (RFB) return Promise.resolve(RFB);
    if (!loading) {
      loading = import(here("ibgw-novnc/core/rfb.js").href)
        .then((mod) => (RFB = mod.default))
        .catch((e) => { loading = null; throw e; });
    }
    return loading;
  }

  function connect() {
    clearTimeout(retry);
    status("connecting to IB Gateway's screen…", "dim");
    loadViewer().then((R) => {
      if (!msg || !msg.show || !msg.up || rfb) return;
      const u = here("ibgw/vnc");
      u.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      const view = el("ibgw-view");
      view.textContent = "";
      rfb = new R(view, u.href, { wsProtocols: ["binary"] });
      rfb.scaleViewport = true;
      rfb.resizeSession = false;
      rfb.background = "#1a1a1a";
      rfb.addEventListener("connect", () => status("● live", "live"));
      rfb.addEventListener("disconnect", (e) => {
        rfb = null;
        if (!wanted) return;
        status(e.detail && e.detail.clean ? "disconnected: reconnecting…"
          : "lost the screen: reconnecting…", "stale");
        retry = setTimeout(connect, RETRY_MS);
      });
    }).catch((e) => {
      status("the viewer did not load (" + e + "): is the novnc package installed?", "err");
    });
  }

  function disconnect(why) {
    clearTimeout(retry);
    if (rfb) { const r = rfb; rfb = null; try { r.disconnect(); } catch (e) { /* gone */ } }
    status(why || "", "dim");
  }

  function build() {
    const box = el("ibgw");
    // keys typed into the screen belong to it, not to the TUI under it
    for (const t of ["keydown", "keyup", "keypress"]) box.addEventListener(t, (e) => e.stopPropagation());
    window.addEventListener("resize", place);
    new MutationObserver(place).observe(document.body, { attributes: true, attributeFilter: ["class"] });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", build);
  else build();
})();
