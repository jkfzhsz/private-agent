# -*- coding: utf-8 -*-
"""腾讯日 K（A/H 不复权 + 前复权），增量补齐到最近交易日。

用法：
  python fetch_quotes.py                 # 补齐 2024..今年 的所有缺失年文件，并刷新今年
  python fetch_quotes.py --year 2027     # 补指定年
产物：raw/tencent/<sym>_<year>.csv、raw/tencent_qfq/<sym>_<year>.csv、quotes_all.csv、quotes_qfq_all.csv
"""
import argparse
import os
import sys
import time
import random

import pandas as pd
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import RAW, STOCKS, sym_a, sym_h  # noqa: E402

S = requests.Session()
S.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
UA = S.headers["User-Agent"]
START_YEAR = 2024
COLS = ["date", "open", "close", "high", "low", "volume"]


def _get_json(url, params, tries=4, timeout=25):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, params=params, headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"}, timeout=timeout)
            if r.status_code == 429:
                time.sleep(3 * (i + 1))
                continue
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"tencent kline failed: {last}")


def fetch_rows(sym, start, end, adj):
    """adj=False: 不复权（kline/kline）；adj=True: 前复权（fqkline/get）。"""
    if adj:
        url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
        j = _get_json(url, {"param": f"{sym},day,{start},{end},400,qfq"})
        o = (j.get("data") or {}).get(sym) or {}
        days = o.get("qfqday") or o.get("day") or []
    else:
        url = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"
        j = _get_json(url, {"param": f"{sym},day,{start},{end},400"})
        o = (j.get("data") or {}).get(sym) or {}
        days = o.get("day") or []
    rows = []
    for d in days:
        try:
            rows.append({"date": str(d[0])[:10], "open": float(d[1]), "close": float(d[2]),
                         "high": float(d[3]), "low": float(d[4]), "volume": float(d[5])})
        except (IndexError, ValueError):
            continue
    return rows


def file_dir(adj):
    return os.path.join(RAW, "tencent_qfq" if adj else "tencent")


def ensure_year_file(sym, year, adj=False, refetch=False):
    """年文件不存在（或 refetch=True）则抓全年写入；返回行数。"""
    fp = os.path.join(file_dir(adj), f"{sym}_{year}.csv")
    if os.path.exists(fp) and not refetch:
        try:
            return len(pd.read_csv(fp, dtype={"date": str}))
        except pd.errors.EmptyDataError:
            pass
    rows = fetch_rows(sym, f"{year}-01-01", f"{year}-12-31", adj)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    pd.DataFrame(rows, columns=COLS).to_csv(fp, index=False, encoding="utf-8-sig")
    time.sleep(0.35 + random.random() * 0.3)
    return len(rows)


def append_incremental(sym, year, adj=False):
    """刷新今年：已有文件只追加最后日期之后的新行（若无新行不改文件）。"""
    fp = os.path.join(file_dir(adj), f"{sym}_{year}.csv")
    if not os.path.exists(fp):
        return ensure_year_file(sym, year, adj)
    try:
        old = pd.read_csv(fp, dtype={"date": str})
    except pd.errors.EmptyDataError:
        return ensure_year_file(sym, year, adj)
    last = old["date"].max() if len(old) else f"{year}-01-01"
    start = (pd.Timestamp(last) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    today = pd.Timestamp.today().strftime("%Y-%m-%d")
    if start > today:
        return len(old)
    new = fetch_rows(sym, start, f"{year}-12-31", adj)
    time.sleep(0.35 + random.random() * 0.3)
    if not new:
        return len(old)
    merged = pd.concat([old, pd.DataFrame(new, columns=COLS)], ignore_index=True)
    merged = merged.drop_duplicates(subset=["date"], keep="last").sort_values("date")
    merged.to_csv(fp, index=False, encoding="utf-8-sig")
    return len(merged)


def rebuild_merged():
    """合并所有年文件为 quotes_all.csv / quotes_qfq_all.csv（带 name/code/leg/group）。"""
    for adj, sub, out in ((False, "tencent", "quotes_all.csv"), (True, "tencent_qfq", "quotes_qfq_all.csv")):
        recs = []
        for name, (ac, hc, grp) in STOCKS.items():
            for leg, code in (("A", ac), ("H", hc)):
                sym = sym_a(ac) if leg == "A" else sym_h(hc)
                for year in range(START_YEAR, pd.Timestamp.today().year + 1):
                    fp = os.path.join(RAW, sub, f"{sym}_{year}.csv")
                    if not os.path.exists(fp):
                        continue
                    try:
                        df = pd.read_csv(fp, dtype={"date": str})
                    except pd.errors.EmptyDataError:
                        continue
                    if len(df) == 0:
                        continue
                    df["name"], df["code"], df["leg"], df["group"] = name, code, leg, grp
                    recs.append(df)
        allf = pd.concat(recs, ignore_index=True) if recs else pd.DataFrame(columns=COLS + ["name", "code", "leg", "group"])
        allf = allf.drop_duplicates(subset=["leg", "code", "date"]).sort_values(["leg", "code", "date"])
        allf.to_csv(os.path.join(RAW, sub, out), index=False, encoding="utf-8-sig")
        print(f"merged {sub}/{out}: {len(allf)} rows")


def refresh(refetch_year=None):
    """补齐所有股票 2024..今年：往年缺失文件才抓（已存在则跳过），今年只增量追加。"""
    this_year = pd.Timestamp.today().year
    total_calls = 0
    for name, (ac, hc, _g) in STOCKS.items():
        for sym in (sym_a(ac), sym_h(hc)):
            for year in range(START_YEAR, this_year + 1):
                for adj in (False, True):
                    fp = os.path.join(file_dir(adj), f"{sym}_{year}.csv")
                    is_target = (refetch_year == year) or (refetch_year is None and year == this_year)
                    if not os.path.exists(fp):
                        ensure_year_file(sym, year, adj)
                        total_calls += 1
                    elif is_target and year == this_year and refetch_year is None:
                        append_incremental(sym, year, adj)
                    elif refetch_year == year:
                        ensure_year_file(sym, year, adj, refetch=True)
                        total_calls += 1
    rebuild_merged()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int, default=None)
    args = ap.parse_args()
    refresh(args.year)
