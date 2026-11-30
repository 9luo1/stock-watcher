/* ============ 图表渲染（ECharts） ============ */
"use strict";

const C_UP = "#e53935";     // 红涨
const C_DOWN = "#0a9d6e";   // 绿跌
const C_MA5 = "#f6a821", C_MA10 = "#2b6de8", C_MA20 = "#9b59b6", C_MA60 = "#8d99ae";
const C_DIF = "#f6a821", C_DEA = "#2b6de8";

function fmtPrice(v) { return v == null ? "--" : Number(v).toFixed(2); }
function fmtPct(v) { return v == null ? "--" : (v > 0 ? "+" : "") + Number(v).toFixed(2) + "%"; }
function fmtBig(v, unit) {
  if (v == null || isNaN(v)) return "--";
  if (unit === "wan") return (v / 10000).toFixed(2) + "万";
  if (unit === "yi") return (v / 1e8).toFixed(2) + "亿";
  if (v >= 1e12) return (v / 1e12).toFixed(2) + "万亿";
  if (v >= 1e8) return (v / 1e8).toFixed(2) + "亿";
  if (v >= 1e4) return (v / 1e4).toFixed(2) + "万";
  return String(v);
}
function cls(v) { return v == null ? "flat" : (v > 0 ? "up" : (v < 0 ? "down" : "flat")); }
function sign(v) { return v == null ? "" : (v > 0 ? "+" : ""); }

let mainChart = null, chipsChart = null, lastChips = null, zoomBound = false;
let drawingMode = null, pendingDrawPoint = null, pendingPolylinePoints = [], klineContext = null;
let currentDrawLines = [], chartToolsReady = false, pseudoFullscreen = false;
const DRAW_COLORS = ["#f6a821", "#7c4dff", "#2b6de8", "#e53935", "#00a6a6"];


function chartDrawKey() {
  if (!klineContext) return "";
  return `stockwatcher.lines.${klineContext.code || "unknown"}.${klineContext.period || "k"}`;
}


function readDrawLines() {
  try {
    const raw = localStorage.getItem(chartDrawKey());
    const lines = raw ? JSON.parse(raw) : [];
    return Array.isArray(lines) ? lines : [];
  } catch (_) {
    return [];
  }
}


function persistDrawLines() {
  try { localStorage.setItem(chartDrawKey(), JSON.stringify(currentDrawLines)); } catch (_) {}
}


function drawPointPixel(point, api) {
  if (!point || !klineContext) return null;
  const index = klineContext.dates.indexOf(point.date);
  if (index < 0 || !isFinite(Number(point.price))) return null;
  const pixel = api.coord([index, Number(point.price)]);
  return [pixel[0], pixel[1]];
}


function extendToRect(a, b, rect, bothDirections) {
  const dx = b[0] - a[0], dy = b[1] - a[1];
  if (Math.abs(dx) < 1e-9 && Math.abs(dy) < 1e-9) return null;
  const ts = [];
  if (Math.abs(dx) > 1e-9) {
    ts.push((rect.x - a[0]) / dx, (rect.x + rect.width - a[0]) / dx);
  }
  if (Math.abs(dy) > 1e-9) {
    ts.push((rect.y - a[1]) / dy, (rect.y + rect.height - a[1]) / dy);
  }
  if (!ts.length) return null;
  if (bothDirections) {
    const t1 = Math.min(...ts), t2 = Math.max(...ts);
    return [[a[0] + dx * t1, a[1] + dy * t1], [a[0] + dx * t2, a[1] + dy * t2]];
  }
  const forward = ts.filter(t => t >= 0);
  if (!forward.length) return null;
  const t = Math.max(...forward);
  return [a, [a[0] + dx * t, a[1] + dy * t]];
}


function arrowElement(from, to, color) {
  const dx = to[0] - from[0], dy = to[1] - from[1];
  const len = Math.sqrt(dx * dx + dy * dy);
  if (len < 1) return null;
  const ux = dx / len, uy = dy / len, size = 9, wing = 5;
  return {
    type: "polygon",
    shape: { points: [to, [to[0] - ux * size + uy * wing, to[1] - uy * size - ux * wing],
                       [to[0] - ux * size - uy * wing, to[1] - uy * size + ux * wing]] },
    style: { fill: color },
  };
}


function lineElement(a, b, color, dashed) {
  if (!a || !b) return null;
  return {
    type: "line",
    shape: { x1: a[0], y1: a[1], x2: b[0], y2: b[1] },
    style: { stroke: color, lineWidth: 2, lineDash: dashed ? [6, 4] : [] },
  };
}


function buildDrawShape(line, api, rect) {
  if (!line || !rect) return;
  const color = line.color || DRAW_COLORS[0];
  const dashed = !!line.draft;
  if (line.type === "hline" && isFinite(Number(line.price))) {
    const y = api.coord([0, Number(line.price)])[1];
    return lineElement([rect.x, y], [rect.x + rect.width, y], color, true);
  }
  if (!Array.isArray(line.points) || line.points.length < 2) return;
  const points = line.points.map(p => drawPointPixel(p, api)).filter(Boolean);
  if (points.length < 2) return;
  if (line.type === "segment") return lineElement(points[0], points[1], color, dashed);
  if (line.type === "line") {
    const ext = extendToRect(points[0], points[1], rect, true);
    return ext ? lineElement(ext[0], ext[1], color, dashed) : null;
  }
  if (line.type === "ray") {
    const ext = extendToRect(points[0], points[1], rect, false);
    if (!ext) return null;
    const main = lineElement(ext[0], ext[1], color, dashed);
    const arrow = arrowElement(ext[0], ext[1], color);
    return { type: "group", children: [main, arrow].filter(Boolean) };
  }
  if (line.type === "polyline") {
    const children = [];
    for (let i = 1; i < points.length; i++) {
      const part = lineElement(points[i - 1], points[i], color, dashed);
      if (part) children.push(part);
    }
    return children.length ? { type: "group", children } : null;
  }
}


function buildUserLinesSeries() {
  const basePrice = klineContext && klineContext.items.length
    ? Number(klineContext.items[0].close) : 1;
  const lines = currentDrawLines.slice();
  if (drawingMode === "polyline" && pendingPolylinePoints.length >= 2) {
    lines.push({
      type: "polyline", points: pendingPolylinePoints.slice(), draft: true,
      color: DRAW_COLORS[currentDrawLines.length % DRAW_COLORS.length],
    });
  }
  return {
    id: "user-lines", name: "用户画线", type: "custom", coordinateSystem: "cartesian2d",
    xAxisIndex: 0, yAxisIndex: 0, z: 20, silent: true, animation: false, clip: true,
    data: lines.map((_, i) => [i, basePrice]),
    renderItem(params, api) {
      return buildDrawShape(lines[params.dataIndex], api, params.coordSys);
    },
  };
}


function refreshUserLines() {
  if (!mainChart || !klineContext) return;
  mainChart.setOption({ series: [buildUserLinesSeries()] });
}


function pixelToKlinePoint(x, y) {
  if (!mainChart || !klineContext || !mainChart.containPixel({ gridIndex: 0 }, [x, y])) return null;
  try {
    const converted = mainChart.convertFromPixel({ gridIndex: 0 }, [x, y]);
    if (!converted || converted.length < 2) return null;
    let rawX = converted[0], index;
    if (typeof rawX === "number") index = Math.round(rawX);
    else {
      index = klineContext.dates.indexOf(rawX);
      if (index < 0) index = Number(rawX);
    }
    if (!isFinite(index)) return null;
    index = Math.max(0, Math.min(klineContext.dates.length - 1, Math.round(index)));
    const price = Number(converted[1]);
    if (!isFinite(price) || !klineContext.dates[index]) return null;
    return { date: klineContext.dates[index], price: Number(price.toFixed(4)) };
  } catch (_) {
    return null;
  }
}


function showDrawAnchor(x, y) {
  if (!mainChart) return;
  mainChart.setOption({
    graphic: [{
      id: "draw-anchor", type: "circle", position: [x, y], invisible: false,
      shape: { r: 5 }, style: { fill: "#f6a821", stroke: "#fff", lineWidth: 2 },
      silent: true, z: 100,
    }],
  }, { lazyUpdate: true });
}


function hideDrawAnchor() {
  if (!mainChart) return;
  mainChart.setOption({
    graphic: [{
      id: "draw-anchor", type: "circle", invisible: true, position: [-100, -100],
      shape: { r: 5 }, style: { fill: "#f6a821", stroke: "#fff", lineWidth: 2 },
      silent: true, z: 100,
    }],
  }, { lazyUpdate: true });
}


function updateDrawHint(text) {
  const hint = document.getElementById("drawHint");
  if (!hint) return;
  hint.classList.toggle("hidden", !drawingMode);
  if (!drawingMode) return;
  const defaults = {
    hline: "点击价格位置绘制水平线；Esc 退出",
    polyline: pendingPolylinePoints.length
      ? `已选 ${pendingPolylinePoints.length} 个节点，双击/右键结束；Esc 取消`
      : "依次点击折线节点，双击/右键结束；Esc 取消",
    line: pendingDrawPoint ? "已选起点，请点击第二点确定无限直线；Esc 取消" : "点击两点绘制向两端延伸的直线；Esc 取消",
    ray: pendingDrawPoint ? "已选起点，请点击第二点确定单向线；Esc 取消" : "先点起点，再点方向点绘制单向线；Esc 取消",
    segment: pendingDrawPoint ? "已选起点，请点击终点；Esc 取消" : "单击起点，再单击终点；Esc 取消",
  };
  hint.textContent = text || defaults[drawingMode] || "点击图表开始画线；Esc 取消";
}


function updateDrawButtons() {
  document.querySelectorAll("[data-draw-mode]").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.drawMode === drawingMode);
  });
}


function setDrawMode(mode) {
  drawingMode = drawingMode === mode ? null : mode;
  pendingDrawPoint = null;
  pendingPolylinePoints = [];
  hideDrawAnchor();
  updateDrawButtons();
  updateDrawHint();
  if (mainChart) {
    try { mainChart.getZr().setCursorStyle(drawingMode ? "crosshair" : "default"); } catch (_) {}
  }
}


function cancelDrawing() {
  drawingMode = null;
  pendingDrawPoint = null;
  pendingPolylinePoints = [];
  hideDrawAnchor();
  updateDrawButtons();
  updateDrawHint();
  if (mainChart) {
    try { mainChart.getZr().setCursorStyle("default"); } catch (_) {}
  }
}


function setDrawToolsVisible(show) {
  const tools = document.getElementById("drawTools");
  if (tools) tools.classList.toggle("hidden", !show);
  if (!show) cancelDrawing();
  else { updateDrawButtons(); updateDrawHint(); }
}


function handleDrawClick(x, y) {
  if (!drawingMode || !klineContext || klineContext.period === "trend") return;
  const point = pixelToKlinePoint(x, y);
  if (!point) return;
  if (drawingMode === "hline") {
    currentDrawLines.push({
      type: "hline", price: point.price,
      color: DRAW_COLORS[currentDrawLines.length % DRAW_COLORS.length],
    });
    persistDrawLines();
    refreshUserLines();
    updateDrawHint("水平线已添加，可继续点击；Esc 退出");
    return;
  }
  if (drawingMode === "polyline") {
    const last = pendingPolylinePoints[pendingPolylinePoints.length - 1];
    if (last && last.date === point.date && last.price === point.price) return;
    pendingPolylinePoints.push(point);
    showDrawAnchor(x, y);
    refreshUserLines();
    updateDrawHint();
    return;
  }
  if (!pendingDrawPoint) {
    pendingDrawPoint = point;
    showDrawAnchor(x, y);
    updateDrawHint();
    return;
  }
  if (pendingDrawPoint.date === point.date && pendingDrawPoint.price === point.price) return;
  currentDrawLines.push({
    type: drawingMode, points: [pendingDrawPoint, point],
    color: DRAW_COLORS[currentDrawLines.length % DRAW_COLORS.length],
  });
  pendingDrawPoint = null;
  hideDrawAnchor();
  persistDrawLines();
  refreshUserLines();
  updateDrawHint("线已添加，可继续画；Esc 退出");
}


function finishPolyline() {
  if (drawingMode !== "polyline") return false;
  const points = [];
  for (const point of pendingPolylinePoints) {
    const last = points[points.length - 1];
    if (!last || last.date !== point.date || last.price !== point.price) points.push(point);
  }
  if (points.length < 2) return false;
  currentDrawLines.push({
    type: "polyline", points,
    color: DRAW_COLORS[currentDrawLines.length % DRAW_COLORS.length],
  });
  pendingPolylinePoints = [];
  hideDrawAnchor();
  persistDrawLines();
  refreshUserLines();
  updateDrawHint("折线已添加，可继续画；Esc 退出");
  return true;
}


function undoUserLine() {
  if (drawingMode === "polyline" && pendingPolylinePoints.length) {
    pendingPolylinePoints.pop();
    refreshUserLines();
    updateDrawHint();
    return;
  }
  if (!currentDrawLines.length) return;
  currentDrawLines.pop();
  persistDrawLines();
  refreshUserLines();
  updateDrawHint("已撤销上一条线，可继续画；Esc 退出");
}


function clearUserLines() {
  if (!currentDrawLines.length && !pendingPolylinePoints.length) return;
  if (!confirm("确认清除当前股票的画线吗？")) return;
  currentDrawLines = [];
  pendingPolylinePoints = [];
  hideDrawAnchor();
  persistDrawLines();
  refreshUserLines();
  updateDrawHint("已清除画线，可继续画；Esc 退出");
}


function chartPanel() { return document.querySelector(".detail-panel"); }


function resizeChartAreaSoon() {
  [40, 120, 280].forEach(ms => setTimeout(() => {
    resizeIfVisible(mainChart, document.getElementById("mainChart"));
    resizeIfVisible(chipsChart, document.getElementById("chipsChart"));
  }, ms));
}


function updateFullscreenButton() {
  const btn = document.getElementById("fullscreenBtn");
  if (!btn) return;
  const active = pseudoFullscreen || document.fullscreenElement === chartPanel();
  btn.textContent = active ? "⛶ 退出全屏" : "⛶ 全屏";
  btn.title = active ? "退出全屏" : "全屏查看走势图";
}


function setPseudoFullscreen(on) {
  const panel = chartPanel();
  if (!panel) return;
  pseudoFullscreen = !!on;
  panel.classList.toggle("chart-pseudo-fullscreen", pseudoFullscreen);
  document.body.classList.toggle("chart-fullscreen-open", pseudoFullscreen);
  updateFullscreenButton();
  resizeChartAreaSoon();
}


function toggleChartFullscreen() {
  const panel = chartPanel();
  if (!panel) return;
  if (document.fullscreenElement) {
    document.exitFullscreen().catch(() => setPseudoFullscreen(false));
    return;
  }
  if (pseudoFullscreen) { setPseudoFullscreen(false); return; }
  const request = panel.requestFullscreen || panel.webkitRequestFullscreen;
  if (!request) { setPseudoFullscreen(true); return; }
  try {
    const result = request.call(panel);
    if (result && result.catch) result.catch(() => setPseudoFullscreen(true));
  } catch (_) {
    setPseudoFullscreen(true);
  }
}


function setupChartTools() {
  if (chartToolsReady) return;
  chartToolsReady = true;
  document.querySelectorAll("[data-draw-mode]").forEach(btn => {
    btn.addEventListener("click", () => setDrawMode(btn.dataset.drawMode));
  });
  const undo = document.getElementById("drawUndo");
  const clear = document.getElementById("drawClear");
  const fullscreen = document.getElementById("fullscreenBtn");
  if (undo) undo.addEventListener("click", undoUserLine);
  if (clear) clear.addEventListener("click", clearUserLines);
  if (fullscreen) fullscreen.addEventListener("click", toggleChartFullscreen);
  document.addEventListener("fullscreenchange", () => {
    if (!document.fullscreenElement && pseudoFullscreen) setPseudoFullscreen(false);
    updateFullscreenButton();
    resizeChartAreaSoon();
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Enter" && drawingMode === "polyline") {
      event.preventDefault();
      finishPolyline();
      return;
    }
    if (event.key !== "Escape") return;
    if (drawingMode) {
      event.preventDefault();
      cancelDrawing();
    } else if (pseudoFullscreen) {
      event.preventDefault();
      setPseudoFullscreen(false);
    }
  });
}

function resizeIfVisible(chart, el) {
  // 容器不可见/未布局（0 尺寸）时跳过 resize，避免 ECharts 内部错误
  if (chart && el && el.clientWidth > 0 && el.clientHeight > 0) {
    try { chart.resize(); } catch (_) {}
  }
}

function ensureCharts() {
  const mc = document.getElementById("mainChart");
  const cc = document.getElementById("chipsChart");
  if (mainChart == null && mc) mainChart = echarts.init(mc);
  if (chipsChart == null && cc && cc.clientWidth > 0 && cc.clientHeight > 0) chipsChart = echarts.init(cc);
  if (mainChart && !zoomBound) {
    zoomBound = true;
    mainChart.on("datazoom", () => syncChipRange());
    const zr = mainChart.getZr();
    zr.on("click", event => handleDrawClick(event.offsetX, event.offsetY));
    zr.on("dblclick", () => finishPolyline());
    zr.on("contextmenu", event => {
      if (drawingMode !== "polyline") return;
      if (event && event.event && event.event.preventDefault) event.event.preventDefault();
      finishPolyline();
    });
  }
}
window.addEventListener("resize", () => {
  ensureCharts();
  resizeIfVisible(mainChart, document.getElementById("mainChart"));
  resizeIfVisible(chipsChart, document.getElementById("chipsChart"));
  if (typeof sectorChartResize === "function") sectorChartResize();
});

/* ---------- K线 + 成交量 + MACD ---------- */
function buildFutureTradingDates(lastDate, count) {
  const out = [];
  if (!lastDate) return out;
  const parts = String(lastDate).split("-").map(Number);
  if (parts.length !== 3 || parts.some(v => !isFinite(v))) return out;
  const cursor = new Date(parts[0], parts[1] - 1, parts[2]);
  while (out.length < count) {
    cursor.setDate(cursor.getDate() + 1);
    const day = cursor.getDay();
    if (day === 0 || day === 6) continue;
    const y = cursor.getFullYear();
    const m = String(cursor.getMonth() + 1).padStart(2, "0");
    const d = String(cursor.getDate()).padStart(2, "0");
    out.push(`${y}-${m}-${d}`);
  }
  return out;
}


function renderKline(kdata) {
  ensureCharts();
  if (!mainChart) return;
  const items = kdata.items || [];
  if (!items.length) { mainChart.clear(); return; }
  const actualDates = items.map(d => d.date);
  const futureDates = buildFutureTradingDates(actualDates[actualDates.length - 1], 30);
  const dates = actualDates.concat(futureDates);
  klineContext = {
    code: (typeof S !== "undefined" && S.code) || kdata.code || "",
    period: String((typeof S !== "undefined" && S.period) || kdata.klt || "101"),
    items, dates, actualDates, futureDates,
  };
  currentDrawLines = readDrawLines();
  const ohlc = items.map(d => [d.open, d.close, d.low, d.high]);
  const vols = items.map(d => ({
    value: d.volume,
    itemStyle: { color: d.close >= d.open ? C_UP : C_DOWN, opacity: .75 },
  }));
  const ma = kdata.ma || {};
  const macd = kdata.macd || {};
  const line = (name, arr, color) => ({
    name, type: "line", data: arr, smooth: true, showSymbol: false,
    lineStyle: { width: 1, color }, itemStyle: { color }, emphasis: { disabled: true },
  });
  const lastDif = macd.dif && macd.dif[macd.dif.length - 1];
  const lastDea = macd.dea && macd.dea[macd.dea.length - 1];
  const macdLine = (name, arr, color) => ({
    name, type: "line", data: arr, smooth: true, showSymbol: false,
    lineStyle: { width: 2.2, color }, itemStyle: { color },
    emphasis: { disabled: true },
    endLabel: {
      show: true, color: "#fff", fontSize: 10, fontWeight: "bold",
      backgroundColor: color, borderRadius: 3, padding: [2, 5],
      formatter: v => `${name} ${Number(v.value).toFixed(2)}`,
    },
    z: 5,
  });

  const option = {
    animation: false,
    legend: {
      data: ["K线", "MA5", "MA10", "MA20", "MA60", "DIF", "DEA"],
      top: 0, left: 10, itemWidth: 14, itemHeight: 8, textStyle: { fontSize: 11 },
    },
    axisPointer: { link: [{ xAxisIndex: "all" }], label: { backgroundColor: "#556" } },
    tooltip: {
      trigger: "axis", axisPointer: { type: "cross" },
      backgroundColor: "rgba(16,20,28,.92)", borderWidth: 0, textStyle: { color: "#fff", fontSize: 12 },
      formatter(params) {
        const i = params[0] && params[0].dataIndex;
        if (i == null) return "";
        if (!items[i]) return `<b>${dates[i] || ""}</b><br>未来趋势区`;
        const d = items[i];
        const lines = [
          `<b>${d.date}</b>`,
          `开 ${fmtPrice(d.open)}　高 ${fmtPrice(d.high)}`,
          `低 ${fmtPrice(d.low)}　收 ${fmtPrice(d.close)}`,
          `涨跌 ${fmtPct(d.pct)}　量 ${fmtBig(d.volume, "wan")}手`,
          `额 ${fmtBig(d.amount)}`,
        ];
        for (const p of params) {
          if (p.seriesName && p.seriesName !== "K线" && p.value != null && !isNaN(p.value))
            lines.push(`${p.seriesName} ${Number(p.value).toFixed(2)}`);
        }
        return lines.join("<br>");
      },
    },
    graphic: [
      { type: "text", right: 20, top: "80%", style: { text: "MACD", fill: "#9aa7bd", fontSize: 11, fontWeight: "bold" } },
      { id: "draw-anchor", type: "circle", position: [-100, -100], invisible: true,
        shape: { r: 5 }, style: { fill: "#f6a821", stroke: "#fff", lineWidth: 2 },
        silent: true, z: 100 },
    ],
    grid: [
      { left: 64, right: 16, top: 28, height: "50%" },
      { left: 64, right: 16, top: "61%", height: "13%" },
      { left: 64, right: 16, top: "78%", height: "15%" },
    ],
    xAxis: [
      { type: "category", data: dates, gridIndex: 0, boundaryGap: true, axisLine: { lineStyle: { color: "#c6cdd8" } }, axisLabel: { show: false } },
      { type: "category", data: dates, gridIndex: 1, axisLabel: { show: false } },
      { type: "category", data: dates, gridIndex: 2, axisLabel: { fontSize: 10, color: "#7a8699" } },
    ],
    yAxis: [
      { scale: true, gridIndex: 0, position: "left", axisLabel: { fontSize: 10, color: "#7a8699" }, splitLine: { lineStyle: { color: "#eef0f3" } } },
      { scale: true, gridIndex: 1, position: "left", axisLabel: { fontSize: 10, color: "#7a8699", formatter: v => fmtBig(v, "wan") }, splitLine: { show: false } },
      { scale: true, gridIndex: 2, position: "left", axisLabel: { fontSize: 10, color: "#7a8699" }, splitLine: { show: false } },
    ],
    dataZoom: [
      { type: "inside", xAxisIndex: [0, 1, 2], start: 60, end: 100, filterMode: "none" },
      { type: "slider", xAxisIndex: [0, 1, 2], start: 60, end: 100, bottom: 0, height: 16,
        borderColor: "#e3e6ea", filterMode: "none" },
    ],
    series: [
      {
        id: "kline-main", name: "K线", type: "candlestick", data: ohlc, xAxisIndex: 0, yAxisIndex: 0,
        itemStyle: { color: C_UP, color0: C_DOWN, borderColor: C_UP, borderColor0: C_DOWN },
        markArea: futureDates.length ? {
          silent: true,
          itemStyle: { color: "rgba(43,109,232,.035)" },
          label: { show: true, color: "#9aa7bd", fontSize: 11, position: "insideTop", formatter: "未来趋势区" },
          data: [[{ xAxis: futureDates[0] }, { xAxis: futureDates[futureDates.length - 1] }]],
        } : undefined,
      },
      line("MA5", ma.ma5, C_MA5), line("MA10", ma.ma10, C_MA10),
      line("MA20", ma.ma20, C_MA20), line("MA60", ma.ma60, C_MA60),
      {
        name: "成交量", type: "bar", data: vols, xAxisIndex: 1, yAxisIndex: 1,
        barWidth: "60%",
      },
      macdLine("DIF", macd.dif, "#ff9800"),
      macdLine("DEA", macd.dea, "#00c8ff"),
      {
        name: "MACD", type: "bar", data: (macd.hist || []).map(h => ({
          value: h,
          itemStyle: { color: h >= 0 ? C_UP : C_DOWN, opacity: .95 },
        })), xAxisIndex: 2, yAxisIndex: 2, barWidth: "62%",
      },
      buildUserLinesSeries(),
    ],
  };
  mainChart.setOption(option, true);
}

/* ---------- 分时 ---------- */
function renderTrends(tdata) {
  ensureCharts();
  if (!mainChart) return;
  klineContext = null;
  currentDrawLines = [];
  cancelDrawing();
  const items = tdata.items || [];
  if (!items.length) { mainChart.clear(); return; }
  const times = items.map(d => d.time);
  const prices = items.map(d => d.price);
  const avgs = items.map(d => d.avg);
  const vols = items.map(d => ({
    value: d.volume,
    itemStyle: { color: (d.price >= (tdata.pre_close || 0)) ? C_UP : C_DOWN, opacity: .7 },
  }));
  const pre = tdata.pre_close;
  // 涨跌幅 = (价-昨收)/昨收*100，用于右侧 Y 轴
  const pcts = prices.map(p => pre ? ((p - pre) / pre * 100) : null);
  // 价格数据全为空时（停牌/数据异常）清空图表，避免 Y 轴出现 Infinity 导致内部错误
  const validPrices = prices.filter(v => v != null && isFinite(v));
  if (!validPrices.length) { mainChart.clear(); return; }
  let vmin = Math.min(...validPrices);
  let vmax = Math.max(...validPrices);
  const pad = Math.max((vmax - vmin) * 0.06, pre * 0.002);
  vmin -= pad; vmax += pad;
  const pmin = pre ? (vmin - pre) / pre * 100 : -1;
  const pmax = pre ? (vmax - pre) / pre * 100 : 1;
  const option = {
    animation: false,
    tooltip: {
      trigger: "axis", axisPointer: { type: "cross" },
      backgroundColor: "rgba(16,20,28,.92)", borderWidth: 0, textStyle: { color: "#fff", fontSize: 12 },
      formatter(params) {
        const i = params[0] && params[0].dataIndex;
        if (i == null || !items[i]) return "";
        const d = items[i];
        return `<b>${d.time}</b><br>价格 ${fmtPrice(d.price)}<br>均价 ${fmtPrice(d.avg)}<br>量 ${fmtBig(d.volume, "wan")}手`;
      },
    },
    grid: [
      { left: 64, right: 64, top: 12, height: "68%" },
      { left: 64, right: 64, top: "84%", height: "10%" },
    ],
    xAxis: [
      { type: "category", data: times, gridIndex: 0, axisLabel: { show: false } },
      { type: "category", data: times, gridIndex: 1, axisLabel: { fontSize: 10, color: "#7a8699", interval: Math.ceil(times.length / 6) } },
    ],
    yAxis: [
      { min: vmin, max: vmax, gridIndex: 0, position: "left", axisLabel: { fontSize: 10, color: "#7a8699" }, splitLine: { lineStyle: { color: "#eef0f3" } }, axisLine: { lineStyle: { color: "#c6cdd8" } } },
      { min: pmin, max: pmax, gridIndex: 0, position: "right", axisLabel: { fontSize: 10, color: "#7a8699", formatter: v => (v > 0 ? "+" : "") + v.toFixed(2) + "%" }, splitLine: { show: false }, axisLine: { lineStyle: { color: "#c6cdd8" } } },
      { scale: true, gridIndex: 1, position: "left", axisLabel: { fontSize: 10, color: "#7a8699", formatter: v => fmtBig(v, "wan") }, splitLine: { show: false } },
    ],
    dataZoom: [{ type: "inside", xAxisIndex: [0, 1] }],
    series: [
      {
        name: "价格", type: "line", data: prices, showSymbol: false, smooth: true,
        lineStyle: { width: 1.4, color: "#2b6de8" }, itemStyle: { color: "#2b6de8" },
        areaStyle: { color: { type: "linear", x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: "rgba(43,109,232,.25)" }, { offset: 1, color: "rgba(43,109,232,.02)" }] } },
        markLine: pre ? {
          symbol: "none", silent: true, label: { formatter: "昨收 " + fmtPrice(pre), color: "#7a8699", fontSize: 10, position: "end" },
          lineStyle: { color: "#9aa7bd", type: "dashed", width: 1 },
          data: [{ yAxis: pre }],
        } : undefined,
      },
      { name: "均价", type: "line", data: avgs, showSymbol: false, smooth: true, lineStyle: { width: 1, color: "#f6a821" }, itemStyle: { color: "#f6a821" } },
      {
        name: "涨跌幅", type: "line", data: pcts, xAxisIndex: 0, yAxisIndex: 1,
        showSymbol: false, silent: true, tooltip: { show: false },
        lineStyle: { width: 0, opacity: 0 }, itemStyle: { opacity: 0 }, z: 0,
      },
      { name: "成交量", type: "bar", data: vols, xAxisIndex: 1, yAxisIndex: 2, barWidth: "60%" },
    ],
  };
  mainChart.setOption(option, true);
}

/* ---------- 筹码分布（横向柱状） ---------- */
function buildChipsOption(cdata) {
  const prices = cdata.prices || [], amounts = cdata.amounts || [];
  if (!prices.length) return null;
  const avg = cdata.avg_cost;
  const colors = amounts.map((a, i) =>
    prices[i] <= (cdata.cur_price || 0) ? "#e05a5a" : "#5a86d9");
  return {
    animation: false,
    grid: { left: 8, right: 58, top: 6, bottom: 6 },
    xAxis: { type: "value", show: false, max: Math.max(...amounts) * 1.1 },
    yAxis: {
      type: "category", data: prices, inverse: true, axisLine: { show: false },
      axisTick: { show: false }, axisLabel: { fontSize: 9, color: "#7a8699" },
    },
    tooltip: {
      trigger: "axis", axisPointer: { type: "shadow" },
      backgroundColor: "rgba(16,20,28,.92)", borderWidth: 0,
      textStyle: { color: "#fff", fontSize: 11 },
      formatter(params) {
        const i = params[0] && params[0].dataIndex;
        if (i == null) return "";
        return `价格 ${fmtPrice(prices[i])}<br>筹码 ${Number(amounts[i]).toFixed(2)}%`;
      },
    },
    series: [{
      type: "bar", data: amounts.map((a, i) => ({ value: a, itemStyle: { color: colors[i] } })),
      barWidth: "70%",
      markLine: avg ? {
        symbol: "none", silent: true,
        label: { formatter: "成本 " + fmtPrice(avg), color: "#f6a821", fontSize: 9, position: "end" },
        lineStyle: { color: "#f6a821", type: "dashed", width: 1 },
        data: [{ yAxis: avg }],
      } : undefined,
    }],
  };
}

function renderChips(cdata) {
  ensureCharts();
  if (!chipsChart) return;
  lastChips = cdata;
  const option = buildChipsOption(cdata);
  chipsChart.setOption(option || {}, true);
}

function setChipRange(min, max) {
  // 让筹码分布跟随主图可视价格区间（过滤显示），无有效区间时显示全量
  if (!chipsChart || !lastChips) return;
  const prices = lastChips.prices || [], amounts = lastChips.amounts || [];
  if (!prices.length) { chipsChart.clear(); return; }
  if (!(isFinite(min) && isFinite(max)) || max <= min) {
    chipsChart.setOption(buildChipsOption(lastChips) || {}, true);
    return;
  }
  const idx = [];
  prices.forEach((p, i) => { if (p >= min && p <= max) idx.push(i); });
  if (idx.length < 2) { chipsChart.setOption(buildChipsOption(lastChips) || {}, true); return; }
  const sub = {
    prices: idx.map(i => prices[i]),
    amounts: idx.map(i => amounts[i]),
    avg_cost: lastChips.avg_cost,
    cur_price: lastChips.cur_price,
  };
  chipsChart.setOption(buildChipsOption(sub) || {}, true);
}
