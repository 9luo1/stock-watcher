# -*- coding: utf-8 -*-
"""多数据源行情层（东方财富主 + 新浪/腾讯备，含主机切换、限速、熔断、本地缓存）。

数据源优先级：
  全市场列表：东方财富 push2 -> push2delay -> 新浪 -> 本地缓存代码表+腾讯批量行情
  指数/K线/分时：东方财富 -> 腾讯
"""
import json
import os
import threading
import time
from datetime import date, timedelta
from urllib.parse import urlparse

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
TIMEOUT = 8
PAGE_SIZE = 100
TX_BATCH = 100

from . import paths as _paths
_DATA_DIR = _paths.DATA_DIR
_STOCK_LIST_FILE = os.path.join(_DATA_DIR, "stock_list.json")

_session = requests.Session()
_session.headers.update({"User-Agent": UA})

FS_ALL_A = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
CLIST_FIELDS = ("f2,f3,f4,f5,f6,f7,f8,f9,f10,f12,f13,f14,"
                "f15,f16,f17,f18,f20,f21")
ULIST_FIELDS = "f2,f3,f4,f5,f6,f7,f8,f9,f10,f12,f13,f14,f15,f16,f17,f18,f20,f21"
KLINE_UT = "fa5fd1943c7b386f172d6893dbfba10b"
EM_CLIST_HOSTS = ["push2.eastmoney.com", "push2delay.eastmoney.com"]
EM_ULIST_HOSTS = ["push2.eastmoney.com", "push2delay.eastmoney.com"]
EM_KLINE_HOSTS = ["push2his.eastmoney.com"]
INDEX_SECIDS = [
    ("1.000001", "上证指数"),
    ("0.399001", "深证成指"),
    ("0.399006", "创业板指"),
    ("1.000300", "沪深300"),
    ("1.000688", "科创50"),
]

# ---------------- 限速与熔断 ----------------
_MIN_INTERVAL = {
    "push2.eastmoney.com": 0.12, "push2delay.eastmoney.com": 0.12,
    # 历史行情用于月度批次计算，适度提高吞吐但仍保留全局限速。
    "push2his.eastmoney.com": 0.07,
    "vip.stock.finance.sina.com.cn": 0.12,
    "quotes.sina.cn": 0.12,
    "qt.gtimg.cn": 0.05, "web.ifzq.gtimg.cn": 0.05,
}
_last_req = {}
_rl_lock = threading.Lock()
_HOSTS = list(_MIN_INTERVAL.keys())
_breaker = {h: {"fails": 0, "until": 0.0} for h in _HOSTS}
_blk_lock = threading.Lock()
BREAK_AFTER = 3
COOLDOWN = 60
list_source = "unknown"   # eastmoney / sina / tencent-cache

# 短时内存缓存：同一页面并发请求日K/筹码、分时或资金流时只打一次上游。
_cache = {}
_cache_inflight = {}
_cache_lock = threading.Lock()
_cache_stats = {"hits": 0, "misses": 0, "waits": 0}
_CACHE_MAX = 768


def _cached(key, ttl, producer):
    """TTL + single-flight 缓存，避免并发重复请求和瞬时重复解析。"""
    now = time.monotonic()
    event = None
    owner = False
    with _cache_lock:
        entry = _cache.get(key)
        if entry and entry[0] > now:
            _cache_stats["hits"] += 1
            return entry[1]
        if entry:
            _cache.pop(key, None)
        event = _cache_inflight.get(key)
        if event is None:
            event = threading.Event()
            _cache_inflight[key] = event
            owner = True

    if owner:
        try:
            value = producer()
        except BaseException:
            with _cache_lock:
                _cache_inflight.pop(key, None)
                event.set()
            raise
        with _cache_lock:
            _cache[key] = (time.monotonic() + ttl, value)
            _cache_inflight.pop(key, None)
            _cache_stats["misses"] += 1
            if len(_cache) > _CACHE_MAX:
                expired = [k for k, v in _cache.items() if v[0] <= time.monotonic()]
                for k in expired:
                    _cache.pop(k, None)
                overflow = len(_cache) - _CACHE_MAX
                if overflow > 0:
                    old = sorted(_cache, key=lambda k: _cache[k][0])[:overflow]
                    for k in old:
                        _cache.pop(k, None)
            event.set()
        return value

    # 等待同一个上游请求完成；若超时/失败则自行重试一次。
    _cache_stats["waits"] += 1
    event.wait(min(15.0, max(2.0, ttl + 2.0)))
    with _cache_lock:
        entry = _cache.get(key)
        if entry and entry[0] > time.monotonic():
            return entry[1]
    return producer()


def _throttle(url):
    host = urlparse(url).netloc
    gap = _MIN_INTERVAL.get(host, 0.08)
    with _rl_lock:
        last = _last_req.get(host, 0.0)
        wait = gap - (time.time() - last)
        if wait > 0:
            time.sleep(wait)
        _last_req[host] = time.time()


def _mark_ok(host):
    with _blk_lock:
        if host in _breaker:
            _breaker[host]["fails"] = 0


def _mark_fail(host):
    with _blk_lock:
        if host not in _breaker:
            return
        b = _breaker[host]
        b["fails"] += 1
        if b["fails"] >= BREAK_AFTER:
            b["until"] = time.time() + COOLDOWN


def _is_open(host):
    with _blk_lock:
        if host not in _breaker:
            return False
        b = _breaker[host]
        now = time.time()
        if b["until"] > now:
            return True
        if b["fails"] >= BREAK_AFTER:
            b["fails"] = 0
        return False


def _host_of(url):
    return urlparse(url).netloc


def sources_status():
    with _cache_lock:
        cache_status = {
            "entries": len(_cache), "inflight": len(_cache_inflight),
            "hits": _cache_stats["hits"], "misses": _cache_stats["misses"],
            "waits": _cache_stats["waits"],
        }
    with _blk_lock:
        def st(h):
            return "cooldown" if _breaker[h]["until"] > time.time() else "ok"
        return {
            "push2": st("push2.eastmoney.com"),
            "push2delay": st("push2delay.eastmoney.com"),
            "push2his": st("push2his.eastmoney.com"),
            "sina": st("vip.stock.finance.sina.com.cn"),
            "sina_kline": st("quotes.sina.cn"),
            "tencent": st("qt.gtimg.cn"),
            "tencent_kline": st("web.ifzq.gtimg.cn"),
            "list_source": list_source,
            "cache": cache_status,
        }


def _get(url, params=None, retries=2, referer=None):
    _throttle(url)
    host = _host_of(url)
    headers = {"Referer": referer} if referer else {}
    last = None
    for i in range(retries + 1):
        try:
            r = _session.get(url, params=params, timeout=TIMEOUT, headers=headers)
            if r.status_code == 200:
                _mark_ok(host)
                return r
            last = RuntimeError("HTTP %s" % r.status_code)
        except Exception as e:  # noqa
            last = e
        time.sleep(0.35 * (i + 1))
    _mark_fail(host)
    raise last or ConnectionError("request failed")


# ---------------- 通用工具 ----------------
def _num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if s in ("", "-", "--"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _market_name(market, code):
    if market == 1:
        return "沪"
    if code and str(code).startswith(("8", "4", "92")):
        return "京"
    return "深"


def _secid_of(market, code):
    return "%s.%s" % (market, code)


def _tx_symbol(secid):
    mkt, code = secid.split(".")
    if mkt == "1":
        return "sh" + code
    if code.startswith(("8", "4", "92")):
        return "bj" + code
    return "sz" + code


def infer_secid(code):
    code = str(code).strip()
    if code.startswith("6"):
        return "1." + code
    return "0." + code


# ---------------- 本地代码表缓存 ----------------
def _save_stock_list(quotes):
    try:
        os.makedirs(_DATA_DIR, exist_ok=True)
        items = [{"code": q["code"], "name": q["name"], "market": q["market"],
                  "market_name": q["market_name"], "secid": q["secid"]}
                 for q in quotes]
        with open(_STOCK_LIST_FILE, "w", encoding="utf-8") as fh:
            json.dump({"updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "items": items}, fh, ensure_ascii=False)
    except Exception:  # noqa
        pass


def _load_stock_list():
    try:
        with open(_STOCK_LIST_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        items = data.get("items") or []
        return [it for it in items if it.get("secid")], data.get("updated_at")
    except Exception:
        return [], None


# ================= 东方财富 =================
def _em_normalize_quote(it):
    code = str(it.get("f12") or "")
    market = it.get("f13")
    return {
        "code": code, "name": it.get("f14") or "",
        "market": market, "market_name": _market_name(market, code),
        "secid": _secid_of(market, code) if market is not None else None,
        "price": _num(it.get("f2")), "pct": _num(it.get("f3")),
        "chg": _num(it.get("f4")), "volume": _num(it.get("f5")),
        "amount": _num(it.get("f6")), "amplitude": _num(it.get("f7")),
        "turnover": _num(it.get("f8")), "pe": _num(it.get("f9")),
        "vol_ratio": _num(it.get("f10")), "high": _num(it.get("f15")),
        "low": _num(it.get("f16")), "open": _num(it.get("f17")),
        "prev_close": _num(it.get("f18")), "total_mv": _num(it.get("f20")),
        "float_mv": _num(it.get("f21")),
    }


def _em_fetch_all_quotes():
    for host in EM_CLIST_HOSTS:
        try:
            quotes, pn = [], 1
            while True:
                params = {
                    "pn": pn, "pz": PAGE_SIZE, "po": 1, "np": 1,
                    "fltt": 2, "invt": 2, "fid": "f3", "fs": FS_ALL_A,
                    "fields": CLIST_FIELDS,
                }
                data = (_get("https://%s/api/qt/clist/get" % host, params)
                        .json().get("data") or {})
                diff = data.get("diff") or []
                if not diff:
                    break
                quotes.extend(_em_normalize_quote(it) for it in diff)
                if len(diff) < PAGE_SIZE:
                    break
                pn += 1
            if quotes:
                return quotes
        except Exception:  # noqa
            continue
    raise ConnectionError("eastmoney clist failed")


def _em_fetch_quotes_by_secids(secids):
    if not secids:
        return []
    for host in EM_ULIST_HOSTS:
        try:
            params = {"secids": ",".join(secids), "fltt": 2, "invt": 2,
                      "fields": ULIST_FIELDS}
            data = (_get("https://%s/api/qt/ulist.np/get" % host, params)
                    .json().get("data") or {})
            out = [_em_normalize_quote(it) for it in (data.get("diff") or [])]
            if out:
                return out
        except Exception:  # noqa
            continue
    raise ConnectionError("eastmoney ulist failed")


def _em_fetch_indices():
    for host in EM_ULIST_HOSTS:
        try:
            secids = ",".join(s for s, _ in INDEX_SECIDS)
            params = {"secids": secids, "fltt": 2, "invt": 2,
                      "fields": ULIST_FIELDS}
            data = (_get("https://%s/api/qt/ulist.np/get" % host, params)
                    .json().get("data") or {})
            out = [_em_normalize_quote(it) for it in (data.get("diff") or [])]
            if out:
                return out
        except Exception:  # noqa
            continue
    raise ConnectionError("eastmoney indices failed")


def _em_beg_date(klt, lmt):
    if klt == 103:
        days = lmt * 31 + 60
    elif klt == 102:
        days = lmt * 7 + 60
    else:
        days = lmt * 2 + 30
    return (date.today() - timedelta(days=days)).strftime("%Y%m%d")


def _em_fetch_kline(secid, klt=101, fqt=1, lmt=250):
    for host in EM_KLINE_HOSTS:
        try:
            params = {
                "secid": secid, "ut": KLINE_UT,
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                "klt": klt, "fqt": fqt, "beg": _em_beg_date(klt, lmt),
                "end": "20500101", "lmt": lmt,
            }
            data = (_get("https://%s/api/qt/stock/kline/get" % host, params)
                    .json().get("data") or {})
            items = []
            for line in data.get("klines") or []:
                p = line.split(",")
                items.append({
                    "date": p[0], "open": _num(p[1]), "close": _num(p[2]),
                    "high": _num(p[3]), "low": _num(p[4]),
                    "volume": _num(p[5]), "amount": _num(p[6]),
                    "amplitude": _num(p[7]), "pct": _num(p[8]),
                    "change": _num(p[9]), "turnover": _num(p[10]),
                })
            if lmt and len(items) > lmt:
                items = items[-lmt:]
            return {"code": data.get("code"), "market": data.get("market"),
                    "name": data.get("name"), "secid": secid, "klt": klt,
                    "fqt": fqt, "items": items}
        except Exception:  # noqa
            continue
    raise ConnectionError("eastmoney kline failed")


def _em_fetch_trends(secid):
    for host in EM_KLINE_HOSTS:
        try:
            params = {
                "secid": secid, "ut": KLINE_UT,
                "fields1": "f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
                "ndays": 1, "iscr": 0,
            }
            data = (_get("https://%s/api/qt/stock/trends2/get" % host, params)
                    .json().get("data") or {})
            items = []
            for line in data.get("trends") or []:
                p = line.split(",")
                items.append({"time": p[0], "price": _num(p[2]),
                              "avg": _num(p[7]), "volume": _num(p[5]),
                              "amount": _num(p[6])})
            return {"code": data.get("code"), "name": data.get("name"),
                    "pre_close": _num(data.get("preClose")), "items": items}
        except Exception:  # noqa
            continue
    raise ConnectionError("eastmoney trends failed")


# ================= 新浪（全市场列表兜底） =================
def _sina_fetch_all_quotes():
    quotes, page = [], 1
    while True:
        params = {
            "page": page, "num": PAGE_SIZE, "sort": "changepercent",
            "asc": 0, "node": "hs_a", "symbol": "", "_s_r_a": "init",
        }
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
               "json_v2.php/Market_Center.getHQNodeData")
        r = _get(url, params, referer="https://finance.sina.com.cn/")
        try:
            arr = r.json()
        except Exception:
            break
        if not arr:
            break
        for it in arr:
            code = str(it.get("code") or "")
            if not code:
                continue
            sh = str(it.get("symbol") or "").startswith("sh")
            market = 1 if sh else 0
            price = _num(it.get("trade"))
            prev = _num(it.get("settlement"))
            high, low = _num(it.get("high")), _num(it.get("low"))
            quotes.append({
                "code": code, "name": it.get("name") or "",
                "market": market, "market_name": _market_name(market, code),
                "secid": _secid_of(market, code),
                "price": price, "pct": _num(it.get("changepercent")),
                "chg": _num(it.get("pricechange")),
                "volume": (_num(it.get("volume")) or 0) / 100.0,
                "amount": _num(it.get("amount")),
                "amplitude": ((high - low) / prev * 100.0
                              if high is not None and low is not None and prev
                              else None),
                "turnover": _num(it.get("turnoverratio")),
                "pe": _num(it.get("per")), "vol_ratio": None,
                "high": high, "low": low, "open": _num(it.get("open")),
                "prev_close": prev,
                "total_mv": (_num(it.get("mktcap")) or 0) * 1e4,
                "float_mv": (_num(it.get("nmc")) or 0) * 1e4,
            })
        if len(arr) < PAGE_SIZE:
            break
        page += 1
    if not quotes:
        raise ConnectionError("sina clist failed")
    return quotes


# ================= 腾讯（实时/K线/分时兜底） =================
def _tx_normalize_quote(f, code):
    market = 1 if code.startswith("6") else 0
    return {
        "code": code, "name": f[1] if len(f) > 1 else "",
        "market": market, "market_name": _market_name(market, code),
        "secid": _secid_of(market, code),
        "price": _num(f[3]) if len(f) > 3 else None,
        "chg": _num(f[31]) if len(f) > 31 else None,
        "pct": _num(f[32]) if len(f) > 32 else None,
        "open": _num(f[5]) if len(f) > 5 else None,
        "high": _num(f[33]) if len(f) > 33 else None,
        "low": _num(f[34]) if len(f) > 34 else None,
        "prev_close": _num(f[4]) if len(f) > 4 else None,
        "volume": _num(f[6]) if len(f) > 6 else None,
        "amount": (_num(f[37]) or 0) * 1e4 if len(f) > 37 else None,
        "turnover": _num(f[38]) if len(f) > 38 else None,
        "pe": _num(f[39]) if len(f) > 39 else None,
        "amplitude": _num(f[43]) if len(f) > 43 else None,
        "float_mv": (_num(f[44]) or 0) * 1e8 if len(f) > 44 else None,
        "total_mv": (_num(f[45]) or 0) * 1e8 if len(f) > 45 else None,
        "vol_ratio": _num(f[49]) if len(f) > 49 else None,
    }


def _tx_fetch_quotes_by_secids(secids):
    if not secids:
        return []
    out = []
    for i in range(0, len(secids), TX_BATCH):
        chunk = secids[i:i + TX_BATCH]
        symbols = ",".join(_tx_symbol(s) for s in chunk)
        r = _get("https://qt.gtimg.cn/q=%s" % symbols)
        r.encoding = "gbk"
        for line in r.text.split(";"):
            line = line.strip()
            if not line or "=" not in line:
                continue
            key, val = line.split("=", 1)
            if not val or val == '""':
                continue
            f = val.strip('";').split("~")
            if len(f) < 4:
                continue
            out.append(_tx_normalize_quote(f, f[2]))
    return out


def _tx_fetch_all_quotes_from_cache():
    """缓存代码表 + 腾讯批量实时行情（终极兜底，数据可能延迟）。"""
    items, updated = _load_stock_list()
    if not items:
        raise ConnectionError("no cached stock list")
    secids = [it["secid"] for it in items]
    quotes = _tx_fetch_quotes_by_secids(secids)
    by_secid = {q["secid"]: q for q in quotes}
    merged = []
    for it in items:
        q = by_secid.get(it["secid"])
        if not q:
            continue
        q["name"] = q["name"] or it["name"]
        q["market"] = it["market"]
        q["market_name"] = it["market_name"]
        merged.append(q)
    if not merged:
        raise ConnectionError("tencent cache quotes empty")
    return merged


def _tx_fetch_indices():
    secids = [s for s, _ in INDEX_SECIDS]
    quotes = _tx_fetch_quotes_by_secids(secids)
    return quotes


def _tx_fetch_kline(secid, klt=101, fqt=1, lmt=250):
    period = {101: "day", 102: "week", 103: "month"}.get(klt, "day")
    symbol = _tx_symbol(secid)
    url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    params = {"param": "%s,%s,,,%d,%s" % (symbol, period, lmt,
                                          "qfq" if fqt == 1 else "")}
    data = (_get(url, params).json().get("data") or {})
    node = data.get(symbol) or {}
    rows = node.get("qfq" + period) or node.get(period) or []
    items = []
    for row in rows:
        items.append({
            "date": row[0], "open": _num(row[1]), "close": _num(row[2]),
            "high": _num(row[3]), "low": _num(row[4]),
            "volume": _num(row[5]), "amount": None,
            "amplitude": None, "pct": None, "change": None, "turnover": None,
        })
    if lmt and len(items) > lmt:
        items = items[-lmt:]
    name = ""
    qt = node.get("qt") if isinstance(node.get("qt"), dict) else {}
    arr = qt.get(symbol) or []
    if len(arr) > 1:
        name = arr[1]
    return {"code": symbol, "market": None, "name": name, "secid": secid,
            "klt": klt, "fqt": fqt, "items": items}


def _tx_fetch_trends(secid):
    symbol = _tx_symbol(secid)
    url = "https://web.ifzq.gtimg.cn/appstock/app/minute/query"
    data = (_get(url, {"code": symbol}).json()
            .get("data") or {})
    node = data.get(symbol) or {}
    inner = node.get("data") or {}
    rows = inner.get("data") or []
    items = []
    prev_cum = 0.0
    for line in rows:
        p = line.split()
        if len(p) < 4:
            continue
        hm = p[0]
        time_str = "%s:%s" % (hm[:2], hm[2:])
        price = _num(p[1])
        cum_vol = _num(p[2]) or 0.0
        cum_amt = _num(p[3]) or 0.0
        avg = (cum_amt / (cum_vol * 100.0)) if cum_vol > 0 else price
        items.append({"time": time_str, "price": price, "avg": avg,
                      "volume": cum_vol - prev_cum, "amount": cum_amt})
        prev_cum = cum_vol
    qt = node.get("qt") if isinstance(node.get("qt"), dict) else {}
    arr = qt.get(symbol) or []
    return {"code": symbol, "name": arr[1] if len(arr) > 1 else "",
            "pre_close": _num(arr[4]) if len(arr) > 4 else None,
            "items": items}


# ================= 新浪（日K兜底，不复权） =================
def _sina_fetch_kline(secid, klt=101, fqt=1, lmt=250):
    import json as _json
    if klt != 101:
        raise ConnectionError("sina kline only daily")
    symbol = _tx_symbol(secid)
    url = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/"
           "var%20_=/CN_MarketDataService.getKLineData")
    r = _get(url, {"symbol": symbol, "scale": 240, "ma": "no",
                   "datalen": lmt}, referer="https://finance.sina.com.cn/")
    text = r.text
    i, j = text.find("(["), text.rfind("]);")
    if i < 0 or j < 0:
        raise ConnectionError("sina kline bad response")
    arr = _json.loads(text[i + 1:j + 1])
    items = []
    for it in arr:
        items.append({
            "date": it.get("day"),
            "open": _num(it.get("open")), "close": _num(it.get("close")),
            "high": _num(it.get("high")), "low": _num(it.get("low")),
            "volume": (_num(it.get("volume")) or 0) / 100.0,
            "amount": None, "amplitude": None, "pct": None,
            "change": None, "turnover": None,
        })
    return {"code": symbol, "market": None, "name": "", "secid": secid,
            "klt": klt, "fqt": fqt, "items": items}


# ================= 资金流向 / 板块 =================
def _fetch_fflow_uncached(secid):
    """个股当日资金流向（东方财富日线资金流：push2his 主，push2delay 备）。"""
    params = {
        "lmt": 5, "klt": 101, "secid": secid, "ut": KLINE_UT,
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56",
    }
    for host in ("push2his.eastmoney.com", "push2delay.eastmoney.com"):
        if _is_open(host):
            continue
        try:
            data = (_get("https://%s/api/qt/stock/fflow/kline/get" % host,
                         params).json().get("data") or {})
            lines = data.get("klines") or []
            if not lines:
                continue
            p = lines[-1].split(",")
            # date,主力净流入,小单净流入,中单净流入,大单净流入,超大单净流入
            return {"date": p[0], "main": _num(p[1]), "small": _num(p[2]),
                    "medium": _num(p[3]), "large": _num(p[4]),
                    "super": _num(p[5])}
        except Exception:  # noqa
            continue
    raise ConnectionError("no fflow data")


def fetch_fflow(secid):
    return _cached(("fflow", secid), 60.0,
                   lambda: _fetch_fflow_uncached(secid))


_SECTOR_FIELDS = "f3,f8,f12,f14,f20,f62,f104,f105,f128,f140"
_SECTOR_PAGE = 100
_sector_mem = {
    "industry": {"time": 0.0, "items": None},
    "concept": {"time": 0.0, "items": None},
}
_sector_lock = threading.Lock()


def _sector_cache_path(stype):
    return os.path.join(_DATA_DIR, "sectors_%s.json" % stype)


def _load_sector_cache(stype):
    try:
        with open(_sector_cache_path(stype), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        items = data.get("items")
        return items if items else None
    except Exception:
        return None


def _save_sector_cache(stype, items):
    try:
        os.makedirs(_DATA_DIR, exist_ok=True)
        with open(_sector_cache_path(stype), "w", encoding="utf-8") as fh:
            json.dump({"updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "items": items}, fh, ensure_ascii=False)
    except Exception:
        pass


def _fetch_sectors_live(stype="industry"):
    """板块行情列表。stype: industry 行业 / concept 概念。"""
    fs = "m:90+t:2" if stype == "industry" else "m:90+t:3"
    for host in EM_CLIST_HOSTS:
        if _is_open(host):
            continue
        try:
            out, pn = [], 1
            while True:
                params = {"pn": pn, "pz": _SECTOR_PAGE, "po": 1, "np": 1,
                          "fltt": 2, "invt": 2, "fid": "f3", "fs": fs,
                          "fields": _SECTOR_FIELDS}
                data = (_get("https://%s/api/qt/clist/get" % host, params)
                        .json().get("data") or {})
                diff = data.get("diff") or []
                if not diff:
                    break
                for it in diff:
                    out.append({
                        "code": it.get("f12") or "",
                        "name": it.get("f14") or "",
                        "pct": _num(it.get("f3")),
                        "turnover": _num(it.get("f8")),
                        "total_mv": _num(it.get("f20")),
                        "main_net": _num(it.get("f62")),
                        "up_count": _num(it.get("f104")),
                        "down_count": _num(it.get("f105")),
                        "leader_name": it.get("f128") or "",
                        "leader_code": str(it.get("f140") or ""),
                    })
                if len(diff) < _SECTOR_PAGE:
                    break
                pn += 1
            if out:
                return out
        except Exception:  # noqa
            continue
    raise ConnectionError("sector list failed")


def _sina_fetch_sectors(stype="industry"):
    """新浪行业/概念板块列表（东方财富不可用时的板块降级源）。"""
    if stype == "concept":
        url = "http://money.finance.sina.com.cn/q/view/newFLJK.php"
        params = {"param": "class"}
    else:
        url = "http://money.finance.sina.com.cn/q/view/newSinaHy.php"
        params = None
    r = _get(url, params, referer="https://finance.sina.com.cn/")
    text = r.content.decode("gbk", errors="ignore")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ConnectionError("sina sectors bad response")
    data = json.loads(text[start:end + 1])
    out = []
    for value in data.values():
        p = str(value).split(",")
        if len(p) < 13:
            continue
        out.append({
            "code": p[0], "name": p[1], "pct": _num(p[5]),
            "turnover": None, "total_mv": None, "main_net": None,
            "up_count": None, "down_count": None,
            "leader_name": p[12] or "", "leader_code": p[8] or "",
        })
    if not out:
        raise ConnectionError("sina sectors empty")
    return out


def fetch_sectors(stype="industry"):
    """板块列表：优先实时接口，接口熔断/失败时回退到最后一次成功缓存。"""
    stype = "industry" if stype != "concept" else "concept"
    with _sector_lock:
        mem = _sector_mem[stype]
        if mem["items"] and time.time() - mem["time"] < 60:
            return list(mem["items"])
    try:
        items = _fetch_sectors_live(stype)
    except Exception:
        items = None
    if not items:
        try:
            items = _sina_fetch_sectors(stype)
        except Exception:
            items = None
    if items:
        with _sector_lock:
            _sector_mem[stype] = {"time": time.time(), "items": list(items)}
        _save_sector_cache(stype, items)
        return items
    cached = _load_sector_cache(stype)
    if cached:
        with _sector_lock:
            _sector_mem[stype] = {"time": time.time(), "items": list(cached)}
        return cached
    with _sector_lock:
        stale = _sector_mem[stype].get("items")
    if stale:
        return list(stale)
    raise ConnectionError("sector list failed")


def _sina_fetch_sector_stocks(code):
    """新浪板块成分股实时行情。"""
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
           "json_v2.php/Market_Center.getHQNodeData")
    quotes, page = [], 1
    while True:
        r = _get(url, {
            "page": page, "num": PAGE_SIZE, "sort": "changepercent",
            "asc": 0, "node": code, "symbol": "", "_s_r_a": "init",
        }, referer="https://finance.sina.com.cn/")
        try:
            arr = r.json()
        except Exception:
            break
        if not arr:
            break
        for it in arr:
            stock_code = str(it.get("code") or "")
            symbol = str(it.get("symbol") or "")
            if not stock_code:
                continue
            market = 1 if symbol.startswith("sh") else 0
            price = _num(it.get("trade"))
            prev = _num(it.get("settlement"))
            high, low = _num(it.get("high")), _num(it.get("low"))
            quotes.append({
                "code": stock_code, "name": it.get("name") or "",
                "market": market, "market_name": _market_name(market, stock_code),
                "secid": _secid_of(market, stock_code),
                "price": price, "pct": _num(it.get("changepercent")),
                "chg": _num(it.get("pricechange")),
                "volume": (_num(it.get("volume")) or 0) / 100.0,
                "amount": _num(it.get("amount")),
                "amplitude": ((high - low) / prev * 100.0
                              if high is not None and low is not None and prev
                              else None),
                "turnover": _num(it.get("turnoverratio")),
                "pe": _num(it.get("per")), "vol_ratio": None,
                "high": high, "low": low, "open": _num(it.get("open")),
                "prev_close": prev,
                "total_mv": (_num(it.get("mktcap")) or 0) * 1e4,
                "float_mv": (_num(it.get("nmc")) or 0) * 1e4,
            })
        if len(arr) < PAGE_SIZE:
            break
        page += 1
    if not quotes:
        raise ConnectionError("sina sector stocks failed")
    return quotes


def fetch_sector_stocks(code):
    """板块成分股实时行情（新浪板块代码优先走新浪成分接口）。"""
    if str(code).startswith(("new_", "gn_", "hangye_")):
        return _sina_fetch_sector_stocks(code)
    for host in EM_CLIST_HOSTS:
        try:
            quotes, pn = [], 1
            while True:
                params = {"pn": pn, "pz": PAGE_SIZE, "po": 1, "np": 1,
                          "fltt": 2, "invt": 2, "fid": "f3", "fs": "b:" + code,
                          "fields": CLIST_FIELDS}
                data = (_get("https://%s/api/qt/clist/get" % host, params)
                        .json().get("data") or {})
                diff = data.get("diff") or []
                if not diff:
                    break
                quotes.extend(_em_normalize_quote(it) for it in diff)
                if len(diff) < PAGE_SIZE:
                    break
                pn += 1
            if quotes:
                return quotes
        except Exception:  # noqa
            continue
    raise ConnectionError("sector stocks failed")


# ================= 对外统一入口（含降级） =================
def _any_open(hosts):
    return any(not _is_open(h) for h in hosts)


def fetch_all_quotes():
    global list_source
    if _any_open(EM_CLIST_HOSTS):
        try:
            q = _em_fetch_all_quotes()
            if q:
                list_source = "eastmoney"
                _save_stock_list(q)
                return q
        except Exception:  # noqa
            pass
    if not _is_open("vip.stock.finance.sina.com.cn"):
        try:
            q = _sina_fetch_all_quotes()
            if q:
                list_source = "sina"
                _save_stock_list(q)
                return q
        except Exception:  # noqa
            pass
    q = _tx_fetch_all_quotes_from_cache()
    list_source = "tencent-cache"
    return q


def fetch_indices():
    if _any_open(EM_ULIST_HOSTS):
        try:
            return _em_fetch_indices()
        except Exception:  # noqa
            pass
    return _tx_fetch_indices()


def _fetch_quotes_by_secids_uncached(secids):
    if _any_open(EM_ULIST_HOSTS):
        try:
            return _em_fetch_quotes_by_secids(secids)
        except Exception:  # noqa
            pass
    return _tx_fetch_quotes_by_secids(secids)


def fetch_quotes_by_secids(secids):
    secids = list(secids or [])
    if not secids:
        return []
    key = ("quotes", tuple(secids))
    return _cached(key, 4.0,
                   lambda: _fetch_quotes_by_secids_uncached(secids))


def _fetch_kline_uncached(secid, klt=101, fqt=1, lmt=250):
    if _any_open(EM_KLINE_HOSTS):
        try:
            return _em_fetch_kline(secid, klt=klt, fqt=fqt, lmt=lmt)
        except Exception:  # noqa
            pass
    if not _is_open("web.ifzq.gtimg.cn"):
        try:
            return _tx_fetch_kline(secid, klt=klt, fqt=fqt, lmt=lmt)
        except Exception:  # noqa
            pass
    return _sina_fetch_kline(secid, klt=klt, fqt=fqt, lmt=lmt)


def fetch_kline(secid, klt=101, fqt=1, lmt=250):
    # 详情页的日K(250)与筹码(160)统一只拉一次 250 根，之后按需截取。
    if lmt and lmt >= 120:
        fetch_lmt = max(int(lmt), 250)
        ttl = 12.0 if klt == 101 else 60.0
        key = ("kline", secid, klt, fqt, fetch_lmt)
        data = _cached(key, ttl, lambda: _fetch_kline_uncached(
            secid, klt=klt, fqt=fqt, lmt=fetch_lmt))
        items = data.get("items") or []
        if len(items) > lmt:
            out = dict(data)
            out["items"] = items[-lmt:]
            return out
        return data
    return _fetch_kline_uncached(secid, klt=klt, fqt=fqt, lmt=lmt)


def _fetch_trends_uncached(secid):
    if _any_open(EM_KLINE_HOSTS):
        try:
            return _em_fetch_trends(secid)
        except Exception:  # noqa
            pass
    return _tx_fetch_trends(secid)


def fetch_trends(secid):
    return _cached(("trends", secid), 8.0,
                   lambda: _fetch_trends_uncached(secid))
