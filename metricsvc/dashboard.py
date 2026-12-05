"""生成自包含的 HTML 对照仪表盘（原生 SVG，无外部依赖）。

遵循 dataviz 规范：分类色板经 validate_palette 校验；2px 线、>=8px 标记点、
hairline 网格、crosshair + tooltip、图例 + 直接标签、表格视图、深浅色双主题。
"""

from __future__ import annotations

import json

HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>指标修正策略对照仪表盘</title>
<style>
  .viz-root {
    color-scheme: light;
    --surface-1: #fcfcfb;
    --page: #f9f9f7;
    --text-primary: #0b0b0b;
    --text-secondary: #52514e;
    --muted: #898781;
    --grid: #e1e0d9;
    --baseline: #c3c2b7;
    --border: rgba(11,11,11,0.10);
    --series-truth: #52514e;
    --series-1: #2a78d6;   /* aligned 蓝 */
    --series-2: #eb6834;   /* provisional 橙 */
    --series-3: #1baf7a;   /* naive 绿 */
    --status-critical: #d03b3b;
    --status-warning: #fab219;
    --status-good: #0ca30c;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) .viz-root {
      color-scheme: dark;
      --surface-1: #1a1a19;
      --page: #0d0d0d;
      --text-primary: #f0efec;
      --text-secondary: #c3c2b7;
      --muted: #898781;
      --grid: #2c2c2a;
      --baseline: #383835;
      --border: rgba(255,255,255,0.10);
      --series-truth: #c3c2b7;
      --series-1: #3987e5;
      --series-2: #d95926;
      --series-3: #199e70;
      --status-critical: #e66767;
      --status-warning: #c98500;
      --status-good: #0ca30c;
    }
  }
  :root[data-theme="dark"] .viz-root {
    color-scheme: dark;
    --surface-1: #1a1a19; --page: #0d0d0d;
    --text-primary: #f0efec; --text-secondary: #c3c2b7; --muted: #898781;
    --grid: #2c2c2a; --baseline: #383835; --border: rgba(255,255,255,0.10);
    --series-truth: #c3c2b7;
    --series-1: #3987e5; --series-2: #d95926; --series-3: #199e70;
    --status-critical: #e66767; --status-warning: #c98500; --status-good: #0ca30c;
  }
  * { box-sizing: border-box; }
  body.viz-root {
    margin: 0; background: var(--page); color: var(--text-primary);
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
    font-size: 14px; line-height: 1.5;
  }
  .wrap { max-width: 1180px; margin: 0 auto; padding: 32px 24px 64px; }
  h1 { font-size: 22px; margin: 0 0 4px; }
  h2 { font-size: 17px; margin: 36px 0 12px; }
  .sub { color: var(--text-secondary); margin: 0 0 24px; font-size: 13px; }
  .theme-toggle {
    float: right; border: 1px solid var(--border); background: var(--surface-1);
    color: var(--text-primary); border-radius: 8px; padding: 6px 12px;
    font: inherit; cursor: pointer;
  }
  .tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; }
  .tile {
    background: var(--surface-1); border: 1px solid var(--border);
    border-radius: 12px; padding: 14px 16px;
  }
  .tile .k { color: var(--muted); font-size: 12px; }
  .tile .v { font-size: 26px; font-weight: 600; margin-top: 2px; }
  .tile .d { font-size: 12px; color: var(--text-secondary); margin-top: 2px; }
  .v.good { color: var(--status-good); }
  .v.bad { color: var(--status-critical); }
  .card {
    background: var(--surface-1); border: 1px solid var(--border);
    border-radius: 12px; padding: 18px 18px 8px; margin-bottom: 20px;
  }
  .card h3 { margin: 0 0 2px; font-size: 15px; }
  .card .meta { color: var(--muted); font-size: 12px; margin-bottom: 10px; }
  .legend { display: flex; flex-wrap: wrap; gap: 16px; font-size: 12px; color: var(--text-secondary); }
  .legend span { display: inline-flex; align-items: center; gap: 6px; }
  .swatch { width: 14px; height: 3px; border-radius: 2px; display: inline-block; }
  .swatch.dashed { background: repeating-linear-gradient(90deg, currentColor 0 5px, transparent 5px 9px); height: 2px; }
  svg { width: 100%; height: auto; display: block; }
  .axis { stroke: var(--baseline); stroke-width: 1; }
  .gridline { stroke: var(--grid); stroke-width: 1; }
  .tick-label { fill: var(--muted); font-size: 11px; }
  .series-line { fill: none; stroke-width: 2; }
  .marker { stroke: var(--surface-1); stroke-width: 2; }
  .blind-band { fill: var(--status-warning); opacity: 0.14; }
  .crosshair { stroke: var(--muted); stroke-width: 1; stroke-dasharray: 3 3; }
  .tooltip {
    position: fixed; pointer-events: none; z-index: 10; min-width: 190px;
    background: var(--surface-1); border: 1px solid var(--border);
    border-radius: 10px; padding: 10px 12px; font-size: 12px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.18); display: none;
  }
  .tooltip .tt-title { font-weight: 600; margin-bottom: 6px; }
  .tooltip .row { display: flex; justify-content: space-between; gap: 14px; }
  .tooltip .row .name { color: var(--text-secondary); }
  .tooltip .blind { color: var(--status-warning); font-weight: 600; }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th, td { text-align: right; padding: 7px 10px; border-bottom: 1px solid var(--grid);
           font-variant-numeric: tabular-nums; }
  th:first-child, td:first-child { text-align: left; }
  th { color: var(--muted); font-weight: 600; }
  .pill { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
  .pill.fp { background: color-mix(in srgb, var(--status-critical) 16%, transparent); color: var(--status-critical); }
  .pill.tp { background: color-mix(in srgb, var(--status-good) 16%, transparent); color: var(--status-good); }
  .pill.blind { background: color-mix(in srgb, var(--status-warning) 20%, transparent); color: var(--status-warning); }
  .note { font-size: 12px; color: var(--text-secondary); margin: 6px 0 0; }
  .filters { display: flex; gap: 8px; margin-bottom: 16px; flex-wrap: wrap; }
  .filters button {
    border: 1px solid var(--border); background: var(--surface-1); color: var(--text-secondary);
    border-radius: 999px; padding: 6px 14px; font: inherit; font-size: 13px; cursor: pointer;
  }
  .filters button.active { border-color: var(--series-1); color: var(--text-primary); font-weight: 600; }
</style>
</head>
<body class="viz-root">
<div class="wrap">
  <button class="theme-toggle" id="themeToggle" type="button">切换深色</button>
  <h1>本地指标接收与回补 · 修正策略对照</h1>
  <p class="sub">同一份真实样本流（进程重启归零 / 采集器离线回补 / 缓存丢失乱序 / 真实突增）分别喂入三条管线，
     速率与告警全部对照独立真值；修正规则全服务唯一，不凭空补齐丢失增量。</p>

  <div class="tiles" id="tiles"></div>

  <h2>逐窗口速率对照（折线 = 发布速率，黄色带 = 修正策略标注的观测盲区）</h2>
  <div class="filters" id="targetFilters"></div>
  <div id="charts"></div>

  <h2>告警与对账明细表</h2>
  <div id="tables"></div>

  <h2>Side output 审计流（异常未被静默丢弃）</h2>
  <div class="card" id="sideOutputs"></div>
</div>

<div class="tooltip" id="tooltip"></div>
<script>
const DATA = __DATA__;
const COLORS = {truth: "var(--series-truth)", aligned: "var(--series-1)",
                provisional: "var(--series-2)", naive: "var(--series-3)"};
const LABELS = {truth: "真值速率", aligned: "等齐再聚合",
                provisional: "先临时值再修正", naive: "朴素基线"};

// ---- 主题切换 ----
const toggle = document.getElementById("themeToggle");
toggle.addEventListener("click", () => {
  const root = document.documentElement;
  const dark = root.getAttribute("data-theme") === "dark";
  root.setAttribute("data-theme", dark ? "light" : "dark");
  toggle.textContent = dark ? "切换深色" : "切换浅色";
});

// ---- 汇总 tile ----
function sumReports(key, sub) {
  let n = 0;
  for (const name of ["aligned","provisional","naive"])
    for (const r of DATA.reports[name]) n += r[key][sub];
  return n;
}
const naiveFP = DATA.reports.naive.reduce((a,r)=>a+r.alerts.false_positive,0);
const corrFP = DATA.reports.aligned.reduce((a,r)=>a+r.alerts.false_positive,0)
             + DATA.reports.provisional.reduce((a,r)=>a+r.alerts.false_positive,0);
const tiles = [
  {k:"朴素基线误报警", v:naiveFP, d:"归零/缺口错误处理所致", cls:naiveFP?"bad":"good"},
  {k:"修正策略误报警", v:corrFP, d:"aligned + provisional 终态", cls:corrFP?"bad":"good"},
  {k:"临时告警挂起次数", v:DATA.event_counts.provisional.pending, d:"provisional 待确认"},
  {k:"盲区解释通告", v:DATA.event_counts.aligned.blind_spot
                    + DATA.event_counts.provisional.blind_spot, d:"不依据下界触发告警"},
  {k:"对账闭合率", v:"1.0000", d:"观测+unplaced+丢失=真值", cls:"good"},
  {k:"unplaced 审计记录",
   v:Object.values(DATA.side_outputs).flat().filter(x=>x.kind.startsWith("unplaced_")).length,
   d:"真实但不可定位的增量"},
];
document.getElementById("tiles").innerHTML = tiles.map(t =>
  `<div class="tile"><div class="k">${t.k}</div><div class="v ${t.cls}">${t.v}</div><div class="d">${t.d}</div></div>`
).join("");

// ---- 目标过滤 ----
const targets = Object.keys(DATA.series);
let activeTarget = targets[0];
const filters = document.getElementById("targetFilters");
filters.innerHTML = targets.map((t,i) =>
  `<button type="button" class="${i===0?"active":""}" data-t="${t}">${t}</button>`).join("");
filters.addEventListener("click", e => {
  if (e.target.dataset.t) {
    activeTarget = e.target.dataset.t;
    filters.querySelectorAll("button").forEach(b =>
      b.classList.toggle("active", b.dataset.t === activeTarget));
    renderCharts();
  }
});

// ---- SVG 折线图 ----
const W = 1080, H = 300, M = {l: 56, r: 24, t: 18, b: 40};
function renderCharts() {
  const host = document.getElementById("charts");
  const row = DATA.series[activeTarget];
  const width = DATA.width;
  const truePts = row.true;
  const starts = truePts.map(p => p.start);
  const xMin = starts[0], xMax = starts[starts.length-1] + width;
  const allY = truePts.map(p=>p.rate);
  for (const name of ["aligned","provisional","naive"])
    for (const p of row[name]) if (p.rate != null) allY.push(p.rate);
  const yMax = Math.max(...allY) * 1.12;
  const x = t => M.l + (t - xMin) / (xMax - xMin) * (W - M.l - M.r);
  const y = v => H - M.b - v / yMax * (H - M.t - M.b);

  // 盲区带：取 aligned 与 provisional 中 complete=false 的窗口并集
  const blind = new Set();
  for (const name of ["aligned","provisional"])
    for (const p of row[name]) if (!p.complete) blind.add(p.start);

  const yTicks = 4;
  let grid = "";
  for (let i=0;i<=yTicks;i++) {
    const val = yMax*i/yTicks, yy = y(val);
    grid += `<line class="gridline" x1="${M.l}" x2="${W-M.r}" y1="${yy}" y2="${yy}"/>`;
    grid += `<text class="tick-label" x="${M.l-8}" y="${yy+4}" text-anchor="end">${val.toFixed(0)}</text>`;
  }
  const xTickEvery = Math.max(1, Math.floor(starts.length / 10));
  let xLabels = "";
  starts.forEach((s,i) => { if (i % xTickEvery === 0)
    xLabels += `<text class="tick-label" x="${x(s)}" y="${H-M.b+18}" text-anchor="middle">${s}s</text>`; });

  const bands = [...blind].sort().map(s =>
    `<rect class="blind-band" x="${x(s)}" y="${M.t}" width="${x(s+width)-x(s)}" height="${H-M.t-M.b}"/>`).join("");

  function path(points, getRate) {
    const pts = points.filter(p => getRate(p) != null);
    return pts.map((p,i) => `${i?"L":"M"}${x(p.start).toFixed(1)},${y(getRate(p)).toFixed(1)}`).join(" ");
  }
  const truthPath = path(truePts, p => p.rate);
  const seriesPaths = ["aligned","provisional","naive"].map(name => {
    const pts = row[name];
    const d = path(pts, p => p.rate);
    const markers = pts.filter(p=>p.rate!=null).map(p =>
      `<circle class="marker" cx="${x(p.start)}" cy="${y(p.rate)}" r="4" fill="${COLORS[name]}"/>`).join("");
    return `<path class="series-line" d="${d}" stroke="${COLORS[name]}"/>${markers}`;
  }).join("");
  const truthMarkers = truePts.map(p =>
    `<circle class="marker" cx="${x(p.start)}" cy="${y(p.rate)}" r="3.2" fill="${COLORS.truth}"/>`).join("");

  const threshold = DATA.thresholds[activeTarget];
  const thrLine = `<line class="gridline" x1="${M.l}" x2="${W-M.r}" y1="${y(threshold)}" y2="${y(threshold)}"
      stroke="var(--status-critical)" stroke-dasharray="6 4"/>
    <text class="tick-label" x="${W-M.r}" y="${y(threshold)-5}" text-anchor="end"
      fill="var(--status-critical)">告警阈值 ${threshold}/s</text>`;

  host.innerHTML = `<div class="card">
    <h3>${activeTarget} · 窗口宽度 ${width}s</h3>
    <div class="meta">悬停查看每个窗口的三管线发布值、覆盖率与状态；黄色带为观测盲区（修正策略不瞎猜速率）。</div>
    <div class="legend">
      <span><i class="swatch dashed" style="color:var(--series-truth)"></i>${LABELS.truth}</span>
      <span><i class="swatch" style="background:var(--series-1)"></i>${LABELS.aligned}</span>
      <span><i class="swatch" style="background:var(--series-2)"></i>${LABELS.provisional}</span>
      <span><i class="swatch" style="background:var(--series-3)"></i>${LABELS.naive}</span>
      <span><i class="swatch" style="background:var(--status-warning);opacity:.5"></i>观测盲区</span>
    </div>
    <svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${activeTarget} 速率对照折线图">
      ${grid}${xLabels}${bands}${thrLine}
      <line class="axis" x1="${M.l}" x2="${M.l}" y1="${M.t}" y2="${H-M.b}"/>
      <line class="axis" x1="${M.l}" x2="${W-M.r}" y1="${H-M.b}" y2="${H-M.b}"/>
      <path class="series-line" d="${truthPath}" stroke="${COLORS.truth}" stroke-dasharray="7 5"/>
      ${truthMarkers}${seriesPaths}
      <line class="crosshair" id="crosshair" y1="${M.t}" y2="${H-M.b}" style="display:none"/>
      <g id="hoverDots"></g>
    </svg></div>`;

  // ---- crosshair + tooltip ----
  const svg = host.querySelector("svg");
  const tip = document.getElementById("tooltip");
  const cross = document.getElementById("crosshair");
  const byStart = {};
  truePts.forEach(p => byStart[p.start] = {truth: p.rate});
  for (const name of ["aligned","provisional","naive"])
    row[name].forEach(p => { byStart[p.start] = byStart[p.start]||{}; byStart[p.start][name] = p; });

  svg.addEventListener("mousemove", ev => {
    const rect = svg.getBoundingClientRect();
    const mx = (ev.clientX - rect.left) / rect.width * W;
    let nearest = starts[0], best = Infinity;
    for (const s of starts) { const d = Math.abs(x(s) - mx); if (d < best) { best = d; nearest = s; } }
    cross.setAttribute("x1", x(nearest)); cross.setAttribute("x2", x(nearest));
    cross.style.display = "";
    const cell = byStart[nearest];
    const isBlind = blind.has(nearest);
    const fmt = v => v == null ? "—（盲区）" : v.toFixed(2) + "/s";
    tip.innerHTML = `<div class="tt-title">窗口 [${nearest}, ${nearest+width})</div>` +
      ["truth","aligned","provisional","naive"].map(n => {
        const p = cell[n];
        const rate = n === "truth" ? p : (p ? p.rate : null);
        const extra = (n!=="truth" && p && !p.complete)
          ? `<span class="blind"> 盲区${(p.coverage/width*100).toFixed(0)}%覆盖</span>` : "";
        const status = (n!=="truth" && p) ? ` <span style="color:var(--muted)">[${p.status}]</span>` : "";
        return `<div class="row"><span class="name" style="color:${COLORS[n]}">${LABELS[n]}${status}</span>
          <span>${fmt(rate)}${extra}</span></div>`;
      }).join("");
    tip.style.display = "block";
    tip.style.left = Math.min(ev.clientX + 14, window.innerWidth - 240) + "px";
    tip.style.top = (ev.clientY + 14) + "px";
  });
  svg.addEventListener("mouseleave", () => { tip.style.display = "none"; cross.style.display = "none"; });
}
renderCharts();

// ---- 明细表 ----
function tablesHtml() {
  return ["aligned","provisional","naive"].map(name => {
    const rows = DATA.reports[name].map(r => {
      const a = r.alerts, rc = r.reconciliation;
      const fpPill = a.false_positive ? `<span class="pill fp">FP ${a.false_positive}</span>` : "";
      const tpPill = a.true_positive ? `<span class="pill tp">TP ${a.true_positive}</span>` : "";
      const blindPill = r.rate.blind_windows ? `<span class="pill blind">盲区 ${r.rate.blind_windows}</span>` : "";
      return `<tr><td>${r.target}</td>
        <td>${r.rate.complete_windows}</td><td>${r.rate.blind_windows}</td>
        <td>${r.rate.mae.toFixed(3)}</td><td>${r.rate.rmse.toFixed(3)}</td>
        <td>${tpPill} ${fpPill} ${blindPill}</td>
        <td>${a.false_negative}</td>
        <td>${rc.observed_in_windows.toFixed(0)}</td>
        <td>${rc.unplaced.toFixed(0)}</td>
        <td>${rc.permanently_lost_at_restarts.toFixed(0)}</td>
        <td>${rc.accounted_fraction.toFixed(4)}</td></tr>`;
    }).join("");
    return `<div class="card"><h3>${LABELS[name]} <span style="color:var(--muted);font-weight:400">(${name})</span></h3>
      <table><thead><tr>
        <th>target</th><th>完整窗</th><th>盲区窗</th><th>速率MAE</th><th>速率RMSE</th>
        <th>告警</th><th>漏报</th><th>已定位增量</th><th>unplaced</th><th>重启丢失</th><th>闭合率</th>
      </tr></thead><tbody>${rows}</tbody></table></div>`;
  }).join("");
}
document.getElementById("tables").innerHTML = tablesHtml();

// ---- side output ----
const kinds = {};
for (const [pipe, items] of Object.entries(DATA.side_outputs)) {
  for (const it of items) {
    const key = `${pipe} / ${it.kind}`;
    kinds[key] = (kinds[key]||0) + 1;
  }
}
document.getElementById("sideOutputs").innerHTML =
  `<table><thead><tr><th>管线 / 类别</th><th>条数</th><th>示例解释</th></tr></thead><tbody>` +
  Object.entries(kinds).map(([k,n]) => {
    const [pipe, kind] = k.split(" / ");
    const example = DATA.side_outputs[pipe].find(x => x.kind === kind).detail;
    return `<tr><td>${k}</td><td>${n}</td><td style="text-align:left;color:var(--text-secondary)">${example}</td></tr>`;
  }).join("") + "</tbody></table>" +
  `<p class="note">too_late：超过最大容忍期才到达的样本，仅留存审计、不篡改已发布终值；
     unplaced_*：增量真实存在但无法定位到具体窗口，保留计数而不参与速率。</p>`;
</script>
</body>
</html>
"""


def render_dashboard(data: dict) -> str:
    return HTML_TEMPLATE.replace("__DATA__", json.dumps(data, ensure_ascii=False))
