# -*- coding: utf-8 -*-
"""A股看盘工具 - FastAPI 服务入口。"""
import os
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import datasource as ds
from .indicators import calc_kline_indicators, chip_distribution
from .alerts import AlertManager
from .summary import SummaryBuilder

from . import paths
WEB_DIR = paths.WEB_DIR

# ---------------- 全局状态 ----------------
_lock = threading.Lock()
state = {
    "quotes": [],       # 全市场实时行情
    "registry": {},     # code -> {name, market, market_name, secid}
    "indices": [],      # 主要指数
    "updated_at": None,
    "indices_at": None,
}
alert_mgr = AlertManager()
summary = SummaryBuilder()
_sector_cache = {"time": 0.0, "quotes": []}   # 板块成分股缓存（15s）
_alert_events = []
_events_lock = threading.Lock()


def infer_secid(code):
    """未在注册表时按代码前缀推断 secid（沪6开头，其余深/京0）。"""
    code = str(code).strip()
    if not code:
        return None
    if code.startswith("6"):
        return "1." + code
    return "0." + code


def _secid_of(code):
    code = str(code).strip()
    with _lock:
        reg = state["registry"].get(code)
    if reg and reg.get("secid"):
        return reg["secid"], reg
    secid = infer_secid(code)
    return secid, None


def _refresh_quotes_loop():
    while True:
        try:
            quotes = ds.fetch_all_quotes()
            reg = {}
            for q in quotes:
                reg[q["code"]] = {
                    "name": q["name"], "market": q["market"],
                    "market_name": q["market_name"], "secid": q["secid"],
                }
            with _lock:
                state["quotes"] = quotes
                state["registry"] = reg
                state["updated_at"] = time.strftime("%H:%M:%S")
        except Exception as e:  # noqa
            print("[quotes]", e)
        time.sleep(30)


def _refresh_indices_loop():
    while True:
        try:
            idx = ds.fetch_indices()
            with _lock:
                state["indices"] = idx
                state["indices_at"] = time.strftime("%H:%M:%S")
        except Exception as e:  # noqa
            print("[indices]", e)
        time.sleep(5)


def _alert_check_loop():
    while True:
        try:
            events = alert_mgr.check()
            if events:
                with _events_lock:
                    for ev in events:
                        _alert_events.append({
                            "id": ev["id"], "code": ev["code"], "name": ev["name"],
                            "trigger_price": ev["trigger_price"],
                            "last_price": ev.get("last_price"),
                            "threshold_pct": ev["threshold_pct"],
                            "time": time.strftime("%H:%M:%S"),
                        })
                    if len(_alert_events) > 50:
                        del _alert_events[:-50]
                for ev in events:
                    print("[alert] %s(%s) 跌破阈值价 %.2f，现价 %.2f" %
                          (ev["name"], ev["code"], ev["trigger_price"],
                           ev.get("last_price") or 0))
        except Exception as e:  # noqa
            print("[alerts]", e)
        time.sleep(5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 后台线程拉取行情，不阻塞服务就绪（桌面端要求快速启动）
    threading.Thread(target=_refresh_quotes_loop, daemon=True).start()
    threading.Thread(target=_refresh_indices_loop, daemon=True).start()
    threading.Thread(target=_alert_check_loop, daemon=True).start()
    yield


app = FastAPI(title="A股看盘", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=512, compresslevel=5)


# ---------------- 健康检查 ----------------
@app.get("/health")
def health():
    return {"status": "ok", "app": "stock-watcher", "version": "1.3.3",
            "time": time.strftime("%Y-%m-%d %H:%M:%S")}


# ---------------- 行情 ----------------
def _sector_stocks(code):
    """取板块成分股（15秒缓存）。"""
    now = time.time()
    with _lock:
        if now - _sector_cache["time"] < 15:
            return _sector_cache["quotes"]
    try:
        quotes = ds.fetch_sector_stocks(code)
    except Exception as e:  # noqa
        raise HTTPException(502, "板块行情获取失败：%s" % e)
    with _lock:
        _sector_cache["time"] = now
        _sector_cache["quotes"] = quotes
    return quotes


@app.get("/api/market/quotes")
def market_quotes(kw: str = "", market: str = "全部",
                  sort: str = "pct", order: str = "desc",
                  page: int = 1, size: int = 50,
                  sector: str = ""):
    if sector:
        quotes = _sector_stocks(sector)
        updated_at = time.strftime("%H:%M:%S")
    else:
        with _lock:
            quotes = list(state["quotes"])
            updated_at = state["updated_at"]
    kw = kw.strip().upper()
    if kw:
        quotes = [q for q in quotes
                  if kw in q["code"] or kw in (q["name"] or "").upper()]
    if market in ("沪", "深", "京") and not sector:
        quotes = [q for q in quotes if q["market_name"] == market]
    key = {"price": "price", "pct": "pct", "chg": "chg", "amount": "amount",
           "turnover": "turnover", "total_mv": "total_mv",
           "pe": "pe", "vol_ratio": "vol_ratio", "code": "code"}.get(sort, "pct")
    quotes.sort(key=lambda q: (q.get(key) is not None, q.get(key) or 0),
                reverse=(order != "asc"))
    total = len(quotes)
    start = (page - 1) * size
    return {"total": total, "page": page, "size": size,
            "updated_at": updated_at, "quotes": quotes[start:start + size]}


@app.get("/api/market/indices")
def market_indices():
    with _lock:
        return {"list": state["indices"], "updated_at": state["indices_at"]}


@app.get("/api/status")
def api_status():
    st = ds.sources_status()
    with _lock:
        st["quotes_updated_at"] = state["updated_at"]
        st["quotes_count"] = len(state["quotes"])
    return st


@app.get("/api/search")
def search(kw: str = "", limit: int = 20):
    kw = kw.strip().upper()
    if not kw:
        return {"items": []}
    with _lock:
        reg = state["registry"]
    hits = []
    for code, info in reg.items():
        if kw in code or kw in (info["name"] or "").upper():
            hits.append({"code": code, "name": info["name"],
                         "market_name": info["market_name"]})
        if len(hits) >= limit:
            break
    return {"items": hits}


@app.get("/api/stock/quote")
def stock_quote(code: str):
    secid, _ = _secid_of(code)
    if not secid:
        raise HTTPException(400, "无效代码")
    quotes = ds.fetch_quotes_by_secids([secid])
    if not quotes:
        raise HTTPException(404, "未找到该股票")
    return quotes[0]


@app.get("/api/stock/kline")
def stock_kline(code: str, klt: int = 101, fqt: int = 1, lmt: int = 250):
    secid, _ = _secid_of(code)
    if not secid:
        raise HTTPException(400, "无效代码")
    try:
        k = ds.fetch_kline(secid, klt=klt, fqt=fqt, lmt=lmt)
    except Exception as e:  # noqa
        raise HTTPException(502, "行情获取失败：%s" % e)
    ind = calc_kline_indicators(k["items"]) if k["items"] else {"ma": {}, "macd": {}}
    return {"code": k["code"], "name": k["name"], "secid": secid,
            "klt": klt, "items": k["items"], "ma": ind["ma"], "macd": ind["macd"]}


@app.get("/api/stock/chips")
def stock_chips(code: str, days: int = 120):
    secid, _ = _secid_of(code)
    if not secid:
        raise HTTPException(400, "无效代码")
    try:
        k = ds.fetch_kline(secid, klt=101, fqt=1, lmt=160)
    except Exception as e:  # noqa
        raise HTTPException(502, "行情获取失败：%s" % e)
    return chip_distribution(k["items"], days=days)


@app.get("/api/stock/fflow")
def stock_fflow(code: str):
    secid, _ = _secid_of(code)
    if not secid:
        raise HTTPException(400, "无效代码")
    try:
        data = ds.fetch_fflow(secid)
        data["available"] = True
        return data
    except Exception as e:  # noqa
        msg = str(e)
        if "no fflow data" in msg:
            # 盘前/数据生成中：返回空数据而非报错
            return {"date": None, "main": None, "super": None,
                    "large": None, "medium": None, "small": None,
                    "available": False}
        raise HTTPException(502, "资金流向获取失败：%s" % msg)


@app.get("/api/stock/trends")
def stock_trends(code: str):
    secid, _ = _secid_of(code)
    if not secid:
        raise HTTPException(400, "无效代码")
    try:
        return ds.fetch_trends(secid)
    except Exception as e:  # noqa
        raise HTTPException(502, "分时获取失败：%s" % e)


# ---------------- 板块热点 ----------------
@app.get("/api/sectors")
def sectors(type: str = "industry"):
    try:
        return {"type": type, "list": ds.fetch_sectors(type)}
    except Exception as e:  # noqa
        raise HTTPException(502, "板块获取失败：%s" % e)


# ---------------- 预警 ----------------
class AlertIn(BaseModel):
    code: str
    name: str = ""
    market: int | None = None
    base_price: float
    threshold_pct: float
    enabled: bool = True


@app.get("/api/alerts")
def alerts_list():
    return {"alerts": alert_mgr.list_all()}


@app.get("/api/alerts/status")
def alerts_status():
    alerts = alert_mgr.list_all()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for a in alerts:
        if a.get("last_price") is not None and a.get("trigger_price"):
            a["diff_to_trigger"] = round(
                (a["last_price"] - a["trigger_price"]) / a["trigger_price"] * 100, 2)
        else:
            a["diff_to_trigger"] = None
    with _events_lock:
        events = list(_alert_events)
        _alert_events.clear()
    return {"alerts": alerts, "new_events": events, "server_time": now}


@app.post("/api/alerts", status_code=201)
def alerts_add(body: AlertIn):
    code = str(body.code).strip().zfill(6)
    with _lock:
        reg = state["registry"].get(code)
    if reg:
        name = reg["name"]
        market = reg["market"]
    else:
        name = body.name or code
        market = body.market if body.market is not None else (1 if code.startswith("6") else 0)
    try:
        return alert_mgr.add(code, name, market, body.base_price, body.threshold_pct,
                             body.enabled)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.put("/api/alerts/{alert_id}")
def alerts_update(alert_id: str, body: dict):
    try:
        a = alert_mgr.update(alert_id, **body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not a:
        raise HTTPException(404, "预警不存在")
    return a


@app.delete("/api/alerts/{alert_id}")
def alerts_delete(alert_id: str):
    if not alert_mgr.delete(alert_id):
        raise HTTPException(404, "预警不存在")
    return {"ok": True}


# ---------------- 月度总结 ----------------
@app.get("/api/summary")
def summary_get(market: str = "全部", category: str = ""):
    data = summary.get_summary(market=market, category=category)
    return data


@app.get("/api/sideways")
def sideways_get(market: str = "全部", category: str = "days_ge3"):
    return summary.get_sideways(market=market, category=category)


@app.post("/api/summary/rebuild")
def summary_rebuild(force: bool = True):
    ok = summary.build(force=force)
    return {"started": ok}


@app.get("/api/summary/status")
def summary_status():
    return summary.get_status()


# ---------------- 静态页面 ----------------
app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
