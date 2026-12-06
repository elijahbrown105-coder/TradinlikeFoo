/* Options Signal Generator dashboard. Reads data/latest.json and data/history.json. */
"use strict";

const $ = (id) => document.getElementById(id);
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
let DATA = null, HISTORY = [], currentTicker = null;

/* ---------------- formatting ---------------- */
const isNum = (x) => typeof x === "number" && isFinite(x);
const fmt = {
  num: (x, d = 2) => isNum(x) ? x.toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d }) : "–",
  int: (x) => isNum(x) ? Math.round(x).toLocaleString() : "–",
  usd: (x, d = 0) => isNum(x) ? (x < 0 ? "−$" : "$") + Math.abs(x).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d }) : "–",
  usdS: (x, d = 0) => isNum(x) ? (x >= 0 ? "+$" : "−$") + Math.abs(x).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d }) : "–",
  pct: (x, d = 0) => isNum(x) ? (x * 100).toFixed(d) + "%" : "–",
  pctS: (x, d = 1) => isNum(x) ? (x >= 0 ? "+" : "−") + Math.abs(x * 100).toFixed(d) + "%" : "–",
  vol: (x) => isNum(x) ? (x * 100).toFixed(1) + "%" : "–",
};
const signCls = (x) => !isNum(x) ? "" : x > 0 ? "pos" : x < 0 ? "neg" : "";
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

/* ---------------- sortable tables ---------------- */
function renderTable(el, cols, rows, opts = {}) {
  let sortKey = opts.sortKey ?? null, asc = opts.asc ?? false;
  const draw = () => {
    const r = [...rows];
    if (sortKey !== null) {
      const c = cols.find((c) => c.key === sortKey);
      const val = c.sort ?? ((row) => row[c.key]);
      r.sort((a, b) => {
        const va = val(a), vb = val(b);
        if (va == null) return 1; if (vb == null) return -1;
        return (va > vb ? 1 : va < vb ? -1 : 0) * (asc ? 1 : -1);
      });
    }
    el.innerHTML = "<thead><tr>" + cols.map((c) =>
      `<th data-k="${c.key}" class="${c.left ? "left" : ""} ${c.key === sortKey ? "sorted" + (asc ? " asc" : "") : ""}" title="${esc(c.tip || "")}">${c.label}</th>`).join("") +
      "</tr></thead><tbody>" +
      (r.length ? r.map((row) => "<tr>" + cols.map((c) =>
        `<td class="${c.left ? "left" : ""} ${c.cls ? c.cls(row) : ""}">${c.fmt ? c.fmt(row[c.key], row) : esc(row[c.key])}</td>`).join("") + "</tr>").join("")
        : `<tr><td colspan="${cols.length}" class="muted left">Nothing to show.</td></tr>`) + "</tbody>";
    el.querySelectorAll("th").forEach((th) => th.onclick = () => {
      const k = th.dataset.k; if (sortKey === k) asc = !asc; else { sortKey = k; asc = false; } draw();
    });
  };
  draw();
}

/* ---------------- plotly theme ---------------- */
function baseLayout(extra = {}) {
  return Object.assign({
    margin: { l: 52, r: 16, t: 8, b: 32 },
    paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)",
    font: { family: getComputedStyle(document.body).fontFamily, size: 12, color: css("--text-secondary") },
    xaxis: { gridcolor: css("--grid"), linecolor: css("--border"), zeroline: false, showspikes: true,
             spikemode: "across", spikethickness: 1, spikecolor: css("--text-tertiary"), spikedash: "dot" },
    yaxis: { gridcolor: css("--grid"), linecolor: css("--border"), zeroline: false },
    hovermode: "x unified", showlegend: false,
    hoverlabel: { bgcolor: css("--surface-1"), bordercolor: css("--border"), font: { color: css("--text-primary") } },
  }, extra);
}
const PCFG = { displaylogo: false, responsive: true, modeBarButtonsToRemove: ["lasso2d", "select2d", "autoScale2d"] };

/* ---------------- banners & header ---------------- */
function renderHeader() {
  const m = DATA.meta;
  const gen = new Date(m.generated_utc + (m.generated_utc.endsWith("Z") || m.generated_utc.includes("+") ? "" : "Z"));
  $("updated").textContent = `Updated ${gen.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })} · data through ${m.data_through}`;
  const b = [];
  if (m.demo) b.push(["crit", "⚠️", "<b>DEMO DATA.</b> These numbers come from synthetic prices, not the market. They'll be replaced after the first successful GitHub Actions run (Actions tab → Update signals → Run workflow)."]);
  const ageDays = (Date.now() - gen.getTime()) / 864e5;
  if (!m.demo && ageDays > 4) b.push(["warn", "⏱️", `<b>Stale data:</b> last successful update was ${Math.floor(ageDays)} days ago. Check the repo's Actions tab for failed runs.`]);
  b.push(["info", "ℹ️", "Research tool, not financial advice. Backtest option prices are <b>simulated</b>. See <a href=\"#about\">About &amp; limits</a>."]);
  $("banners").innerHTML = b.map(([c, i, t]) => `<div class="banner ${c}"><span class="ico">${i}</span><div>${t}</div></div>`).join("");
  $("footer").textContent = `Universe: ${m.universe.join(", ")} · live threshold ${m.live_threshold} · β ${fmt.num(m.live_beta, 3)} (t≈${fmt.num(m.live_beta_t, 2)}) · generated ${m.generated_utc} UTC`;
}

/* ---------------- signals tab ---------------- */
const isTrade = (s) => s.signal === "CALL" || s.signal === "PUT";
const actionable = (s) => isTrade(s) && isNum(s.ev_per_contract) && s.ev_per_contract > 0 && s.contracts >= 1;

function scoreBar(x) {
  if (!isNum(x)) return "–";
  const v = Math.max(-3, Math.min(3, x)), w = Math.abs(v) / 3 * 35;
  const left = v >= 0 ? 35 : 35 - w;
  return `<span class="sbar"><span class="track"><span class="fill" style="left:${left}px;width:${w}px;background:${v >= 0 ? "var(--bull)" : "var(--bear)"}"></span><span class="mid"></span></span>${x >= 0 ? "+" : "−"}${Math.abs(x).toFixed(2)}</span>`;
}
function chip(sig) {
  const cls = sig === "CALL" ? "call" : sig === "PUT" ? "put" : "none";
  const label = sig === "CALL" ? "▲ CALL" : sig === "PUT" ? "▼ PUT" : esc(sig);
  return `<span class="chip ${cls}"><span class="dot"></span>${label}</span>`;
}

function renderSignals() {
  const S = DATA.signals, bt = DATA.backtest, st = (bt.metrics || {}).strategy || {};
  const trades = S.filter(isTrade), act = S.filter(actionable);
  const flagsN = (bt.flags || []).filter((f) => !f.startsWith("Options were priced")).length;
  $("kpis").innerHTML = [
    ["Actionable today", act.length, `positive EV and fits your $${fmt.int(DATA.meta.settings.ACCOUNT_SIZE * DATA.meta.settings.MAX_RISK_PCT / 100)} risk limit`],
    ["Directional signals", trades.length, `${trades.filter((s) => s.signal === "CALL").length} call · ${trades.filter((s) => s.signal === "PUT").length} put · ${S.length} tickers scanned`],
    ["Backtest OOS trades", fmt.int(st.trades), st.win_rate != null ? `win rate ${fmt.pct(st.win_rate)}` : "no trades"],
    ["Backtest trading P&L", fmt.usdS(st["P&L_from_trading_$"]), "beyond what cash earned"],
    ["Backtest verdict", flagsN === 0 ? "No red flags" : `${flagsN} warning${flagsN > 1 ? "s" : ""}`, flagsN ? "see Backtest tab" : "still a simulation"],
  ].map(([l, v, n]) => `<div class="kpi"><div class="label">${l}</div><div class="value">${v}</div><div class="note">${n}</div></div>`).join("");

  if (!trades.length) {
    $("cards").innerHTML = `<div class="empty">No directional signals today. Every ticker is either ranging, below the score threshold, or has IV that's too expensive. See the context table below for the reasons. Doing nothing is a valid output.</div>`;
  } else {
    $("cards").innerHTML = trades.map((s, i) => {
      const go = actionable(s);
      const verdict = go ? `<span class="verdict go">✓ Fits your rules</span>`
        : `<span class="verdict no">✕ Not actionable</span>`;
      const side = s.signal === "PUT" ? "put" : "call";
      const k = (x) => "$" + fmt.num(x, x % 1 ? 1 : 0);
      const isSpread = s.structure === "spread" && isNum(s.short_strike);
      const stale = s.quote === "stale" ? " (stale quotes)" : "";
      const ct = !s.contract ? "" : isSpread
        ? `<div class="contract"><b>Buy ${k(s.strike)} / Sell ${k(s.short_strike)} ${side} spread</b> · exp ${esc(s.expiry)} (${fmt.int(s.dte)}d) · net cost ${fmt.usd(s.net_cost * 100)}${stale}<br>
             <span class="mono">buy ${esc(s.contract)} @ ask ${fmt.num(s.ask)} · sell ${esc(s.short_contract)} @ bid ${fmt.num(s.short_bid)}</span></div>`
        : `<div class="contract"><b class="mono">${esc(s.contract)}</b> · ${side} ${k(s.strike)} · exp ${esc(s.expiry)} (${fmt.int(s.dte)}d) · bid/ask ${fmt.num(s.bid)}/${fmt.num(s.ask)}${stale}</div>`;
      const unit = isSpread ? "spread" : "contract";
      const m = (l, v, sub = "", cls = "") => `<div class="metric"><div class="l">${l}</div><div class="v ${cls}">${v}</div><div class="s">${sub}</div></div>`;
      const cells = [
        m(`EV / ${unit}`, fmt.usdS(s.ev_per_contract), `no-edge ${fmt.usdS(s.ev_no_edge_per_contract)}`, signCls(s.ev_per_contract)),
        m("Max loss", fmt.usd(s.max_loss_per_contract), `per ${unit}`),
        isSpread ? m("Max profit", fmt.usd(s.max_profit_per_contract), "if past short strike") : m("Prob. profit", fmt.pct(s.prob_profit), "model"),
        m(isSpread ? "Spreads" : "Contracts", fmt.int(s.contracts), `Kelly f ${fmt.num(s.kelly_f, 2)}`),
        isSpread ? m("Prob. profit", fmt.pct(s.prob_profit), "model") : m("Delta", fmt.num(s.delta, 2)),
        isSpread ? m("Breakeven", k(s.breakeven), "at expiry") : m("Theta / day", fmt.usd(s.theta * 100, 0)),
        isSpread ? m("Net delta", fmt.num(s.delta, 2), `theta ${fmt.usd(s.theta * 100, 0)}/day`) : m("Vega / vol pt", fmt.usd(s.vega * 100, 0)),
        m("IV · fcst vol", fmt.vol(s.iv), fmt.vol(s.fc_vol)),
      ];
      const metrics = s.contract ? `<div class="metrics">${cells.join("")}</div>` : "";
      return `<div class="card">
        <div class="card-head"><span class="rank">#${i + 1}</span><span class="tk">${esc(s.ticker)}</span>${chip(s.signal)}${verdict}</div>
        <div class="contract">Spot ${fmt.usd(s.spot, 2)} · score ${scoreBar(s.score)} · ${esc(s.regime)}</div>
        ${ct}${metrics}
        ${s.reason ? `<div class="reason">${esc(s.reason)}</div>` : ""}
      </div>`;
    }).join("");
  }

  renderTable($("contextTable"), [
    { key: "ticker", label: "Ticker", left: true, fmt: (v) => `<b>${esc(v)}</b>` },
    { key: "signal", label: "Signal", left: true, fmt: (v) => chip(v) },
    { key: "spot", label: "Spot", fmt: (v) => fmt.num(v) },
    { key: "score", label: "Score", fmt: scoreBar, tip: "Composite trend z-score" },
    { key: "regime", label: "Regime", left: true },
    { key: "adx", label: "ADX", fmt: (v) => fmt.num(v, 1) },
    { key: "r2", label: "R²", fmt: (v) => fmt.num(v, 2) },
    { key: "iv_rank_proxy", label: "IV rank", fmt: (v) => fmt.int(v) },
    { key: "atm_iv", label: "ATM IV", fmt: fmt.vol },
    { key: "iv_minus_rv", label: "IV−RV", fmt: (v) => isNum(v) ? (v * 100).toFixed(1) : "–", tip: "vol points, proxy" },
    { key: "skew25", label: "Skew 25Δ", fmt: (v) => fmt.num(v, 1) },
    { key: "term_ratio", label: "Term", fmt: (v) => fmt.num(v, 2) },
    { key: "pc_vol_ratio", label: "P/C vol", fmt: (v) => fmt.num(v, 2) },
    { key: "unusual_n", label: "Unusual", fmt: (v, r) => `<span title="${esc(r.unusual_top)}">${fmt.int(v)}</span>` },
    { key: "reason", label: "Notes", left: true, cls: () => "wrapcell" },
  ], S);
}

/* ---------------- charts tab ---------------- */
function renderTickerSeg() {
  const tks = Object.keys(DATA.charts);
  currentTicker = currentTicker && tks.includes(currentTicker) ? currentTicker : tks[0];
  $("tickerSeg").innerHTML = tks.map((t) => `<button class="${t === currentTicker ? "active" : ""}" data-t="${t}">${t}</button>`).join("");
  $("tickerSeg").querySelectorAll("button").forEach((b) => b.onclick = () => { currentTicker = b.dataset.t; renderTickerSeg(); renderCharts(); });
}

function trendShapes(c, yref = "paper") {
  const shapes = []; let start = null;
  c.trending.forEach((v, i) => {
    if (v && start === null) start = c.dates[i];
    if ((!v || i === c.trending.length - 1) && start !== null) {
      shapes.push({ type: "rect", xref: "x", yref, x0: start, x1: c.dates[v ? i : i - 1] || c.dates[i], y0: 0, y1: 1,
                    fillcolor: css("--text-tertiary"), opacity: 0.08, line: { width: 0 }, layer: "below" });
      start = null;
    }
  });
  return shapes;
}

function renderCharts() {
  if (!currentTicker) return;
  if (!window.Plotly) {
    ["priceChart", "regimeChart", "scoreChart", "ivChart"].forEach((id) => $(id).innerHTML = `<div class="empty">Chart library didn't load. Check your connection or ad blocker.</div>`);
    return;
  }
  const c = DATA.charts[currentTicker], t = currentTicker;
  const last = c.close[c.close.length - 1];
  $("priceTitle").textContent = `${t} · ${fmt.usd(last, 2)}`;
  const tr = (DATA.backtest.trades || []).filter((x) => x.ticker === t && x.entry_date >= c.dates[0]);
  const ink = css("--text-primary"), sec = css("--text-secondary");
  const custom = c.dates.map((_, i) => [c.open[i], c.high[i], c.low[i]]);
  const mk = (dir, color, sym) => {
    const s = tr.filter((x) => x.dir === dir);
    return { x: s.map((x) => x.entry_date), y: s.map((x) => x.S_entry), mode: "markers", type: "scatter",
      name: dir === 1 ? "Call entry" : "Put entry",
      marker: { symbol: sym, size: 11, color, line: { width: 2, color: css("--surface-1") } },
      customdata: s.map((x) => [x.K + (x.K2 != null ? "/" + x.K2 : ""), x.ret * 100, x.reason, x.exit_date, x.days]),
      hovertemplate: `${dir === 1 ? "Call" : "Put"} K=%{customdata[0]} → %{customdata[1]:+.0f}% (%{customdata[2]}, exit %{customdata[3]}, %{customdata[4]}d)<extra></extra>` };
  };
  Plotly.react("priceChart", [
    { x: c.dates, y: c.close, type: "scatter", mode: "lines", name: "Close", line: { color: ink, width: 2 }, customdata: custom,
      hovertemplate: "Close %{y:.2f}  (O %{customdata[0]:.2f} H %{customdata[1]:.2f} L %{customdata[2]:.2f})<extra></extra>" },
    { x: c.dates, y: c.ema20, type: "scatter", mode: "lines", name: "EMA 20", line: { color: sec, width: 1.5 }, hovertemplate: "EMA20 %{y:.2f}<extra></extra>" },
    { x: c.dates, y: c.ema50, type: "scatter", mode: "lines", name: "EMA 50", line: { color: sec, width: 1.5, dash: "dash" }, hovertemplate: "EMA50 %{y:.2f}<extra></extra>" },
    { x: c.dates, y: c.ema200, type: "scatter", mode: "lines", name: "EMA 200", line: { color: sec, width: 1.5, dash: "dot" }, hovertemplate: "EMA200 %{y:.2f}<extra></extra>" },
    mk(1, css("--bull"), "triangle-up"), mk(-1, css("--bear"), "triangle-down"),
  ], baseLayout({ shapes: trendShapes(c) }), PCFG);

  const th = DATA.meta.settings;
  Plotly.react("regimeChart", [
    { x: c.dates, y: c.adx, type: "scatter", mode: "lines", name: "ADX", line: { color: css("--series-1"), width: 2 }, hovertemplate: "ADX %{y:.1f}<extra></extra>" },
    { x: c.dates, y: c.r2.map((v) => v == null ? null : v * 100), type: "scatter", mode: "lines", name: "R²×100", line: { color: css("--series-2"), width: 2 }, hovertemplate: "R²×100 %{y:.0f}<extra></extra>" },
  ], baseLayout({ shapes: [...trendShapes(c),
      { type: "line", xref: "paper", x0: 0, x1: 1, y0: th.ADX_TREND, y1: th.ADX_TREND, line: { color: css("--series-1"), width: 1, dash: "dot" } },
      { type: "line", xref: "paper", x0: 0, x1: 1, y0: th.R2_TREND * 100, y1: th.R2_TREND * 100, line: { color: css("--series-2"), width: 1, dash: "dot" } }] }), PCFG);

  const thr = DATA.meta.live_threshold;
  Plotly.react("scoreChart", [
    { x: c.dates, y: c.score.map((v) => v != null && v > 0 ? v : 0), type: "scatter", mode: "lines", fill: "tozeroy",
      line: { width: 0 }, fillcolor: css("--bull") + "40", hoverinfo: "skip" },
    { x: c.dates, y: c.score.map((v) => v != null && v < 0 ? v : 0), type: "scatter", mode: "lines", fill: "tozeroy",
      line: { width: 0 }, fillcolor: css("--bear") + "40", hoverinfo: "skip" },
    { x: c.dates, y: c.score, type: "scatter", mode: "lines", name: "Score", line: { color: ink, width: 1.5 }, hovertemplate: "Score %{y:+.2f}<extra></extra>" },
  ], baseLayout({ shapes: [thr, -thr].map((y) => ({ type: "line", xref: "paper", x0: 0, x1: 1, y0: y, y1: y, line: { color: sec, width: 1, dash: "dash" } })) }), PCFG);

  Plotly.react("ivChart", [
    { x: c.dates, y: c.iv_rank, type: "scatter", mode: "lines", name: "IV rank", line: { color: css("--series-1"), width: 2 }, hovertemplate: "IV rank %{y:.0f}<extra></extra>" },
  ], baseLayout({ yaxis: { range: [0, 100], gridcolor: css("--grid"), zeroline: false },
      shapes: [{ type: "line", xref: "paper", x0: 0, x1: 1, y0: th.IV_RANK_MAX, y1: th.IV_RANK_MAX, line: { color: sec, width: 1, dash: "dash" } }] }), PCFG);
}

/* ---------------- backtest tab ---------------- */
function renderBacktest() {
  const bt = DATA.backtest, M = bt.metrics || {}, st = M.strategy || {}, bh = M.buy_and_hold_EW || {}, cash = M["cash_only (T-bills)"] || {};
  $("btKpis").innerHTML = [
    ["OOS trades", fmt.int(st.trades), `avg hold ${fmt.num(st.avg_days_held, 1)} days`],
    ["Win rate", fmt.pct(st.win_rate), `profit factor ${fmt.num(st.profit_factor, 2)}`],
    ["Sharpe", fmt.num(st.sharpe, 2), `buy & hold ${fmt.num(bh.sharpe, 2)}`],
    ["Max drawdown", fmt.pct(st.max_drawdown, 1), `buy & hold ${fmt.pct(bh.max_drawdown, 1)}`],
    ["Trading P&L vs cash", fmt.usdS(st["P&L_from_trading_$"]), "what the trades added beyond T-bills"],
    ["Deflated Sharpe", fmt.num(st.DSR, 2), "≥ 0.95 is convincing"],
  ].map(([l, v, n]) => `<div class="kpi"><div class="label">${l}</div><div class="value">${v}</div><div class="note">${n}</div></div>`).join("");

  const flags = bt.flags || [];
  $("flags").innerHTML = flags.length ? flags.map((f) => `<li class="${f.startsWith("Options were priced") ? "info" : ""}">${f.startsWith("Options were priced") ? "ℹ️" : "⚠️"} ${esc(f)}</li>`).join("")
    : `<li class="info">No flags were raised. That still doesn't make the simulated results real.</li>`;

  const eq = bt.equity || {};
  if (window.Plotly && eq.dates) {
    const dd = (arr) => { let pk = -Infinity; return arr.map((v) => { pk = Math.max(pk, v); return (v / pk - 1) * 100; }); };
    Plotly.react("equityChart", [
      { x: eq.dates, y: eq.strategy, type: "scatter", mode: "lines", name: "Strategy", line: { color: css("--series-1"), width: 2 }, hovertemplate: "Strategy $%{y:,.0f}<extra></extra>" },
      { x: eq.dates, y: eq.buy_hold, type: "scatter", mode: "lines", name: "Buy & hold", line: { color: css("--series-2"), width: 2 }, hovertemplate: "Buy & hold $%{y:,.0f}<extra></extra>" },
      { x: eq.dates, y: eq.cash, type: "scatter", mode: "lines", name: "Cash", line: { color: css("--series-3"), width: 2 }, hovertemplate: "Cash $%{y:,.0f}<extra></extra>" },
    ], baseLayout({ yaxis: { tickprefix: "$", gridcolor: css("--grid"), zeroline: false } }), PCFG);
    Plotly.react("ddChart", [
      { x: eq.dates, y: dd(eq.strategy), type: "scatter", mode: "lines", name: "Strategy", line: { color: css("--series-1"), width: 2 }, hovertemplate: "Strategy %{y:.1f}%<extra></extra>" },
      { x: eq.dates, y: dd(eq.buy_hold), type: "scatter", mode: "lines", name: "Buy & hold", line: { color: css("--series-2"), width: 2 }, hovertemplate: "Buy & hold %{y:.1f}%<extra></extra>" },
    ], baseLayout({ yaxis: { ticksuffix: "%", gridcolor: css("--grid"), zeroline: false } }), PCFG);
  } else {
    $("equityChart").innerHTML = `<div class="empty">No out-of-sample trades yet, so there's no equity curve to show.</div>`;
  }

  const pl = bt.placebo || {};
  if (window.Plotly && (pl.placebo_means || []).length) {
    const vals = pl.placebo_means.map((v) => v * 100);
    Plotly.react("placeboChart", [
      { x: vals, type: "histogram", nbinsx: 12, marker: { color: css("--text-tertiary"), line: { color: css("--surface-1"), width: 2 } },
        hovertemplate: "%{x}: %{y} runs<extra></extra>", name: "Random picks" },
    ], baseLayout({ hovermode: "closest", bargap: 0.05, xaxis: { ticksuffix: "%", gridcolor: css("--grid"), zeroline: false, title: { text: "mean trade return", font: { size: 11 } } },
      yaxis: { title: { text: "runs", font: { size: 11 } }, gridcolor: css("--grid"), zeroline: false },
      margin: { l: 52, r: 16, t: 24, b: 44 },
      shapes: isNum(pl.strategy_mean) ? [{ type: "line", yref: "paper", x0: pl.strategy_mean * 100, x1: pl.strategy_mean * 100, y0: 0, y1: 1, line: { color: css("--series-1"), width: 2 } }] : [],
      annotations: isNum(pl.strategy_mean) ? [{ x: pl.strategy_mean * 100, y: 1, yref: "paper", text: `Strategy ${fmt.pctS(pl.strategy_mean)}`, showarrow: false, yanchor: "bottom", font: { color: css("--text-primary"), size: 11 } }] : [] }), PCFG);
  }

  const rowsDef = [
    ["Total return", "total_return", fmt.pctS], ["CAGR", "CAGR", fmt.pctS], ["Annual volatility", "ann_vol", (v) => fmt.pct(v, 1)],
    ["Sharpe", "sharpe", (v) => fmt.num(v, 2)], ["Max drawdown", "max_drawdown", (v) => fmt.pct(v, 1)],
    ["Trades", "trades", fmt.int], ["Win rate", "win_rate", (v) => fmt.pct(v, 1)], ["Profit factor", "profit_factor", (v) => fmt.num(v, 2)],
    ["Avg trade return", "avg_trade_ret", fmt.pctS], ["Median trade return", "median_trade_ret", fmt.pctS],
    ["Avg days held", "avg_days_held", (v) => fmt.num(v, 1)], ["PSR (Sharpe > 0)", "PSR(SR>0)", (v) => fmt.num(v, 2)],
    ["Deflated Sharpe", "DSR", (v) => fmt.num(v, 2)], ["Trading P&L vs cash", "P&L_from_trading_$", fmt.usdS],
  ];
  $("metricsTable").innerHTML = `<thead><tr><th class="left">Metric</th><th>Strategy</th><th>Buy &amp; hold</th><th>Cash</th></tr></thead><tbody>` +
    rowsDef.map(([l, k, f]) => `<tr><td class="left">${l}</td><td>${f(st[k])}</td><td>${f(bh[k])}</td><td>${f(cash[k])}</td></tr>`).join("") + "</tbody>";

  renderTable($("foldsTable"), [
    { key: "test", label: "Test period", left: true }, { key: "train", label: "Trained on", left: true },
    { key: "thr", label: "Threshold", fmt: (v) => fmt.num(v, 1) }, { key: "beta", label: "β", fmt: (v) => fmt.num(v, 3) },
    { key: "beta_t", label: "β t-stat", fmt: (v) => fmt.num(v, 2) },
    { key: "IS_sharpe", label: "In-sample Sharpe/trade", fmt: (v) => fmt.num(v, 2) }, { key: "IS_trades", label: "IS trades", fmt: fmt.int },
    { key: "OOS_sharpe", label: "OOS Sharpe/trade", fmt: (v) => fmt.num(v, 2) }, { key: "OOS_trades", label: "OOS trades", fmt: fmt.int },
    { key: "OOS_mean_ret", label: "OOS mean return", fmt: fmt.pctS, cls: (r) => signCls(r.OOS_mean_ret) },
  ], bt.folds || []);

  const trades = bt.trades || [];
  const tks = [...new Set(trades.map((t) => t.ticker))].sort();
  $("tradeFilter").innerHTML = `<option value="">All tickers</option>` + tks.map((t) => `<option>${t}</option>`).join("");
  const drawTrades = () => {
    const f = $("tradeFilter").value, rows = trades.filter((t) => !f || t.ticker === f);
    $("tradeCount").textContent = `${rows.length} trades`;
    renderTable($("tradesTable"), [
      { key: "entry_date", label: "Entry", left: true }, { key: "ticker", label: "Ticker", left: true },
      { key: "dir", label: "Type", left: true, fmt: (v) => chip(v === 1 ? "CALL" : "PUT") },
      { key: "K", label: "Strike(s)", fmt: (v, r) => fmt.num(v, 1) + (isNum(r.K2) ? " / " + fmt.num(r.K2, 1) : "") },
      { key: "S_entry", label: "Spot", fmt: (v) => fmt.num(v) },
      { key: "entry_cost", label: "Paid", fmt: (v) => fmt.num(v) }, { key: "exit_value", label: "Sold", fmt: (v) => fmt.num(v) },
      { key: "ret", label: "Return", fmt: fmt.pctS, cls: (r) => signCls(r.ret) },
      { key: "pnl_per_contract", label: "P&L / contract", fmt: (v) => fmt.usdS(v), cls: (r) => signCls(r.pnl_per_contract) },
      { key: "days", label: "Days", fmt: fmt.int }, { key: "reason", label: "Exit", left: true }, { key: "exit_date", label: "Exit date", left: true },
    ], rows, { sortKey: "entry_date", asc: false });
  };
  $("tradeFilter").onchange = drawTrades; drawTrades();
}

/* ---------------- history & about ---------------- */
function renderHistory() {
  const rows = [];
  [...HISTORY].reverse().forEach((h) => (h.signals || []).filter(isTrade).forEach((s) => rows.push({ date: h.date, demo: h.demo, ...s })));
  renderTable($("historyTable"), [
    { key: "date", label: "Date", left: true, fmt: (v, r) => esc(v) + (r.demo ? ' <span class="muted small">(demo)</span>' : "") },
    { key: "ticker", label: "Ticker", left: true, fmt: (v) => `<b>${esc(v)}</b>` },
    { key: "signal", label: "Signal", left: true, fmt: chip },
    { key: "contract", label: "Contract", left: true, fmt: (v, r) => `<span class="mono">${esc(v || "–")}</span>` +
        (isNum(r.short_strike) ? ` <span class="muted small">/ sell ${fmt.num(r.short_strike, 1)}</span>` : "") },
    { key: "net_cost", label: "Cost", fmt: (v) => isNum(v) ? fmt.usd(v * 100) : "–" },
    { key: "spot", label: "Spot", fmt: (v) => fmt.num(v) }, { key: "score", label: "Score", fmt: (v) => fmt.num(v, 2) },
    { key: "ask", label: "Ask", fmt: (v) => fmt.num(v) },
    { key: "ev_per_contract", label: "EV / contract", fmt: (v) => fmt.usdS(v), cls: (r) => signCls(r.ev_per_contract) },
    { key: "prob_profit", label: "PoP", fmt: (v) => fmt.pct(v) }, { key: "contracts", label: "Contracts", fmt: fmt.int },
    { key: "reason", label: "Notes", left: true, cls: () => "wrapcell" },
  ], rows);
}
function renderAbout() {
  const s = DATA.meta.settings, src = DATA.meta.iv_source;
  const rows = Object.entries(s).map(([k, v]) => ({ k: k.toLowerCase(), v }));
  Object.entries(src).forEach(([t, v]) => rows.push({ k: `IV source · ${t}`, v }));
  renderTable($("settingsTable"), [{ key: "k", label: "Setting", left: true }, { key: "v", label: "Value", left: true }], rows);
}

/* ---------------- tabs, theme, boot ---------------- */
function showTab() {
  const name = (location.hash || "#signals").slice(1);
  const valid = ["signals", "charts", "backtest", "history", "about"].includes(name) ? name : "signals";
  document.querySelectorAll("section.tab").forEach((s) => s.classList.toggle("active", s.id === "tab-" + valid));
  document.querySelectorAll("nav.tabs a").forEach((a) => a.classList.toggle("active", a.dataset.tab === valid));
  if (DATA) {                      // plotly needs a visible container to size itself
    if (valid === "charts") renderCharts();
    if (valid === "backtest") renderBacktest();
  }
}
function renderAll() { renderHeader(); renderSignals(); renderTickerSeg(); renderHistory(); renderAbout(); showTab(); }

$("themeBtn").onclick = () => {
  const root = document.documentElement;
  const dark = root.dataset.theme ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  root.dataset.theme = dark ? "light" : "dark";
  try { localStorage.setItem("osg-theme", root.dataset.theme); } catch (e) {}
  if (DATA) renderAll();
};
try { const t = localStorage.getItem("osg-theme"); if (t) document.documentElement.dataset.theme = t; } catch (e) {}
window.addEventListener("hashchange", showTab);

Promise.all([
  fetch("data/latest.json", { cache: "no-store" }).then((r) => { if (!r.ok) throw new Error(r.status); return r.json(); }),
  fetch("data/history.json", { cache: "no-store" }).then((r) => r.ok ? r.json() : []).catch(() => []),
]).then(([d, h]) => { DATA = d; HISTORY = h; renderAll(); })
  .catch((e) => {
    $("updated").textContent = "No data yet";
    $("banners").innerHTML = `<div class="banner crit"><span class="ico">⚠️</span><div>Couldn't load <code>data/latest.json</code> (${esc(e.message)}). Run the GitHub Action once (Actions → Update signals → Run workflow). If you opened this file straight from your computer, use the GitHub Pages link instead: browsers block local data files.</div></div>`;
  });
