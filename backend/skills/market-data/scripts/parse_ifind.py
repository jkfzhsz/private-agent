# -*- coding: utf-8 -*-
"""解析 raw/ifind/ 切片缓存 -> raw/ifind/sbs_ifind_long.csv、ahp_ifind_long.csv。

只保留 11 只股票池内的主体；A 侧行情列（收盘价/成交量/成交额/换手率）一并输出。
"""
import glob
import json
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import RAW, STOCKS  # noqa: E402

IF = os.path.join(RAW, "ifind")
NAME_H = {v[1]: k for k, v in STOCKS.items()}
NAME_A = {v[0]: k for k, v in STOCKS.items()}


def parse_sbs():
    recs = []
    for fp in sorted(glob.glob(os.path.join(IF, "sbs__*.json"))):
        m = json.load(open(fp, encoding="utf-8"))
        if m.get("truncated"):
            print("TRUNCATED", fp, m.get("found"))
        for r in m["rows"]:
            sec = (r.get("证券代码") or "").upper()
            if not sec.endswith(".HK"):
                continue  # 跳过 ADR 等
            code = sec.replace(".HK", "").zfill(5)  # 0981.HK / 3750.HK -> 00981 / 03750
            name = NAME_H.get(code)
            if not name:
                continue
            val = (r.get("港股通持股占比（单位：%）") or "").strip()
            dt = r.get("日期")
            if not dt:
                continue
            try:
                v = float(val) if val else None
            except ValueError:
                v = None
            recs.append({"date": f"{dt[:4]}-{dt[4:6]}-{dt[6:]}", "name": name, "sbs_ifind": v})
    df = pd.DataFrame(recs, columns=["date", "name", "sbs_ifind"])
    return df.drop_duplicates(subset=["date", "name"], keep="last").sort_values(["name", "date"])


def _pick(r, pred):
    for k, v in r.items():
        if pred(k):
            return (v or "").strip()
    return ""


def _num(v):
    v = (v or "").strip()
    try:
        return float(v) if v else None
    except ValueError:
        return None


def parse_ahp():
    recs = []
    for fp in sorted(glob.glob(os.path.join(IF, "ahp__*.json"))):
        m = json.load(open(fp, encoding="utf-8"))
        if m.get("truncated"):
            print("TRUNCATED", fp, m.get("found"))
        for r in m["rows"]:
            sec = (r.get("证券代码") or "").upper()
            if not sec.endswith((".SH", ".SZ")):
                continue
            code = sec.split(".")[0].zfill(6)
            name = NAME_A.get(code)
            if not name:
                continue
            dt = r.get("日期")
            if not dt:
                continue
            vol_k = next((k for k in r if k.startswith("成交量")), "")
            vol = _num(r.get(vol_k))
            if vol is not None:
                vol = vol * (1e4 if "万" in vol_k else (1e8 if "亿" in vol_k else 1.0))
            amt_k = next((k for k in r if k.startswith("成交额")), "")
            amt = _num(r.get(amt_k))
            if amt is not None and "亿" in amt_k:
                amt = amt * 1e8
            recs.append({
                "date": f"{dt[:4]}-{dt[4:6]}-{dt[6:]}", "name": name,
                "ahp_ifind": _num(_pick(r, lambda k: k.startswith("AH股溢价率"))),
                "a_close_ifind": _num(_pick(r, lambda k: k == "收盘价")),
                "a_volume_ifind": vol,
                "a_amount_ifind": amt,
                "a_turnover_ifind": _num(_pick(r, lambda k: k.startswith("换手率"))),
            })
    df = pd.DataFrame(recs, columns=["date", "name", "ahp_ifind", "a_close_ifind",
                                     "a_volume_ifind", "a_amount_ifind", "a_turnover_ifind"])
    return df.drop_duplicates(subset=["date", "name"], keep="last").sort_values(["name", "date"])


def run():
    s = parse_sbs()
    s.to_csv(os.path.join(IF, "sbs_ifind_long.csv"), index=False, encoding="utf-8-sig")
    print(f"sbs parsed: rows={len(s)} nonnull={int(s.sbs_ifind.notna().sum())} range={s.date.min()}..{s.date.max()}")
    a = parse_ahp()
    a.to_csv(os.path.join(IF, "ahp_ifind_long.csv"), index=False, encoding="utf-8-sig")
    print(f"ahp parsed: rows={len(a)} nonnull={int(a.ahp_ifind.notna().sum())} range={a.date.min()}..{a.date.max()}")
    return s, a


if __name__ == "__main__":
    run()
