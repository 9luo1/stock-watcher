# -*- coding: utf-8 -*-
"""跌破百分比预警：存储、批量行情检查与触发状态管理。"""
import json
import os
import threading
import time
import uuid

from . import datasource as ds

from . import paths as _paths
_DATA_DIR = _paths.DATA_DIR
_ALERTS_FILE = os.path.join(_DATA_DIR, "alerts.json")


class AlertManager:
    def __init__(self):
        self._lock = threading.Lock()
        self.alerts = []
        self._load()

    # ---------- 持久化 ----------
    def _load(self):
        try:
            with open(_ALERTS_FILE, "r", encoding="utf-8") as fh:
                self.alerts = json.load(fh)
        except Exception:
            self.alerts = []

    def _save(self):
        try:
            os.makedirs(_DATA_DIR, exist_ok=True)
            with open(_ALERTS_FILE, "w", encoding="utf-8") as fh:
                json.dump(self.alerts, fh, ensure_ascii=False, indent=2)
        except Exception:
            pass

    # ---------- CRUD ----------
    def add(self, code, name, market, base_price, threshold_pct, enabled=True):
        base_price = float(base_price)
        threshold_pct = float(threshold_pct)
        if base_price <= 0 or not (0 < threshold_pct <= 100):
            raise ValueError("参数不合法")
        alert = {
            "id": uuid.uuid4().hex[:8],
            "code": str(code), "name": name, "market": int(market),
            "base_price": round(base_price, 4),
            "threshold_pct": round(threshold_pct, 2),
            "trigger_price": round(base_price * (1 - threshold_pct / 100.0), 4),
            "enabled": bool(enabled), "triggered": False,
            "last_price": None, "last_check": None,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self._lock:
            self.alerts.append(alert)
            self._save()
        return alert

    def update(self, alert_id, **kw):
        with self._lock:
            for a in self.alerts:
                if a["id"] != alert_id:
                    continue
                if "base_price" in kw or "threshold_pct" in kw:
                    base = float(kw.get("base_price", a["base_price"]))
                    thr = float(kw.get("threshold_pct", a["threshold_pct"]))
                    if base <= 0 or not (0 < thr <= 100):
                        raise ValueError("参数不合法")
                    a["base_price"] = round(base, 4)
                    a["threshold_pct"] = round(thr, 2)
                    a["trigger_price"] = round(base * (1 - thr / 100.0), 4)
                    a["triggered"] = False
                for k, v in kw.items():
                    if k in ("base_price", "threshold_pct"):
                        continue
                    a[k] = v
                self._save()
                return a
        return None

    def delete(self, alert_id):
        with self._lock:
            before = len(self.alerts)
            self.alerts = [a for a in self.alerts if a["id"] != alert_id]
            if len(self.alerts) != before:
                self._save()
                return True
        return False

    def list_all(self):
        with self._lock:
            return list(self.alerts)

    def toggle(self, alert_id, enabled):
        return self.update(alert_id, enabled=bool(enabled))

    # ---------- 检查 ----------
    def check(self):
        """批量获取启用预警的最新价并更新触发状态，返回新触发事件。"""
        with self._lock:
            enabled = [a for a in self.alerts if a["enabled"]]
        if not enabled:
            return []
        secids = ["%s.%s" % (a["market"], a["code"]) for a in enabled]
        try:
            quotes = ds.fetch_quotes_by_secids(secids)
        except Exception:
            return []
        by_code = {q["code"]: q for q in quotes if q.get("code")}
        events = []
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            for a in enabled:
                q = by_code.get(a["code"])
                if not q or q.get("price") is None:
                    continue
                a["last_price"] = q["price"]
                a["last_check"] = now
                price = q["price"]
                trig = a["trigger_price"]
                if price <= trig and not a["triggered"]:
                    a["triggered"] = True
                    events.append(dict(a))
                elif price > trig and a["triggered"]:
                    a["triggered"] = False
            self._save()
        return events
