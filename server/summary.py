# -*- coding: utf-8 -*-
"""全市场统计：月度涨跌幅与近期横盘交易日分类。

- 断点续算：每只股票的结果实时写入 data/monthly_partial.json，
  中途失败/重启后再次计算会自动跳过已完成部分。
- 完成后结果缓存到 data/monthly_cache.json，同一天内直接返回。

横盘判定：最近连续区间最高价/最低价振幅 <= 8%，最长统计 30 个交易日。
"""
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import datasource as ds

from . import paths as _paths
_DATA_DIR = _paths.DATA_DIR
_CACHE_FILE = os.path.join(_DATA_DIR, "monthly_cache.json")
_PARTIAL_FILE = os.path.join(_DATA_DIR, "monthly_partial.json")
_SCHEMA_VERSION = 2
_SIDEWAYS_MAX_DAYS = 30
_SIDEWAYS_RANGE_PCT = 8.0


def _matches_category(pct, category):
    if category == "up_ge20":
        return pct >= 20
    if category == "up_10_20":
        return 10 <= pct < 20
    if category == "down_10_20":
        return -20 < pct <= -10
    if category == "down_ge20":
        return pct <= -20
    return True


def _matches_sideways_category(days, category):
    if category == "days_ge3":
        return days >= 3
    if category == "days_ge7":
        return days >= 7
    if category == "days_ge14":
        return days >= 14
    if category == "days_ge30":
        return days >= 30
    return True


def _calc_sideways(items, max_days=_SIDEWAYS_MAX_DAYS,
                   range_pct=_SIDEWAYS_RANGE_PCT):
    """计算最近连续横盘交易日数（最高最低区间振幅口径）。"""
    bars = []
    for it in items[-max_days:]:
        try:
            high = float(it["high"])
            low = float(it["low"])
            close = float(it["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if high > 0 and low > 0 and close > 0:
            bars.append((it.get("date"), high, low, close))
    if len(bars) < 3:
        return {"sideways_days": 0, "sideways_amplitude": None,
                "sideways_high": None, "sideways_low": None,
                "sideways_start": None, "sideways_end": None}
    for n in range(len(bars), 2, -1):
        window = bars[-n:]
        high = max(b[1] for b in window)
        low = min(b[2] for b in window)
        avg = sum(b[3] for b in window) / n
        if avg <= 0:
            continue
        amplitude = (high - low) / avg * 100.0
        if amplitude <= range_pct:
            return {
                "sideways_days": n,
                "sideways_amplitude": round(amplitude, 2),
                "sideways_high": round(high, 3),
                "sideways_low": round(low, 3),
                "sideways_start": window[0][0],
                "sideways_end": window[-1][0],
            }
    return {"sideways_days": 0, "sideways_amplitude": None,
            "sideways_high": None, "sideways_low": None,
            "sideways_start": None, "sideways_end": None}


class SummaryBuilder:
    def __init__(self):
        self._lock = threading.Lock()
        self._cache = None
        self._job = {"running": False, "total": 0, "done": 0,
                     "message": "", "started_at": None}
        self._load_cache()

    # ---------- 持久化 ----------
    def _load_cache(self):
        try:
            with open(_CACHE_FILE, "r", encoding="utf-8") as fh:
                self._cache = json.load(fh)
        except Exception:
            self._cache = None

    def _save_cache(self, cache):
        try:
            os.makedirs(_DATA_DIR, exist_ok=True)
            with open(_CACHE_FILE, "w", encoding="utf-8") as fh:
                json.dump(cache, fh, ensure_ascii=False)
        except Exception:
            pass

    def _load_partial(self):
        try:
            with open(_PARTIAL_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if data.get("schema_version") != _SCHEMA_VERSION:
                return {}
            return data.get("items") or {}
        except Exception:
            return {}

    def _save_partial(self, items):
        try:
            os.makedirs(_DATA_DIR, exist_ok=True)
            with open(_PARTIAL_FILE, "w", encoding="utf-8") as fh:
                json.dump({"schema_version": _SCHEMA_VERSION,
                           "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "items": items}, fh, ensure_ascii=False)
        except Exception:
            pass

    # ---------- 查询 ----------
    def get_status(self):
        with self._lock:
            return dict(self._job)

    def get_summary(self, market=None, category=None, force_refresh=False):
        if force_refresh:
            self.build(force=True)
        with self._lock:
            cache = self._cache
        if not cache or not cache.get("items"):
            return {"trade_date": None, "items": [], "counts": {}, "cached": False}
        items = cache["items"]
        if market in ("沪", "深", "京"):
            items = [i for i in items if i.get("market_name") == market]
        counts = {
            key: sum(1 for i in items if _matches_category(i["pct_month"], key))
            for key in ("up_ge20", "up_10_20", "down_10_20", "down_ge20")
        }
        if category in ("up_ge20", "up_10_20", "down_10_20", "down_ge20"):
            # 前端只取当前分类，>=20% 的标签页不再等待并传输全市场数据。
            items = [i for i in items
                     if _matches_category(i["pct_month"], category)]
        return {"trade_date": cache.get("trade_date"),
                "generated_at": cache.get("generated_at"),
                "category": category, "total": len(items),
                "items": items, "counts": counts, "cached": True}

    def get_sideways(self, market=None, category=None):
        with self._lock:
            cache = self._cache
        if not cache or not cache.get("items"):
            return {"trade_date": None, "items": [], "counts": {},
                    "threshold_pct": _SIDEWAYS_RANGE_PCT, "cached": False}
        all_items = cache["items"]
        valid = [i for i in all_items if "sideways_days" in i]
        if len(valid) != len(all_items):
            return {"trade_date": cache.get("trade_date"), "items": [],
                    "counts": {"days_ge3": 0, "days_ge7": 0,
                               "days_ge14": 0, "days_ge30": 0},
                    "threshold_pct": _SIDEWAYS_RANGE_PCT, "cached": False}
        items = valid
        if market in ("沪", "深", "京"):
            items = [i for i in items if i.get("market_name") == market]
        counts = {
            key: sum(1 for i in items
                     if _matches_sideways_category(i.get("sideways_days", 0), key))
            for key in ("days_ge3", "days_ge7", "days_ge14", "days_ge30")
        }
        if category in ("days_ge3", "days_ge7", "days_ge14", "days_ge30"):
            items = [i for i in items
                     if _matches_sideways_category(i.get("sideways_days", 0), category)]
            items.sort(key=lambda i: (-i.get("sideways_days", 0),
                                      i.get("sideways_amplitude") or 999))
        return {"trade_date": cache.get("trade_date"),
                "generated_at": cache.get("generated_at"),
                "category": category, "total": len(items),
                "threshold_pct": _SIDEWAYS_RANGE_PCT,
                "items": items, "counts": counts, "cached": True}

    # ---------- 构建 ----------
    def build(self, force=False):
        with self._lock:
            if self._job["running"]:
                return False
            self._job = {"running": True, "total": 0, "done": 0,
                         "message": "正在拉取全市场行情…", "started_at": time.time(),
                         "force": force}
        threading.Thread(target=self._run, args=(force,), daemon=True).start()
        return True

    def _run(self, force):
        try:
            quotes = ds.fetch_all_quotes()
            partial = {} if force else self._load_partial()
            todo = [q for q in quotes if force or q["code"] not in partial]
            total = len(todo)
            self._update_job(total=total, done=0,
                             message="正在计算月度涨跌幅与近期横盘天数（首次约需数分钟）…")
            with ThreadPoolExecutor(max_workers=24) as pool:
                futures = {pool.submit(self._pct_month, q): q for q in todo}
                for i, fut in enumerate(as_completed(futures)):
                    q = futures[fut]
                    r = fut.result()
                    if r:
                        partial[q["code"]] = r
                    # 降低断点文件的写入频率，避免大量 JSON 落盘拖慢抓取。
                    if i % 200 == 0 or i == total - 1:
                        self._save_partial(partial)
                    self._update_job(total=total, done=i + 1)
            items = sorted(partial.values(), key=lambda x: x["pct_month"],
                           reverse=True)
            trade_date = self._last_trade_date()
            with self._lock:
                self._cache = {
                    "schema_version": _SCHEMA_VERSION,
                    "trade_date": trade_date,
                    "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "items": items,
                }
                self._save_cache(self._cache)
                self._save_partial(partial)
                self._job = {"running": False, "total": total,
                             "done": len(items), "message": "完成"}
        except Exception as e:  # noqa
            self._update_job(running=False, message="失败：%s" % e)

    def _pct_month(self, q):
        """单只股票：月涨跌幅 + 最近连续横盘交易日。"""
        try:
            secid = q.get("secid")
            if not secid:
                return None
            k = ds.fetch_kline(secid, klt=101, fqt=1, lmt=35)
            closes = [it["close"] for it in k["items"] if it["close"] is not None]
            if len(closes) < 24:
                return None
            base = closes[-23]
            if not base:
                return None
            pct = (closes[-1] - base) / base * 100.0
            result = {
                "code": q["code"], "name": q["name"],
                "market_name": q["market_name"], "price": closes[-1],
                "prev_month_price": base, "pct_month": round(pct, 2),
            }
            result.update(_calc_sideways(k["items"]))
            return result
        except Exception:
            return None

    def _last_trade_date(self):
        try:
            k = ds.fetch_kline("1.000001", klt=101, fqt=0, lmt=3)
            if k["items"]:
                return k["items"][-1]["date"]
        except Exception:
            pass
        return time.strftime("%Y-%m-%d")

    def _update_job(self, **kw):
        with self._lock:
            self._job.update(kw)
