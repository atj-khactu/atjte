// Copy to the clipboard from the TUI (atjte panel --web): a terminal's own
// clipboard never reaches the browser, so the panel sends the text the way
// the chart sends its place: window.open("atjte-copy:<url-encoded text>"),
// caught here and never opened. Only text meant to be copied comes this way
// (a gateway's PUBLIC key), never a secret.
//
// The Clipboard API needs a secure context (https, or localhost): over the
// tailnet's plain http the older execCommand("copy") does it, inside the
// click's user activation. If the browser refuses both, the text is shown
// selected in a small box, for Ctrl+C.
(function () {
  "use strict";
  const PREFIX = "atjte-copy:";

  const prevOpen = window.open;
  window.open = function (url, target, features) {
    if (typeof url === "string" && url.startsWith(PREFIX)) {
      try { copy(decodeURIComponent(url.slice(PREFIX.length))); }
      catch (e) { console.warn("atjte-copy", e); }
      return null;
    }
    return prevOpen.call(window, url, target, features);
  };

  function legacy(text) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0";
    const keep = document.activeElement;
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    ta.remove();
    if (keep && keep.focus) keep.focus();
    return ok;
  }

  function copy(text) {
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).catch(() => { if (!legacy(text)) show(text); });
      return;
    }
    if (!legacy(text)) show(text);
  }

  // the fallback: the text selected in a box over the page, Esc or Close shuts it
  function show(text) {
    let box = document.getElementById("copy-box");
    if (!box) {
      box = document.createElement("div");
      box.id = "copy-box";
      box.innerHTML =
        '<div class="copy-head"><span>The browser would not copy it: press Ctrl+C</span>' +
        '<button type="button">Close</button></div><textarea readonly spellcheck="false"></textarea>';
      document.body.appendChild(box);
      const close = () => { box.style.display = "none"; };
      box.querySelector("button").addEventListener("click", close);
      box.addEventListener("keydown", (e) => {
        e.stopPropagation();                 // never the TUI's keys
        if (e.key === "Escape") close();
      });
      box.addEventListener("keyup", (e) => e.stopPropagation());
      box.addEventListener("keypress", (e) => e.stopPropagation());
    }
    const ta = box.querySelector("textarea");
    ta.value = text;
    ta.rows = Math.min(12, text.split("\n").length + 1);
    box.style.display = "block";
    ta.focus();
    ta.select();
  }
})();
