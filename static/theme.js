/* stonks-dash — light / dark theme.
   Loaded in <head> before anything paints, so the page never flashes the wrong theme.
   Preference ("auto" follows the phone / OS setting, or "light" / "dark") lives in this browser's localStorage. */
(function () {
  "use strict";
  const KEY = "stonks.theme";
  const ORDER = { auto: "light", light: "dark", dark: "auto" };
  const LABEL = { auto: "Theme: automatic (follows the system)", light: "Theme: light", dark: "Theme: dark" };
  const ICON = {
    light: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>',
    dark: '<svg viewBox="0 0 24 24"><path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"/></svg>',
    auto: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8.5"/><path d="M12 3.5v17a8.5 8.5 0 0 0 0-17z" fill="currentColor" stroke="none"/></svg>',
  };
  const root = document.documentElement;
  const mq = window.matchMedia ? matchMedia("(prefers-color-scheme: dark)") : { matches: false };
  let pref = "auto";
  try { pref = localStorage.getItem(KEY) || "auto"; } catch {}
  if (!ORDER[pref]) pref = "auto";

  const resolved = () => (pref === "auto" ? (mq.matches ? "dark" : "light") : pref);
  const css = (v) => getComputedStyle(root).getPropertyValue(v).trim();

  function paintButton() {
    const b = document.getElementById("theme-btn");
    if (!b) return;
    b.innerHTML = ICON[pref];
    b.title = `${LABEL[pref]} — click to change`;
    b.setAttribute("aria-label", LABEL[pref]);
  }
  function apply(notify) {
    const t = resolved();
    root.dataset.theme = t;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = t === "dark" ? "#0B0F17" : "#FFFFFF";
    paintButton();
    if (notify) {
      // charts drawn with JS read their colours from the theme: redraw them
      dispatchEvent(new CustomEvent("stonks:theme", { detail: t }));
      dispatchEvent(new Event("resize"));
    }
  }

  window.StonksTheme = {
    get pref() { return pref; },
    get current() { return resolved(); },
    set(p) { pref = ORDER[p] ? p : "auto"; try { localStorage.setItem(KEY, pref); } catch {} apply(true); },
    cycle() { this.set(ORDER[pref]); },
    css,
    /** a translucent "ink" colour that reads on the current background (white on dark, slate on light) */
    ink: (a) => `rgba(${css("--ink-rgb") || "255,255,255"},${a})`,
  };

  if (mq.addEventListener) mq.addEventListener("change", () => { if (pref === "auto") apply(true); });
  apply(false);
  document.addEventListener("DOMContentLoaded", () => {
    paintButton();
    const b = document.getElementById("theme-btn");
    if (b) b.addEventListener("click", () => window.StonksTheme.cycle());
  });
})();
