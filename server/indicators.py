# -*- coding: utf-8 -*-
"""技术指标计算：均线、MACD、筹码分布（近似）。"""
import math


def sma(values, n):
    out = [None] * len(values)
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= n:
            s -= values[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(values, n):
    out = [None] * len(values)
    if not values:
        return out
    k = 2.0 / (n + 1)
    prev = values[0]
    out[0] = prev
    for i in range(1, len(values)):
        prev = prev + k * (values[i] - prev)
        out[i] = prev
    return out


def macd(closes, fast=12, slow=26, signal=9):
    ema_f = ema(closes, fast)
    ema_s = ema(closes, slow)
    dif = [None if a is None or b is None else a - b
           for a, b in zip(ema_f, ema_s)]
    dea = [None] * len(dif)
    k = 2.0 / (signal + 1)
    prev = None
    for i, d in enumerate(dif):
        if d is None:
            continue
        prev = d if prev is None else prev + k * (d - prev)
        dea[i] = prev
    hist = [None if d is None or e is None else (d - e) * 2
            for d, e in zip(dif, dea)]
    return {"dif": dif, "dea": dea, "hist": hist}


def calc_kline_indicators(items):
    """基于日/周/月K线计算 MA5/10/20/60 与 MACD。"""
    closes = [it["close"] for it in items]
    ma = {
        "ma5": sma(closes, 5),
        "ma10": sma(closes, 10),
        "ma20": sma(closes, 20),
        "ma60": sma(closes, 60),
    }
    return {"ma": ma, "macd": macd(closes)}


def chip_distribution(items, days=120, bins=90):
    """筹码分布（历史换手重建近似算法）。

    对最近 days 个交易日，按每日价格区间[low,high]做三角形分布换手，
    峰值位于收盘价；返回价格轴与对应筹码占比。
    """
    data = items[-days:]
    if len(data) < 5:
        return {"prices": [], "amounts": [], "avg_cost": None,
                "profit_ratio": None, "cur_price": None}
    lo = min(it["low"] for it in data if it["low"] is not None)
    hi = max(it["high"] for it in data if it["high"] is not None)
    if hi is None or lo is None or hi <= lo:
        hi = (lo or 1) + 1e-6
    step = (hi - lo) / bins
    prices = [lo + (i + 0.5) * step for i in range(bins)]
    chips = [0.0] * bins

    for it in data:
        low, high, close, vol = it["low"], it["high"], it["close"], it["volume"]
        if low is None or high is None or close is None or not vol or vol <= 0:
            continue
        turnover = it.get("turnover")
        turnover = turnover / 100.0 if turnover else None
        if turnover is None or turnover <= 0 or turnover > 1:
            turnover = 0.20  # 缺换手率时的近似
        span = high - low
        if span <= 1e-9:
            span = 1e-9
        weights = [0.0] * bins
        wsum = 0.0
        for i in range(bins):
            p = prices[i]
            if p < low - 1e-9 or p > high + 1e-9:
                continue
            w = 1.0 - abs(p - close) / span
            if w < 0:
                w = 0.0
            weights[i] = w
            wsum += w
        if wsum <= 0:
            continue
        for i in range(bins):
            if weights[i] > 0:
                # 区间内旧筹码按换手率置换为当日新筹码
                chips[i] = chips[i] * (1 - turnover) + weights[i] / wsum * turnover

    total = sum(chips)
    amounts = [c / total * 100.0 if total > 0 else 0.0 for c in chips]
    avg_cost = (sum(p * a for p, a in zip(prices, amounts)) /
                sum(amounts)) if sum(amounts) > 0 else None
    cur_price = data[-1]["close"]
    profit = sum(a for p, a in zip(prices, amounts)
                 if p <= cur_price) if sum(amounts) > 0 else None
    profit_ratio = round(profit, 2) if profit is not None else None
    return {
        "prices": [round(p, 3) for p in prices],
        "amounts": [round(a, 4) for a in amounts],
        "avg_cost": round(avg_cost, 3) if avg_cost else None,
        "profit_ratio": profit_ratio,
        "cur_price": cur_price,
    }
