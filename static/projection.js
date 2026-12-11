/* stonks-dash — Portfolio → Projection: Monte Carlo of the portfolio 10–15 years out (app/projection.py).
 * 10 000 scenarios from real monthly history (12-month blocks, so crashes and streaks stay in), with the trend set
 * by your expected returns instead of the last few years. Not a forecast: how wide the range is. */
window.StonksProjection = function (ctx) {
  "use strict";
  const { api, esc, base, fmtMoney, $ } = ctx;
  const el = $("#p-sub-projection");
  const CLS = ["Equity", "Bonds", "Commodities", "Crypto"];
  const LABEL = { Equity: "Stocks & equity ETFs", Bonds: "Bonds", Commodities: "Commodities & gold", Crypto: "Crypto" };
  let D = null, R = null, seq = 0, t = null, loaded = false;
  const cfg = { years: 15, monthly: 0, growth: 0, target: null, inflation: 2, real: true, mix: null, mu: null };

  el.innerHTML = `
    <div class="pj-form">
      <label class="field">Horizon<span class="row pj-row"><span class="seg" id="pj-years"><button data-v="10">10 y</button><button data-v="12">12 y</button><button data-v="15">15 y</button></span>
        <input id="pj-years-n" type="number" min="1" max="40" step="1" title="Any number of years"></span></label>
      <label class="field">Put in every month (${esc(base())})<input id="pj-monthly" type="number" min="0" step="10"></label>
      <label class="field">…raised each year by (%)<input id="pj-growth" type="number" min="-10" max="25" step="0.5"></label>
      <label class="field">Target (optional)<input id="pj-target" type="number" min="0" step="1000" placeholder="e.g. 100000"></label>
      <label class="field">Show amounts<span class="seg" id="pj-real"><button data-v="1">In today's money</button><button data-v="0">Nominal</button></span></label>
      <label class="field">Inflation (% a year)<input id="pj-infl" type="number" min="0" max="15" step="0.1"></label>
    </div>
    <details class="pj-assume"><summary>Mix and expected returns</summary>
      <div class="table-wrap"><table class="grid pj-mix"><thead><tr><th>Asset class</th><th class="num">Today</th><th class="num">Mix used (%)</th>
        <th class="num">Expected return (% a year)</th><th class="num">Past volatility</th><th>History from</th></tr></thead><tbody id="pj-mix"></tbody></table></div>
      <p class="hint">Expected returns are nominal, before taxes and fees; the defaults are prudent long-run figures, not your holdings' recent run. Volatility, crashes and how the classes move together come from history: your holdings, with gaps filled by long indices (S&amp;P 500, US bonds, commodities, Bitcoin), converted to ${esc(base())}. <button class="linkbtn" id="pj-reset">Back to today's mix and defaults</button></p>
    </details>
    <div id="pj-msg"></div>
    <div class="kpis small" id="pj-kpis"></div>
    <div class="chart-card"><div class="chart-legend" id="pj-legend"></div><div id="pj-chart" class="chart pj-chart"></div></div>
    <div id="pj-years-p"></div>
    <p class="hint pj-note" id="pj-note"></p>`;

  const num = (id) => { const v = $(id).value.trim(); return v === "" ? null : +v; };
  function fill() {
    $("#pj-years-n").value = cfg.years;
    el.querySelectorAll("#pj-years button").forEach((b) => b.classList.toggle("active", +b.dataset.v === cfg.years));
    $("#pj-monthly").value = cfg.monthly ?? 0;
    $("#pj-growth").value = cfg.growth ?? 0;
    $("#pj-target").value = cfg.target ?? "";
    $("#pj-infl").value = cfg.inflation ?? 2;
    el.querySelectorAll("#pj-real button").forEach((b) => b.classList.toggle("active", (b.dataset.v === "1") === !!cfg.real));
    $("#pj-infl").disabled = !cfg.real;
    const mix = cfg.mix || D.mix, mu = { ...D.mu, ...(cfg.mu || {}) };
    $("#pj-mix").innerHTML = CLS.map((c) => `<tr><td><b>${LABEL[c]}</b>${D.holdings[c]?.length ? `<div class="sub">${esc(D.holdings[c].slice(0, 6).join(", "))}${D.holdings[c].length > 6 ? "…" : ""}</div>` : ""}</td>
      <td class="num">${(D.mix[c] || 0).toFixed(1)} %</td>
      <td class="num"><input class="pj-w" data-c="${c}" type="number" min="0" max="100" step="1" value="${Math.round((mix[c] || 0) * 10) / 10}"></td>
      <td class="num"><input class="pj-mu" data-c="${c}" type="number" min="-20" max="40" step="0.5" value="${mu[c]}"></td>
      <td class="num">${D.vol[c] != null ? `${D.vol[c]} %` : "—"}</td><td>${D.since[c] || "—"}</td></tr>`).join("");
  }

  async function load(silent = false) {
    if (loaded && silent && D?.base === base()) return;           // reload only for another base currency
    try { D = await api(`/api/projection/defaults?base=${base()}`); }
    catch (e) { $("#pj-msg").innerHTML = `<div class="error">${esc(e.message)}</div>`; return; }
    const s = D.saved || {};
    Object.assign(cfg, { years: s.years ?? 15, monthly: s.monthly ?? D.monthly_guess ?? 0, growth: s.growth ?? 0, target: s.target ?? null,
                         inflation: s.inflation ?? 2, real: s.real ?? true, mix: s.mix || null, mu: s.mu || null });
    loaded = true;
    fill();
    run();
  }

  function read() {
    cfg.years = Math.max(1, Math.min(40, Math.round(num("#pj-years-n") || 15)));
    cfg.monthly = Math.max(0, num("#pj-monthly") || 0);
    cfg.growth = num("#pj-growth") || 0;
    cfg.target = num("#pj-target");
    cfg.inflation = num("#pj-infl") ?? 2;
    const mix = {}, mu = {};
    el.querySelectorAll(".pj-w").forEach((i) => { mix[i.dataset.c] = Math.max(0, +i.value || 0); });
    el.querySelectorAll(".pj-mu").forEach((i) => { mu[i.dataset.c] = +i.value; });
    const same = CLS.every((c) => Math.abs((mix[c] || 0) - (D.mix[c] || 0)) < 0.05);
    cfg.mix = same ? null : mix;
    cfg.mu = CLS.every((c) => mu[c] === D.mu[c]) ? null : mu;
  }
  function later() { clearTimeout(t); t = setTimeout(() => { read(); run(); }, 450); }

  async function run() {
    const my = ++seq;
    $("#pj-msg").innerHTML = "";
    try {
      R = await api(`/api/projection?base=${base()}`, { method: "POST", body: cfg });
      if (my !== seq) return;
      draw();
    } catch (e) { if (my === seq) $("#pj-msg").innerHTML = `<div class="error">${esc(e.message)}</div>`; }
  }

  function draw() {
    const b = base(), F = R.final, money = (v) => fmtMoney(v, b, true);
    const tdy = cfg.real ? " in today's money" : "";
    $("#pj-kpis").innerHTML = [
      ["Typical outcome (median)", money(F["50"]), `after ${cfg.years} years${tdy}`],
      ["Most likely range", `${money(F["10"])} – ${money(F["90"])}`, "8 in 10 scenarios end in it"],
      ["You put in", money(R.paid_total), `today's ${money(R.start)} + contributions`],
      ...(R.target ? [["Chance of reaching the target", `${R.p_target.toFixed(0)} %`, `${money(R.target)}${tdy}`]] : []),
      ["Ending below what you put in", `${R.p_loss.toFixed(1)} %`, "of scenarios (nominal)"],
      ["Worst fall on the way", `${R.mdd.median.toFixed(0)} %`, `typical · ${R.mdd.p5.toFixed(0)} % in the worst 5 %`],
    ].map(([k, v, d]) => `<div class="kpi"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d}</div></div>`).join("");
    chart();
    const byY = R.p_target_by_year;
    $("#pj-years-p").innerHTML = byY ? `<h3 class="sub-h">Chance of having reached the target, by year</h3>
      <div class="pj-bars">${byY.map((p, i) => `<div class="pj-bar" title="Year ${i + 1}: ${p} %"><i style="height:${Math.max(2, p)}%"></i><span>${i + 1}</span></div>`).join("")}</div>` : "";
    const h = R.history;
    const filled = Object.entries(h.filled || {}).map(([c, f]) => `${LABEL[c]} from ${f}`).join(", ");
    $("#pj-note").innerHTML = `${R.paths.toLocaleString()} scenarios drawn from ${h.months} months of history (${h.from} → ${h.to}) in 12-month blocks${filled ? `; before their own history starts (${esc(filled)}) they move like ${LABEL[h.anchor].toLowerCase()}` : ""}.
      Mix rebalanced monthly: ${Object.entries(R.weights).map(([c, w]) => `${LABEL[c]} ${w} %`).join(", ")}; expected ${R.mix_return.toFixed(1)} % a year (median), volatility ${R.mix_vol.toFixed(1)} %.
      Not a forecast: a range under these assumptions, before taxes and fees.`;
  }

  function chart() {
    const box = $("#pj-chart"), W = box.clientWidth || 600, H = Math.max(240, Math.min(380, W * 0.55));
    const M = { l: 58, r: 14, t: 12, b: 26 };
    const n = R.months, xs = d3.range(n + 1);
    const B = R.bands, b = base();
    const top = Math.max(d3.max(B["95"]), R.target || 0, d3.max(R.paid));
    const x = d3.scaleLinear().domain([0, n]).range([M.l, W - M.r]);
    const y = d3.scaleLinear().domain([0, top * 1.05]).nice().range([H - M.b, M.t]);
    const area = (lo, hi) => d3.area().x((i) => x(i)).y0((i) => y(B[lo][i])).y1((i) => y(B[hi][i]))(xs);
    const line = (arr) => d3.line().x((_, i) => x(i)).y((v) => y(v))(arr);
    box.innerHTML = "";
    const svg = d3.select(box).append("svg").attr("width", W).attr("height", H);
    svg.append("g").attr("transform", `translate(0,${H - M.b})`).attr("class", "axis")
      .call(d3.axisBottom(x).tickValues(d3.range(0, n + 1, n > 180 ? 60 : 24)).tickFormat((m) => `${m / 12} y`));
    svg.append("g").attr("transform", `translate(${M.l},0)`).attr("class", "axis")
      .call(d3.axisLeft(y).ticks(5).tickFormat((v) => fmtMoney(v, b, true)));
    svg.append("path").attr("d", area("5", "95")).attr("fill", "var(--series-1)").attr("opacity", 0.16);
    svg.append("path").attr("d", area("10", "90")).attr("fill", "var(--series-1)").attr("opacity", 0.16);
    svg.append("path").attr("d", area("25", "75")).attr("fill", "var(--series-1)").attr("opacity", 0.24);
    svg.append("path").attr("d", line(B["50"])).attr("fill", "none").attr("stroke", "var(--series-1)").attr("stroke-width", 2.2);
    svg.append("path").attr("d", line(R.paid)).attr("fill", "none").attr("stroke", "var(--muted)").attr("stroke-dasharray", "5 4").attr("stroke-width", 1.4);
    if (R.target) svg.append("line").attr("x1", M.l).attr("x2", W - M.r).attr("y1", y(R.target)).attr("y2", y(R.target))
      .attr("stroke", "#f5a524").attr("stroke-dasharray", "2 3").attr("stroke-width", 1.4);
    // hover: the values at that month
    const g = svg.append("g").style("display", "none");
    g.append("line").attr("y1", M.t).attr("y2", H - M.b).attr("stroke", "var(--border)");
    const tip = d3.select(box).append("div").attr("class", "pj-tip").style("display", "none");
    svg.append("rect").attr("x", M.l).attr("y", M.t).attr("width", W - M.l - M.r).attr("height", H - M.t - M.b).attr("fill", "transparent")
      .on("pointermove", (ev) => {
        const i = Math.max(0, Math.min(n, Math.round(x.invert(d3.pointer(ev)[0]))));
        g.style("display", null).attr("transform", `translate(${x(i) - 0},0)`).select("line").attr("x1", 0).attr("x2", 0);
        const yrs = i / 12;
        tip.style("display", null).style("left", `${Math.min(x(i) + 10, W - 190)}px`).style("top", "8px")
          .html(`<b>${yrs % 1 ? yrs.toFixed(1) : yrs} years</b><br>good case (90 %): ${fmtMoney(B["90"][i], b)}<br>median: <b>${fmtMoney(B["50"][i], b)}</b><br>bad case (10 %): ${fmtMoney(B["10"][i], b)}<br><span class="muted-t">put in: ${fmtMoney(R.paid[i], b)}</span>`);
      })
      .on("pointerleave", () => { g.style("display", "none"); tip.style("display", "none"); });
    $("#pj-legend").innerHTML = `<span class="lk"><i class="sq" style="background:var(--series-1)"></i>median</span>
      <span class="lk"><i class="sq" style="background:var(--series-1);opacity:.45"></i>half of scenarios</span>
      <span class="lk"><i class="sq" style="background:var(--series-1);opacity:.2"></i>8 in 10 · 9 in 10</span>
      <span class="lk"><i class="sq" style="background:var(--muted)"></i>what you put in</span>${R.target ? '<span class="lk"><i class="sq" style="background:#f5a524"></i>target</span>' : ""}`;
  }

  el.addEventListener("input", (e) => { if (e.target.matches("input")) later(); });
  el.addEventListener("click", (e) => {
    const yb = e.target.closest("#pj-years button");
    if (yb) { $("#pj-years-n").value = yb.dataset.v; el.querySelectorAll("#pj-years button").forEach((x) => x.classList.toggle("active", x === yb)); later(); return; }
    const rb = e.target.closest("#pj-real button");
    if (rb) { cfg.real = rb.dataset.v === "1"; el.querySelectorAll("#pj-real button").forEach((x) => x.classList.toggle("active", x === rb)); $("#pj-infl").disabled = !cfg.real; later(); return; }
    if (e.target.closest("#pj-reset")) { cfg.mix = null; cfg.mu = null; fill(); later(); }
  });
  addEventListener("resize", () => { if (R && !el.hidden) chart(); });
  return { refresh: (silent) => load(silent), reset: () => { loaded = false; } };
};
