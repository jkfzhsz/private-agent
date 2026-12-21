# -*- coding: utf-8 -*-
"""东财港股通（南向）持股日序列：11 只，滚动 2 年窗（当前起点 2024-12-23）。

用途：
  - 持股股数 HOLD_SHARES（股）——用于检测 H 股股本变动/分母跳变，以及「持股数口径」稳健性检验；
  - 比例仅作交叉校验（其分母口径在 中芯/移动/海天/顺丰 与 iFinD H 股口径不一致，**不要用作 sbs_pct**）。
用法：python fetch_southbound_em.py [--stock 招商银行]
产物：raw/southbound_em_<code>.csv、raw/southbound_em_all.csv
"""
import argparse
import os
import sys
import time
import random

import pandas as pd
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import RAW, STOCKS  # noqa: E402

URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
COLS = ("SECURITY_CODE,SECURITY_NAME,TRADE_DATE,HOLD_SHARES,HOLD_SHARES_RATIO,"
        "TOTAL_SHARES_RATIO,CLOSE_PRICE,HOLD_MARKET_CAP,HOLD_SHARES_CHANGE")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"


def fetch_one(code):
    params = {
        "sortColumns": "TRADE_DATE", "sortTypes": "1", "pageSize": "1000", "pageNumber": "1",
        "columns": COLS, "source": "WEB", "client": "WEB",
        "filter": f'(INTERVAL_TYPE="1")(RN=1)(SECURITY_CODE="{code}")(TRADE_DATE>=\'2023-12-01\')(TRADE_DATE<=\'2027-12-31\')',
        "reportName": "RPT_MUTUAL_STOCK_HOLDRANKS",
    }
    last = None
    for i in range(4):
        try:
            r = requests.get(URL, params=params, headers={"User-Agent": UA}, timeout=25)
            j = r.json()
            if not j.get("success"):
                raise RuntimeError(f"em api: {j.get('message')}")
            return pd.DataFrame((j.get("result") or {}).get("data") or [])
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"eastmoney southbound failed: {last}")


def merge_all():
    """按 raw/southbound_em_<code>.csv 汇总 southbound_em_all.csv。返回总行数。"""
    frames = []
    for name, (ac, hc, _g) in STOCKS.items():
        fp = os.path.join(RAW, f"southbound_em_{hc}.csv")
        if os.path.exists(fp):
            try:
                d = pd.read_csv(fp, dtype={"SECURITY_CODE": str})
            except pd.errors.EmptyDataError:
                continue
            if "name" not in d.columns:
                d["name"] = name
            frames.append(d)
    if frames:
        allf = pd.concat(frames, ignore_index=True)
        tmp = os.path.join(RAW, "southbound_em_all.csv.tmp")
        allf.to_csv(tmp, index=False, encoding="utf-8-sig")
        os.replace(tmp, os.path.join(RAW, "southbound_em_all.csv"))
        return len(allf)
    return 0


def refresh(stock=None):
    rows_total = 0
    for name, (ac, hc, _g) in STOCKS.items():
        if stock and name != stock:
            continue
        fp = os.path.join(RAW, f"southbound_em_{hc}.csv")
        df = fetch_one(hc)
        if len(df):
            df["name"] = name
            df.to_csv(fp, index=False, encoding="utf-8-sig")
            time.sleep(0.8 + random.random() * 0.4)
        elif os.path.exists(fp):
            df = pd.read_csv(fp, dtype={"SECURITY_CODE": str})
        rows_total += len(df)
    merge_all()
    return rows_total


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--stock", default=None)
    args = ap.parse_args()
    n = refresh(args.stock)
    print(f"southbound em refreshed: rows={n}")
