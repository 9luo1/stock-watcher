/* ============ A股看盘 前端主逻辑 ============ */
"use strict";

/* ---------- 全局状态 ---------- */
let sectorChart = null;   // 板块热点图表实例
let quoteReqSeq = 0, chartReqSeq = 0, chipsReqSeq = 0, fflowReqSeq = 0;
function sectorChartResize() {
  resizeIfVisible(sectorChart, document.getElementById("sectorChart"));
}
const S = {
  page: 1, size: 50, kw: "", market: "全部", sort: "pct", order: "desc",
  code: null, name: "", period: "trend",
  lastKline: null, lastQuote: null, chipsVisible: true,
  alerts: [], triggeredIds: new Set(),
  sumCat: "up_ge20", sumItems: [], sumRunning: false, sumTimer: null,
  sumCache: new Map(), sumReqSeq: 0,
  sideCat: "days_ge3", sideItems: [], sideCache: new Map(), sideReqSeq: 0,
  sector: null,            // {code, name} 板块过滤
  sectorType: "industry",  // industry / concept
  sectorSort: "pct",       // pct / main_net
  sectors: [],
};

/* ---------- 工具 ---------- */
const $ = id => document.getElementById(id);
async function api(path, opts = {}) {
  const r = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!r.ok) {
    let msg = "请求失败 " + r.status;
    try { const e = await r.json(); if (e.detail) msg = e.detail; } catch (_) {}
    throw new Error(msg);
  }
  return r.json();
}
function toast(title, msg = "", type = "") {
  const t = $("toast");
  t.innerHTML = `<div class="t-title">${title}</div><div>${msg}</div>`;
  t.className = "toast " + type;
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.add("hidden"), 6000);
}
function debounce(fn, ms) {
  let id; return (...a) => { clearTimeout(id); id = setTimeout(() => fn(...a), ms); };
}

/* ---------- 标签页切换 ---------- */
document.querySelectorAll(".tab").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach(b => b.classList.remove("active"));
    document.querySelectorAll(".tab-page").forEach(p => p.classList.remove("active"));
    btn.classList.add("active");
    $("tab-" + btn.dataset.tab).classList.add("active");
    if (btn.dataset.tab === "summary") loadSummary();
    if (btn.dataset.tab === "sideways") loadSideways();
    if (btn.dataset.tab === "alert") loadAlerts();
    if (btn.dataset.tab === "sector") loadSectors();
    setTimeout(() => {
      // 只 resize 当前激活标签页内的图表，且容器必须有实际尺寸
      const activePage = document.querySelector(".tab-page.active");
      if (!activePage) return;
      if (activePage.id === "tab-market") {
        resizeIfVisible(mainChart, document.getElementById("mainChart"));
        resizeIfVisible(chipsChart, document.getElementById("chipsChart"));
      } else if (activePage.id === "tab-sector") {
        sectorChartResize();
      }
    }, 80);
  });
});

/* ---------- 指数条 ---------- */
async function loadIndices() {
  try {
    const d = await api("/api/market/indices");
    const bar = $("indicesBar");
    bar.innerHTML = (d.list || []).map(i => {
      const c = cls(i.pct);
      return `<div class="idx-card" title="${i.name}">
        <div class="nm">${i.name}</div>
        <div class="pr ${c}">${fmtPrice(i.price)}</div>
        <div class="pc ${c}">${sign(i.pct)}${fmtPct(i.pct)}</div>
      </div>`;
    }).join("");
  } catch (e) { /* 忽略，下次重试 */ }
}

/* ---------- 数据源状态 ---------- */
async function loadStatus() {
  try {
    const d = await api("/api/status");
    const src = d.list_source === "eastmoney" ? "东方财富"
      : d.list_source === "sina" ? "新浪财经"
      : d.list_source === "tencent-cache" ? "腾讯(缓存代码表)"
      : "未知";
    $("srcLine").textContent = `数据源：${src} · ${d.quotes_count} 只A股 · 更新 ${d.quotes_updated_at || "--"}`;
  } catch (e) {
    $("srcLine").textContent = "数据源连接失败";
  }
}

/* ---------- 行情列表 ---------- */
const COLS = [
  { key: "code", label: "代码" },
  { key: "name", label: "名称", left: true },
  { key: "price", label: "最新价" },
  { key: "pct", label: "涨跌幅" },
  { key: "chg", label: "涨跌额" },
  { key: "open", label: "今开" },
  { key: "prev_close", label: "昨收" },
  { key: "high", label: "最高" },
  { key: "low", label: "最低" },
  { key: "volume", label: "成交量", fmt: v => fmtBig(v, "wan") + "手" },
  { key: "amount", label: "成交额", fmt: v => fmtBig(v) },
  { key: "turnover", label: "换手率", fmt: v => v == null ? "--" : v.toFixed(2) + "%" },
  { key: "vol_ratio", label: "量比" },
  { key: "pe", label: "市盈率" },
  { key: "total_mv", label: "总市值", fmt: v => fmtBig(v) },
];

function renderHead() {
  $("stockHead").innerHTML = COLS.map(c =>
    `<th class="${c.key === "name" ? "" : "sortable"}" data-key="${c.key}">${c.label}${S.sort === c.key ? (S.order === "desc" ? " ↓" : " ↑") : ""}</th>`
  ).join("");
  document.querySelectorAll("#stockHead th[data-key]").forEach(th => {
    th.addEventListener("click", () => {
      const k = th.dataset.key;
      if (S.sort === k) S.order = S.order === "desc" ? "asc" : "desc";
      else { S.sort = k; S.order = "desc"; }
      S.page = 1; renderHead(); loadQuotes();
    });
  });
}

async function loadQuotes() {
  try {
    const qs = new URLSearchParams({
      kw: S.kw, market: S.market, sort: S.sort, order: S.order,
      page: S.page, size: S.size,
      sector: S.sector ? S.sector.code : "",
    });
    const d = await api("/api/market/quotes?" + qs.toString());
    const rows = (d.quotes || []).map(q => {
      const c = cls(q.pct);
      const pctTxt = q.pct == null ? "--" : `${sign(q.pct)}${q.pct.toFixed(2)}%`;
      const selected = S.code === q.code ? "selected" : "";
      return `<tr class="${selected}" data-code="${q.code}" data-name="${q.name}">` +
        COLS.map(col => {
          let v = q[col.key];
          let txt = col.fmt ? col.fmt(v) : (v == null ? "--" : (typeof v === "number" ? Number(v).toFixed(2) : v));
          let extra = "";
          if (col.key === "name") extra = ` <span class="mkt-tag" style="font-size:10px">${q.market_name}</span>`;
          if (col.key === "price") return `<td class="${c}">${txt}</td>`;
          if (col.key === "pct" || col.key === "chg") return `<td class="${c}">${txt}</td>`;
          return `<td>${txt}${extra}</td>`;
        }).join("") + `</tr>`;
    }).join("");
    $("stockBody").innerHTML = rows;
    $("pgInfo").textContent = `第 ${d.page}/${Math.max(1, Math.ceil(d.total / d.size))} 页 · 共 ${d.total} 只`;
    bindRows();
    if (!S.code) {
      const first = $("stockBody").querySelector("tr");
      if (first) selectStock(first.dataset.code, first.dataset.name);
    }
  } catch (e) {
    toast("行情加载失败", e.message, "err");
  }
}
function bindRows() {
  document.querySelectorAll("#stockBody tr").forEach(tr => {
    tr.addEventListener("click", () => {
      const code = tr.dataset.code, name = tr.dataset.name;
      selectStock(code, name);
      document.querySelectorAll("#stockBody tr").forEach(r => r.classList.remove("selected"));
      tr.classList.add("selected");
    });
  });
}
function pagerMove(delta) {
  S.page = Math.max(1, S.page + delta); loadQuotes();
}
$("pgFirst").onclick = () => { S.page = 1; loadQuotes(); };
$("pgPrev").onclick = () => pagerMove(-1);
$("pgNext").onclick = () => pagerMove(1);
$("pgLast").onclick = () => { S.page = 9999; loadQuotes(); };
$("mktFilter").onchange = e => { S.market = e.target.value; S.page = 1; loadQuotes(); };
$("kwInput").oninput = debounce(e => { S.kw = e.target.value.trim(); S.page = 1; loadQuotes(); }, 350);

/* ---------- 股票详情 ---------- */
async function selectStock(code, name) {
  if (S.code !== code) S.lastKline = null;
  S.code = code; S.name = name || "";
  if (typeof cancelDrawing === "function") cancelDrawing();
  setDrawToolsVisible(false);
  document.querySelectorAll("#stockBody tr").forEach(r =>
    r.classList.toggle("selected", r.dataset.code === code));
  if (!S.name) {
    try {
      const q = await api("/api/stock/quote?code=" + code);
      S.name = q.name;
    } catch (_) {}
  }
  loadQuote();
  loadKlineOrTrend();
  if (S.chipsVisible) loadChips();
  loadFFlow();
}
async function loadQuote() {
  const seq = ++quoteReqSeq, code = S.code;
  try {
    const q = await api("/api/stock/quote?code=" + encodeURIComponent(code));
    if (seq !== quoteReqSeq || code !== S.code) return;
    S.lastQuote = q;
    const c = cls(q.pct);
    $("dName").textContent = q.name || S.name || S.code;
    $("dCode").textContent = q.code;
    $("dMarket").textContent = q.market_name || "-";
    $("dPrice").textContent = fmtPrice(q.price);
    $("dPrice").className = "big-price " + c;
    $("dChg").textContent = `${sign(q.chg)}${q.chg == null ? "--" : q.chg.toFixed(2)}  ${fmtPct(q.pct)}`;
    $("dChg").className = "chg " + c;
    const stats = [
      ["今开", fmtPrice(q.open)], ["昨收", fmtPrice(q.prev_close)],
      ["最高", fmtPrice(q.high)], ["最低", fmtPrice(q.low)],
      ["成交量", fmtBig(q.volume, "wan") + "手"], ["成交额", fmtBig(q.amount)],
      ["换手率", q.turnover == null ? "--" : q.turnover.toFixed(2) + "%"],
      ["量比", q.vol_ratio == null ? "--" : q.vol_ratio.toFixed(2)],
      ["市盈率(动)", q.pe == null ? "--" : q.pe.toFixed(2)],
      ["振幅", q.amplitude == null ? "--" : q.amplitude.toFixed(2) + "%"],
      ["总市值", fmtBig(q.total_mv)], ["流通市值", fmtBig(q.float_mv)],
    ];
    $("dStats").innerHTML = stats.map(s =>
      `<div class="stat"><div class="k">${s[0]}</div><div class="v">${s[1]}</div></div>`).join("");
  } catch (e) {
    toast("个股行情失败", e.message, "err");
  }
}
async function loadKlineOrTrend() {
  const seq = ++chartReqSeq, code = S.code, period = S.period;
  setDrawToolsVisible(period !== "trend");
  if (S.period === "trend") {
    try {
      const d = await api("/api/stock/trends?code=" + encodeURIComponent(code));
      if (seq !== chartReqSeq || code !== S.code || period !== S.period) return;
      renderTrends(d);
      if ($("chipsPanel").classList.contains("hidden") === false) syncChipRange();
    } catch (e) { toast("分时获取失败", e.message, "err"); }
  } else {
    try {
      const d = await api(`/api/stock/kline?code=${encodeURIComponent(code)}&klt=${period}&fqt=1&lmt=250`);
      if (seq !== chartReqSeq || code !== S.code || period !== S.period) return;
      S.lastKline = d;
      renderKline(d);
      if (S.chipsVisible) syncChipRange();
    } catch (e) { toast("K线获取失败", e.message, "err"); }
  }
}
async function loadChips() {
  const seq = ++chipsReqSeq, code = S.code;
  try {
    const d = await api("/api/stock/chips?code=" + encodeURIComponent(code) + "&days=120");
    if (seq !== chipsReqSeq || code !== S.code) return;
    renderChips(d);
    $("chipsMeta").innerHTML =
      `平均成本 <b>${fmtPrice(d.avg_cost)}</b> · 获利比例 <b style="color:${d.profit_ratio >= 50 ? "var(--up)" : "var(--down)"}">${d.profit_ratio == null ? "--" : d.profit_ratio + "%"}</b>`;
  } catch (e) { /* 忽略 */ }
}
function syncChipRange() {
  // 让筹码分布的价格轴跟随主图可视范围（尽力而为）
  const k = S.lastKline;
  if (!k || !chipsChart) return;
  try {
    const opt = mainChart.getOption();
    const z = (opt.dataZoom || []).find(x => x.type === "inside");
    if (z && Array.isArray(z.start)) {
      const items = k.items;
      const axisLength = (opt.xAxis && opt.xAxis[0] && Array.isArray(opt.xAxis[0].data))
        ? opt.xAxis[0].data.length : items.length;
      const a = Math.floor(axisLength * z.start[0] / 100);
      const b = Math.ceil(axisLength * z.end[0] / 100);
      const slice = items.slice(Math.max(0, a), Math.max(1, b));
      let lo = Infinity, hi = -Infinity;
      slice.forEach(d => { lo = Math.min(lo, d.low); hi = Math.max(hi, d.high); });
      if (isFinite(lo) && isFinite(hi)) setChipRange(lo, hi);
    }
  } catch (_) {}
}
document.querySelectorAll(".period").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".period").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    S.period = btn.dataset.klt;
    loadKlineOrTrend();
  });
});
$("chipsToggle").onchange = e => {
  S.chipsVisible = e.target.checked;
  $("chipsPanel").classList.toggle("hidden", !S.chipsVisible);
  if (S.chipsVisible) loadChips();
  setTimeout(() => resizeIfVisible(mainChart, document.getElementById("mainChart")), 30);
};


/* ---------- 板块过滤 ---------- */
function renderSectorBadge() {
  const b = $("sectorBadge");
  if (S.sector) {
    b.classList.remove("hidden");
    b.textContent = "板块：" + S.sector.name + "  ✕";
    b.onclick = clearSectorFilter;
  } else {
    b.classList.add("hidden");
    b.onclick = null;
  }
}
function clearSectorFilter() {
  S.sector = null; S.page = 1;
  renderSectorBadge();
  loadQuotes();
}
function setSectorFilter(code, name) {
  S.sector = { code, name }; S.page = 1;
  renderSectorBadge();
  document.querySelector('.tab[data-tab="market"]').click();
  loadQuotes();
}

/* ---------- 资金流向 ---------- */
async function loadFFlow() {
  if (!S.code) return;
  const seq = ++fflowReqSeq, code = S.code;
  try {
    const d = await api("/api/stock/fflow?code=" + encodeURIComponent(code));
    if (seq !== fflowReqSeq || code !== S.code) return;
    renderFFlow(d);
  } catch (_) { /* 资金流接口偶发不可用，静默 */ }
}
function renderFFlow(d) {
  if (d && d.available === false) {
    $("fflowDate").textContent = "";
    $("fflowBars").innerHTML = `<div class="hint" style="text-align:center;padding:4px 0">暂无资金流数据（盘前/数据生成中）</div>`;
    return;
  }
  const amount = S.lastQuote ? S.lastQuote.amount : null;
  $("fflowDate").textContent = d.date || "";
  const rows = [
    { name: "主力", net: d.main },
    { name: "机构·超大单", net: d.super },
    { name: "大户·大单", net: d.large },
    { name: "中户·中单", net: d.medium },
    { name: "散户·小单", net: d.small },
  ];
  const maxAbs = Math.max(1, ...rows.map(r => Math.abs(r.net || 0)));
  $("fflowBars").innerHTML = rows.map(r => {
    const net = r.net || 0;
    const w = Math.max(1.5, Math.abs(net) / maxAbs * 50);
    const left = net >= 0 ? 50 : 50 - w;
    const c = net >= 0 ? "up" : "down";
    const bg = net >= 0 ? "var(--up)" : "var(--down)";
    const pct = amount ? (net / amount * 100) : null;
    return `<div class="ff-row">
      <div class="nm">${r.name}</div>
      <div class="bar-wrap"><div class="fill" style="left:${left}%;width:${w}%;background:${bg}"></div></div>
      <div class="net ${c}">${net > 0 ? "+" : ""}${fmtBig(net)}</div>
      <div class="pct">${pct == null ? "--" : (pct > 0 ? "+" : "") + pct.toFixed(2) + "%"}</div>
    </div>`;
  }).join("");
}

/* ---------- 板块热点 ---------- */
function ensureSectorChart() {
  const el = document.getElementById("sectorChart");
  if (el && sectorChart == null) sectorChart = echarts.init(el);
}
async function loadSectors() {
  try {
    const d = await api("/api/sectors?type=" + S.sectorType);
    S.sectors = d.list || [];
    renderSectors();
    $("sectorEmpty").classList.toggle("hidden", S.sectors.length > 0);
    $("sectorTime").textContent = "更新 " + new Date().toLocaleTimeString("zh-CN", { hour12: false });
  } catch (e) {
    $("sectorEmpty").textContent = "板块加载失败：" + e.message;
    $("sectorEmpty").classList.remove("hidden");
  }
}
function renderSectors() {
  ensureSectorChart();
  const rows = [...S.sectors];
  const key = S.sectorSort;
  rows.sort((a, b) => ((b[key] ?? -Infinity)) - ((a[key] ?? -Infinity)));
  $("sectorBody").innerHTML = rows.map(r => {
    const c = cls(r.pct);
    return `<tr data-code="${r.code}" data-name="${r.name}">
      <td>${r.name}</td>
      <td class="${c}">${r.pct == null ? "--" : sign(r.pct) + r.pct.toFixed(2) + "%"}</td>
      <td class="${cls(r.main_net)}">${r.main_net == null ? "--" : (r.main_net > 0 ? "+" : "") + fmtBig(r.main_net)}</td>
      <td>${r.up_count == null && r.down_count == null ? "-- / --" : `${r.up_count ?? 0} / ${r.down_count ?? 0}`}</td>
      <td>${r.leader_name || "--"}${r.leader_code ? ` <span class="code">${r.leader_code}</span>` : ""}</td>
    </tr>`;
  }).join("");
  $("sectorBody").querySelectorAll("tr").forEach(tr => {
    tr.addEventListener("click", () => setSectorFilter(tr.dataset.code, tr.dataset.name));
  });
  if (sectorChart) {
    const isNet = key === "main_net";
    const top = rows.slice(0, 15).reverse();
    sectorChart.setOption({
      animation: false,
      grid: { left: 96, right: 72, top: 10, bottom: 10 },
      tooltip: {
        trigger: "axis", axisPointer: { type: "shadow" },
        backgroundColor: "rgba(16,20,28,.92)", borderWidth: 0,
        textStyle: { color: "#fff", fontSize: 11 },
        formatter: params => {
          const i = params[0] && params[0].dataIndex;
          const r = top[i];
          if (!r) return "";
          return `<b>${r.name}</b><br>涨跌 ${sign(r.pct)}${r.pct == null ? "--" : r.pct.toFixed(2) + "%"}<br>主力净流入 ${r.main_net == null ? "--" : fmtBig(r.main_net)}<br>上涨/下跌 ${r.up_count == null && r.down_count == null ? "--/--" : `${r.up_count ?? 0}/${r.down_count ?? 0}`}`;
        },
      },
      xAxis: {
        type: "value",
        axisLabel: { fontSize: 10, color: "#7a8699", formatter: isNet ? v => fmtBig(v) : v => v + "%" },
      },
      yAxis: {
        type: "category", data: top.map(r => r.name),
        axisLabel: { fontSize: 10, color: "#7a8699" },
      },
      series: [{
        type: "bar", barWidth: "60%",
        data: top.map(r => ({
          value: r[key],
          itemStyle: { color: (isNet ? r.main_net : r.pct) >= 0 ? C_UP : C_DOWN },
        })),
        label: {
          show: true, position: "right", fontSize: 10,
          color: "#5a6472",
          formatter: p => isNet ? fmtBig(p.value) : (p.value == null ? "--" : p.value.toFixed(2) + "%"),
        },
      }],
    }, true);
    sectorChartResize();
  }
}

/* ---------- 预警 ---------- */
async function loadAlerts() {
  try {
    const d = await api("/api/alerts");
    S.alerts = d.alerts || [];
    renderAlerts();
  } catch (e) { toast("预警加载失败", e.message, "err"); }
}
function renderAlerts() {
  const body = $("alertBody");
  const items = S.alerts;
  $("alertEmpty").classList.toggle("hidden", items.length > 0);
  $("alertInfo").textContent = items.length ? `共 ${items.length} 条` : "";
  let trig = 0;
  body.innerHTML = items.map(a => {
    const lp = a.last_price;
    const trg = a.triggered;
    if (trg) trig++;
    const c = trg ? "up" : cls(a.last_price != null ? a.last_price - a.trigger_price : 0);
    const st = trg ? "已触发" : (a.enabled ? "监控中" : "已暂停");
    const stCls = trg ? "status-trig" : (a.enabled ? "status-on" : "status-off");
    return `<tr class="${trg ? "alert-triggered-row" : ""}">
      <td>${a.name} <span class="code">${a.code}</span></td>
      <td>${fmtPrice(a.base_price)}</td>
      <td>${a.threshold_pct}%</td>
      <td>${fmtPrice(a.trigger_price)}</td>
      <td class="${cls(lp != null ? a.trigger_price - lp : 0)}">${fmtPrice(lp)}</td>
      <td>${a.diff_to_trigger == null ? "--" : sign(a.diff_to_trigger) + a.diff_to_trigger.toFixed(2) + "%"}</td>
      <td><span class="status-pill ${stCls}">${st}</span></td>
      <td>
        <label class="chk"><input type="checkbox" ${a.enabled ? "checked" : ""} data-act="toggle" data-id="${a.id}">启用</label>
        <button class="btn danger small" data-act="del" data-id="${a.id}">删除</button>
      </td>
    </tr>`;
  }).join("");
  $("alertBadge").textContent = trig;
  $("alertBadge").classList.toggle("hidden", trig === 0);
  body.querySelectorAll("[data-act]").forEach(el => {
    el.addEventListener("click", async () => {
      const id = el.dataset.id;
      if (el.dataset.act === "del") {
        await api("/api/alerts/" + id, { method: "DELETE" });
        loadAlerts();
      } else if (el.dataset.act === "toggle") {
        await api("/api/alerts/" + id, { method: "PUT", body: JSON.stringify({ enabled: el.checked }) });
        loadAlerts();
      }
    });
  });
}
async function pollAlertStatus() {
  try {
    const d = await api("/api/alerts/status");
    S.alerts = d.alerts || [];
    renderAlerts();
    for (const ev of (d.new_events || [])) {
      toast(`⚠ 跌破预警：${ev.name} (${ev.code})`,
        `现价 ${fmtPrice(ev.last_price)} ≤ 触发价 ${fmtPrice(ev.trigger_price)}（-${ev.threshold_pct}%）`, "warn");
      notifyBrowser(ev);
    }
  } catch (_) {}
}
function notifyBrowser(ev) {
  try {
    if (!("Notification" in window)) return;
    if (Notification.permission === "granted") {
      new Notification(`A股看盘：${ev.name} 跌破预警`, {
        body: `现价 ${fmtPrice(ev.last_price)}，已跌破 ${ev.threshold_pct}% 阈值（触发价 ${fmtPrice(ev.trigger_price)}）`,
      });
    } else if (Notification.permission === "default") {
      Notification.requestPermission();
    }
  } catch (_) {}
}
let aFillTimer = null;
$("aCode").oninput = debounce(async e => {
  const code = e.target.value.trim();
  if (!/^\d{6}$/.test(code)) { $("aName").textContent = ""; return; }
  try {
    const q = await api("/api/stock/quote?code=" + code);
    $("aName").textContent = `${q.name}  现价 ${fmtPrice(q.price)}`;
    $("aBase").placeholder = "默认=" + fmtPrice(q.price);
    if (!$("aBase").value) $("aBase").value = q.price;
  } catch (err) {
    $("aName").textContent = "未找到该代码";
  }
}, 400);
$("aAdd").onclick = async () => {
  const code = $("aCode").value.trim();
  const base = parseFloat($("aBase").value);
  const thr = parseFloat($("aThr").value);
  if (!/^\d{6}$/.test(code) || !(base > 0) || !(thr > 0 && thr <= 100)) {
    toast("请填写正确的代码、参考价和阈值", "", "err"); return;
  }
  try {
    await api("/api/alerts", { method: "POST", body: JSON.stringify({ code, base_price: base, threshold_pct: thr, enabled: $("aEnabled").checked }) });
    toast("预警已添加", `${code} 跌破 ${thr}% 时提醒`);
    loadAlerts();
  } catch (e) { toast("添加失败", e.message, "err"); }
};

/* ---------- 月度总结 ---------- */
const SUM_CATS = [
  { key: "up_ge20", label: "涨幅 ≥20%", color: "var(--up)" },
  { key: "up_10_20", label: "涨幅 10%~20%", color: "var(--up)" },
  { key: "down_10_20", label: "跌幅 10%~20%", color: "var(--down)" },
  { key: "down_ge20", label: "跌幅 ≥20%", color: "var(--down)" },
];
async function loadSummary() {
  const market = $("sumMarket").value;
  const category = S.sumCat || "up_ge20";
  const cacheKey = market + "|" + category;
  if (S.sumCache.has(cacheKey)) {
    S.sumReqSeq += 1;
    const cached = S.sumCache.get(cacheKey);
    S.sumItems = cached.items || [];
    renderSummary(cached.counts || {}, cached.trade_date);
    return;
  }
  const seq = ++S.sumReqSeq;
  try {
    const d = await api(`/api/summary?market=${encodeURIComponent(market)}&category=${category}`);
    if (seq !== S.sumReqSeq) return;
    S.sumItems = d.items || [];
    if (d.cached) S.sumCache.set(cacheKey, d);
    const counts = d.counts || {};
    if (!d.cached && !d.items.length) {
      $("sumEmpty").textContent = "尚未生成数据，正在后台计算首次需要几分钟…";
      $("sumEmpty").classList.remove("hidden");
      await api("/api/summary/rebuild?force=false", { method: "POST" });
      pollSummaryProgress();
    }
    renderSummary(counts, d.trade_date);
  } catch (e) {
    if (seq !== S.sumReqSeq) return;
    $("sumEmpty").textContent = "加载失败：" + e.message;
    $("sumEmpty").classList.remove("hidden");
  }
}
function renderSummary(counts, tradeDate) {
  $("sumKpis").innerHTML = SUM_CATS.map(c =>
    `<div class="kpi"><div class="num" style="color:${c.color}">${counts[c.key] || 0}</div><div class="lb">${c.label}</div></div>`
  ).join("");
  const meta = `统计区间：截至 ${tradeDate || "--"} 往前约22个交易日（一个月）`;
  $("sumMeta").textContent = meta;
  renderSumTable();
}
function renderSumTable() {
  const body = $("sumBody");
  const rows = S.sumItems;
  $("sumEmpty").classList.toggle("hidden", rows.length > 0);
  $("sumEmpty").textContent = rows.length ? "" : "该分类暂无股票";
  body.innerHTML = rows.map(r => {
    const c = cls(r.pct_month);
    return `<tr data-code="${r.code}" data-name="${r.name}">
      <td>${r.code}</td><td>${r.name}</td><td>${r.market_name || "-"}</td>
      <td>${fmtPrice(r.price)}</td>
      <td class="${c}">${sign(r.pct_month)}${r.pct_month.toFixed(2)}%</td>
      <td>${fmtPrice(r.prev_month_price)}</td></tr>`;
  }).join("");
  body.querySelectorAll("tr").forEach(tr => {
    tr.addEventListener("click", () => {
      document.querySelector('.tab[data-tab="market"]').click();
      selectStock(tr.dataset.code, tr.dataset.name);
    });
  });
}
document.querySelectorAll("#sumSubTabs .sub-tab").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#sumSubTabs .sub-tab").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    S.sumCat = btn.dataset.cat;
    loadSummary();
  });
});
$("sumMarket").onchange = () => loadSummary();
$("sumRebuild").onclick = async () => {
  try {
    S.sumCache.clear();
    S.sideCache.clear();
    await api("/api/summary/rebuild?force=true", { method: "POST" });
    pollSummaryProgress();
  } catch (e) { toast("计算失败", e.message, "err"); }
};

/* ---------- 横盘筛选 ---------- */
const SIDE_CATS = [
  { key: "days_ge3", label: "横盘 3 天以上", color: "#f6a821" },
  { key: "days_ge7", label: "横盘 7 天以上", color: "#2b6de8" },
  { key: "days_ge14", label: "横盘 14 天以上", color: "#7c4dff" },
  { key: "days_ge30", label: "横盘 1 月以上", color: "#0a9d6e" },
];
async function loadSideways() {
  const market = $("sideMarket").value;
  const category = S.sideCat || "days_ge3";
  const cacheKey = market + "|" + category;
  if (S.sideCache.has(cacheKey)) {
    S.sideReqSeq += 1;
    const cached = S.sideCache.get(cacheKey);
    S.sideItems = cached.items || [];
    renderSideways(cached.counts || {}, cached.trade_date, cached.threshold_pct);
    return;
  }
  const seq = ++S.sideReqSeq;
  try {
    const d = await api(`/api/sideways?market=${encodeURIComponent(market)}&category=${category}`);
    if (seq !== S.sideReqSeq) return;
    S.sideItems = d.items || [];
    if (d.cached) S.sideCache.set(cacheKey, d);
    if (!d.cached && !d.items.length) {
      $("sideEmpty").textContent = "横盘数据尚未生成，正在后台计算，首次约需数分钟…";
      $("sideEmpty").classList.remove("hidden");
      await api("/api/summary/rebuild?force=false", { method: "POST" });
      pollSummaryProgress();
    }
    renderSideways(d.counts || {}, d.trade_date, d.threshold_pct);
  } catch (e) {
    if (seq !== S.sideReqSeq) return;
    $("sideEmpty").textContent = "加载失败：" + e.message;
    $("sideEmpty").classList.remove("hidden");
  }
}
function renderSideways(counts, tradeDate, thresholdPct) {
  $("sideKpis").innerHTML = SIDE_CATS.map(c =>
    `<div class="kpi"><div class="num" style="color:${c.color}">${counts[c.key] || 0}</div><div class="lb">${c.label}</div></div>`
  ).join("");
  const pct = thresholdPct == null ? 8 : thresholdPct;
  $("sideMeta").textContent = `横盘判定：最近连续区间最高最低振幅≤${pct}%，按交易日计算；1月按30个交易日。截至 ${tradeDate || "--"}`;
  renderSidewaysTable();
}
function renderSidewaysTable() {
  const body = $("sideBody");
  const rows = S.sideItems;
  $("sideEmpty").classList.toggle("hidden", rows.length > 0);
  $("sideEmpty").textContent = rows.length ? "" : "该分类暂无股票";
  body.innerHTML = rows.map(r => `
    <tr data-code="${r.code}" data-name="${r.name}">
      <td>${r.code}</td><td>${r.name}</td><td>${r.market_name || "-"}</td>
      <td>${fmtPrice(r.price)}</td>
      <td><b>${r.sideways_days || 0}</b> 天</td>
      <td>${r.sideways_amplitude == null ? "--" : Number(r.sideways_amplitude).toFixed(2) + "%"}</td>
      <td>${fmtPrice(r.sideways_high)}</td><td>${fmtPrice(r.sideways_low)}</td>
    </tr>`).join("");
  body.querySelectorAll("tr").forEach(tr => {
    tr.addEventListener("click", () => {
      document.querySelector('.tab[data-tab="market"]').click();
      selectStock(tr.dataset.code, tr.dataset.name);
    });
  });
}
document.querySelectorAll("#sideSubTabs .sub-tab").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#sideSubTabs .sub-tab").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    S.sideCat = btn.dataset.cat;
    loadSideways();
  });
});
$("sideMarket").onchange = () => loadSideways();
$("sideRebuild").onclick = async () => {
  try {
    S.sumCache.clear();
    S.sideCache.clear();
    await api("/api/summary/rebuild?force=true", { method: "POST" });
    pollSummaryProgress();
  } catch (e) { toast("计算失败", e.message, "err"); }
};
async function pollSummaryProgress() {
  if (S.sumTimer) return;
  S.sumTimer = setInterval(async () => {
    try {
      const st = await api("/api/summary/status");
      if (st.running) {
        const pct = st.total ? Math.round(st.done / st.total * 100) : 0;
        for (const prefix of ["sum", "side"]) {
          $(prefix + "ProgressWrap").classList.remove("hidden");
          $(prefix + "ProgressFill").style.width = pct + "%";
          $(prefix + "ProgressText").textContent = `${st.message || "计算中"} (${st.done}/${st.total})`;
        }
      } else {
        $("sumProgressWrap").classList.add("hidden");
        $("sideProgressWrap").classList.add("hidden");
        clearInterval(S.sumTimer); S.sumTimer = null;
        S.sumCache.clear();
        S.sideCache.clear();
        const active = document.querySelector(".tab-page.active");
        if (active && active.id === "tab-sideways") loadSideways();
        else if (active && active.id === "tab-summary") loadSummary();
      }
    } catch (_) {}
  }, 2000);
}

/* ---------- 初始化 ---------- */
function init() {
  setupChartTools();
  setDrawToolsVisible(S.period !== "trend");
  renderHead();
  loadIndices(); loadStatus(); loadQuotes(); loadAlerts();
  setInterval(loadIndices, 5000);
  setInterval(loadStatus, 10000);
  setInterval(() => { if (S.code) loadQuote(); }, 5000);
  setInterval(loadQuotes, 15000);
  setInterval(pollAlertStatus, 5000);
  setInterval(() => { if (S.code) loadFFlow(); }, 10000);
  setInterval(() => {
    if (document.querySelector('.tab[data-tab="sector"]').classList.contains("active")) loadSectors();
  }, 30000);
  document.querySelectorAll("#sectorSubTabs .sub-tab").forEach(btn => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#sectorSubTabs .sub-tab").forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      S.sectorType = btn.dataset.type;
      loadSectors();
    });
  });
  $("sectorSort").onchange = e => { S.sectorSort = e.target.value; renderSectors(); };
  renderSectorBadge();
  setTimeout(() => { ensureCharts(); }, 100);
}
init();
