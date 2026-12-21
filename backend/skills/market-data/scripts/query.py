# -*- coding: utf-8 -*-
"""本地行情库只读查询（0 网络请求）。

用法示例：
  python query.py describe
  python query.py panel --monthly --stocks 招商银行,中芯国际 --start 2025-01 --end 2026-12
  python query.py panel --stocks 顺丰控股 --start 2026-06-01 --end 2026-06-15 \
      --fields date,name,sbs_pct,ah_premium_pct,a_close,h_close --out out.csv
"""
import argparse
import json
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import LIB, META  # noqa: E402

DAILY = os.path.join(LIB, "ah_daily_master.csv")
MONTHLY = os.path.join(LIB, "ah_monthly_monthend.csv")
DEFAULT_FIELDS_DAILY = ["date", "name", "sbs_pct", "ah_premium_pct", "a_close", "h_close", "ret_a_pct", "ret_h_pct"]
DEFAULT_FIELDS_MONTHLY = ["ym", "name", "sbs_date", "sbs_pct_me", "d_sbs_pp", "prem_date", "ah_premium_pct", "d_prem_pp"]


def describe():
    print("LIB:", LIB)
    for fn in sorted(os.listdir(LIB)):
        p = os.path.join(LIB, fn)
        if os.path.isfile(p):
            print(f"  {fn:28s} {os.path.getsize(p)/1024:10.0f} KB")
    vs = os.path.join(META, "validation_summary.json")
    if os.path.exists(vs):
        v = json.load(open(vs, encoding="utf-8"))
        print("validation:", {k: v.get(k) for k in ("generated_at", "rows", "date_min", "date_max", "sbs_src")})
        print("coverage:")
        print(pd.DataFrame(v.get("coverage", [])).to_string())
    print("\nDAILY fields:", list(pd.read_csv(DAILY, nrows=1, dtype={"date": str}).columns))
    print("MONTHLY fields:", list(pd.read_csv(MONTHLY, nrows=1).columns))


def panel(args):
    fp = MONTHLY if args.monthly else DAILY
    df = pd.read_csv(fp, dtype={"date": str, "ym": str})
    if args.monthly:
        if args.start:
            df = df[df.ym >= args.start[:7]]
        if args.end:
            df = df[df.ym <= args.end[:7]]
    else:
        if args.start:
            df = df[df.date >= args.start]
        if args.end:
            df = df[df.date <= args.end]
    if args.stocks:
        names = [s.strip() for s in args.stocks.replace("，", ",").split(",") if s.strip()]
        df = df[df.name.isin(names)]
    if args.jump:
        df = df[df.sbs_jump_flag.astype(str).str.lower() == "true"]
    fields = [f.strip() for f in args.fields.split(",")] if args.fields else (DEFAULT_FIELDS_MONTHLY if args.monthly else DEFAULT_FIELDS_DAILY)
    miss = [f for f in fields if f not in df.columns]
    if miss:
        raise SystemExit(f"unknown fields: {miss}\navailable: {list(df.columns)}")
    out = df[fields]
    if args.out:
        out.to_csv(args.out, index=False, encoding="utf-8-sig")
        print(f"wrote {len(out)} rows -> {args.out}")
    else:
        print(out.to_csv(index=False))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("describe")
    p2 = sub.add_parser("panel")
    p2.add_argument("--monthly", action="store_true")
    p2.add_argument("--stocks", default=None, help="逗号分隔股票简称")
    p2.add_argument("--start", default=None)
    p2.add_argument("--end", default=None)
    p2.add_argument("--fields", default=None)
    p2.add_argument("--jump", action="store_true", help="仅分母跳变日")
    p2.add_argument("--out", default=None)
    a = ap.parse_args()
    if a.cmd == "describe":
        describe()
    else:
        panel(a)
