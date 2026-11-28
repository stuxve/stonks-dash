/* stonks-dash — Bonds tab: government and corporate bonds Trade Republic sells (app/bonds.py, /api/bonds).
 * Search, filter and sort; details and live prices fill in over a few seconds; the yield is to maturity if you
 * bought at TR's ask now (at its last price while the venue is closed). Needs Trade Republic connected. */
window.StonksBonds = function (ctx) {
  "use strict";
  const { api, esc, $ } = ctx;
  const el = $("#view-bonds");
  const S = { q: "", page: 1, items: [], hasMore: false, total: null, kind: "all", ccy: "all", mat: "all",
              sort: "ytm", dir: -1, timer: null, seq: 0, err: null, connected: true };
  const MAT = { all: [0, 1e9], "0-1": [0, 1], "1-3": [1, 3], "3-7": [3, 7], "7-15": [7, 15], "15+": [15, 1e9] };
  const pct = (v, d = 2) => (v == null ? "—" : `${v.toFixed(d)} %`);
  const fmtDate = (s) => (s ? new Date(`${s}T12:00:00`).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }) : "—");

  el.innerHTML = `
    <div class="toolbar bonds-bar">
      <input id="bd-q" class="filter" type="search" placeholder="Search bonds — issuer, country or ISIN (e.g. Spain, Bund, Telefónica)" autocomplete="off">
      <span class="seg" id="bd-kind"><button data-v="all" class="active">All</button><button data-v="government">Government</button><button data-v="corporate">Corporate</button></span>
      <label class="ctl">Currency <select id="bd-ccy"><option value="all">All</option></select></label>
      <label class="ctl">Maturity <select id="bd-mat"><option value="all">Any</option><option value="0-1">Under 1 year</option><option value="1-3">1–3 years</option><option value="3-7">3–7 years</option><option value="7-15">7–15 years</option><option value="15+">15+ years</option></select></label>
      <label class="ctl">Sort <select id="bd-sort"><option value="ytm">Yield</option><option value="years">Maturity</option><option value="coupon">Coupon</option><option value="name">Name</option></select></label>
    </div>
    <p class="hint bd-note">Bonds Trade Republic sells. <b>Yield</b> = yield to maturity if you bought now at TR's ask price (at its last price while the venue is closed), coupons reinvested at the same rate, before taxes and fees. Prices are in % of the face value.</p>
    <div id="bd-msg"></div>
    <div class="table-wrap"><table class="grid bonds-table"><thead><tr>
      <th>Bond</th><th>Type</th><th class="num">Coupon</th><th class="num">Maturity</th><th class="num">Price</th><th class="num">Yield</th><th>Ccy</th>
    </tr></thead><tbody id="bd-body"></tbody></table></div>
    <div id="bd-list" class="bd-list"></div>
    <div class="bd-more"><button id="bd-more" class="btn ghost" hidden>Load more</button><span id="bd-count" class="hint"></span></div>`;

  async function load(reset = false) {
    if (reset) { S.page = 1; S.items = []; }
    const my = ++S.seq;
    try {
      const pages = [];
      for (let p = 1; p <= S.page; p++) {
        const d = await api(`/api/bonds?q=${encodeURIComponent(S.q)}&page=${p}`);
        if (my !== S.seq) return;
        S.connected = d.connected;
        if (!d.connected) break;
        pages.push(d);
      }
      S.err = null;
      S.items = pages.flatMap((d) => d.items);
      S.hasMore = pages.length ? pages[pages.length - 1].has_more : false;
      S.total = pages.length ? pages[0].total : null;
    } catch (e) { if (my === S.seq) S.err = e.message; }
    draw();
  }

  function shown() {
    const [lo, hi] = MAT[S.mat];
    let xs = S.items.filter((b) => (S.kind === "all" || b.kind === S.kind) && (S.ccy === "all" || b.currency === S.ccy)
      && (S.mat === "all" || (b.years != null && b.years >= lo && b.years < hi)));
    const k = S.sort, dir = k === "name" ? 1 : k === "years" ? 1 : -1;
    xs = xs.slice().sort((a, b) => {
      const x = k === "name" ? (a.name || "") : a[k], y = k === "name" ? (b.name || "") : b[k];
      if (x == null && y == null) return 0;
      if (x == null) return 1;
      if (y == null) return -1;
      return (typeof x === "string" ? x.localeCompare(y) : x - y) * dir;
    });
    return xs;
  }

  function draw() {
    const msg = $("#bd-msg");
    if (!S.connected) {
      msg.innerHTML = `<div class="empty">Connect Trade Republic to see the bonds it sells: <button class="btn primary xs" id="bd-tr">Open Trade Republic</button></div>`;
      $("#bd-tr").addEventListener("click", () => $("#tr-btn").click());
      $("#bd-body").innerHTML = ""; $("#bd-more").hidden = true; $("#bd-count").textContent = "";
      return;
    }
    msg.innerHTML = S.err ? `<div class="error">${esc(S.err)}</div>` : "";
    // currencies offered by what's loaded
    const ccys = [...new Set(S.items.map((b) => b.currency).filter(Boolean))].sort();
    const sel = $("#bd-ccy"), cur = S.ccy;
    if (sel.dataset.list !== ccys.join()) {                       // only when the choices change (keeps an open menu)
      sel.dataset.list = ccys.join();
      sel.innerHTML = `<option value="all">All</option>${ccys.map((c) => `<option ${c === cur ? "selected" : ""}>${esc(c)}</option>`).join("")}`;
    }
    const xs = shown();
    $("#bd-body").innerHTML = xs.map((b) => {
      const spread = b.bid && b.ask ? `bid ${b.bid.toFixed(3)} · ask ${b.ask.toFixed(3)}` : "";
      return `<tr>
        <td class="bd-name"><b>${esc(b.name || b.isin)}</b><div class="sub">${esc([b.issuer, b.isin, b.rating ? `rating ${b.rating}` : ""].filter(Boolean).join(" · "))}</div></td>
        <td>${b.loading ? '<span class="muted-t">…</span>' : `<span class="pill bd-${esc(b.kind || "")}">${b.kind === "government" ? "Gov." : b.kind === "corporate" ? "Corp." : "—"}</span>`}</td>
        <td class="num">${b.coupon == null ? (b.loading ? "…" : "—") : pct(b.coupon, b.coupon % 1 ? 3 : 2)}</td>
        <td class="num">${fmtDate(b.maturity)}<div class="sub">${b.years != null ? `${b.years.toFixed(1)} y` : ""}${b.next_coupon && b.coupon ? ` · next coupon ${fmtDate(b.next_coupon)}` : ""}</div></td>
        <td class="num" title="${esc(spread)}">${b.price != null ? `${b.price.toFixed(3)} %` : '<span class="muted-t">…</span>'}</td>
        <td class="num"><b class="${b.ytm == null ? "" : b.ytm >= 0 ? "up" : "down"}">${pct(b.ytm)}</b>${b.ytm != null && b.ytm_at === "last" ? '<div class="sub">at last price</div>' : ""}</td>
        <td>${esc(b.currency || "—")}</td></tr>`;
    }).join("") || `<tr><td colspan="7" class="empty">${S.items.length ? "No bond matches these filters." : S.q ? "No bonds found." : "Loading…"}</td></tr>`;
    // phones: one card per bond, yield on the right
    $("#bd-list").innerHTML = xs.map((b) => `<div class="bd-card">
        <div class="bd-c-main"><b>${esc(b.name || b.isin)}</b>
          <span class="sub">${b.kind ? `<span class="pill bd-${esc(b.kind)}">${b.kind === "government" ? "Gov." : "Corp."}</span> ` : ""}${esc(b.issuer || b.isin)}</span>
          <span class="sub">${b.coupon != null ? `coupon ${pct(b.coupon, b.coupon % 1 ? 3 : 2)} · ` : ""}${b.maturity ? `${fmtDate(b.maturity)}${b.years != null ? ` (${b.years.toFixed(1)} y)` : ""}` : ""}</span></div>
        <div class="bd-c-num"><b class="${b.ytm == null ? "" : b.ytm >= 0 ? "up" : "down"}">${pct(b.ytm)}</b>
          <span class="sub">${b.price != null ? `${b.price.toFixed(2)} %` : "…"} · ${esc(b.currency || "")}</span></div></div>`).join("");
    $("#bd-more").hidden = !S.hasMore;
    const pend = S.items.filter((b) => b.loading).length;
    $("#bd-count").textContent = `${xs.length} of ${S.items.length} loaded${S.total ? ` (${S.total} in all)` : ""}${pend ? ` · fetching details for ${pend}…` : ""}`;
  }

  let qt = null;
  $("#bd-q").addEventListener("input", (e) => { clearTimeout(qt); qt = setTimeout(() => { S.q = e.target.value.trim(); load(true); }, 400); });
  $("#bd-kind").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-v]"); if (!b) return;
    S.kind = b.dataset.v;
    $("#bd-kind").querySelectorAll("button").forEach((x) => x.classList.toggle("active", x === b));
    draw();
  });
  $("#bd-ccy").addEventListener("change", (e) => { S.ccy = e.target.value; draw(); });
  $("#bd-mat").addEventListener("change", (e) => { S.mat = e.target.value; draw(); });
  $("#bd-sort").addEventListener("change", (e) => { S.sort = e.target.value; draw(); });
  $("#bd-more").addEventListener("click", () => { S.page += 1; load(); });

  // prices and details arrive over a few seconds: refresh every 4 s while the tab is open
  function show() {
    load(!S.items.length);
    clearInterval(S.timer);
    S.timer = setInterval(() => { if (!document.hidden && !el.hidden) load(); }, 4000);
  }
  function hide() { clearInterval(S.timer); }
  return { show, hide, load };
};
