# -*- coding: utf-8 -*-
"""iFinD MCP 切片取数（官方口径补缺 / 新月份增量）。

硬规则（2026-12-21 实测）：
  - MCP 每次最多 **100 行**（找到 N 条>100 会被静默截断），故切片 = ≤3 只股票 × 1 个自然月；
  - 主体必须写「名称(代码.交易所)」；H 股「中国石油」须写「中国石油股份(00857.HK)」防匹配 ADR；
  - 串行单飞、间隔 0.9~1.4s、429/超时指数退避；解析前检查「找到 N 条 / 以下为部分数据」。
缓存：raw/ifind/<kind>__<yyyymm>__g<idx>.json（已存在则跳过）。
"""
import argparse
import json
import os
import random
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import RAW, STOCKS, IFIND_DIR  # noqa: E402

IF_DIR = os.path.join(RAW, "ifind")
os.makedirs(IF_DIR, exist_ok=True)

# 4 组 × ≤3 只；g2 只有 2 只，g3 只有 3 只
GROUPS_SBS = [["中芯国际", "招商银行", "中国移动"], ["中国石油股份", "紫金矿业", "美的集团"],
              ["顺丰控股", "宁德时代"], ["恒瑞医药", "海天味业", "三花智控"]]
GROUPS_AHP = [["中芯国际", "招商银行", "宁德时代"], ["中国移动", "中国石油", "紫金矿业"],
              ["美的集团", "顺丰控股", "恒瑞医药"], ["海天味业", "三花智控"]]
# SBS 查询里 中国石油股份 需要带 H 代码；其余用 H 代码。AHP 用 A 代码。
_ALIAS_SBS = {"中国石油股份": "中国石油股份"}


def _call():
    if IFIND_DIR not in sys.path:
        sys.path.insert(0, IFIND_DIR)
    from call import call as _c  # 动态导入，避免无密钥环境导入失败
    return _c


def month_bounds(ym):
    y, m = int(ym[:4]), int(ym[4:])
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return f"{y}-{m:02d}-01", f"{ny}-{nm:02d}-01"


def parse_answer(ans):
    rows = [l for l in ans.split("\n") if l.strip().startswith("|")]
    if len(rows) < 3:
        return []
    head = [h.strip() for h in rows[0].strip().strip("|").split("|")]
    out = []
    for l in rows[2:]:
        cells = [c.strip() for c in l.strip().strip("|").split("|")]
        if len(cells) != len(head):
            continue
        out.append(dict(zip(head, cells)))
    return out


def _call_retry(tool, q, tries=5, log=None):
    call = _call()
    for i in range(tries):
        try:
            r = call("global_stock" if tool == "global_stock_quotes" else "stock", tool, {"query": q})
            inner = json.loads(r["data"]["result"]["content"][0]["text"])
            ans = inner.get("data", {}).get("answer") or ""
            if not ans:
                raise RuntimeError("empty answer")
            return ans
        except Exception as e:  # noqa: BLE001
            s = str(e)
            if any(k in s for k in ("429", "Too Many", "timeout", "Timeout", "empty answer", "Connection")):
                wait = 3 * (i + 1) + random.random() * 1.5
                if log:
                    log(f"  retry {i+1} after {wait:.1f}s: {s[:120]}")
                time.sleep(wait)
            else:
                raise
    raise RuntimeError("max retries: " + q[:120])


def slice_path(kind, ym, gi):
    return os.path.join(IF_DIR, f"{kind}__{ym}__g{gi}.json")


def run_slice(kind, ym, gi, force=False, log=None):
    """抓取一个切片（幂等：缓存存在则跳过）。返回 (rows, cached)。"""
    key = kind.split("_")[1] if kind.startswith("ifind_") else kind
    assert key in ("sbs", "ahp"), kind
    fp = slice_path(key, ym, gi)
    if os.path.exists(fp) and not force:
        m = json.load(open(fp, encoding="utf-8"))
        return len(m.get("rows") or []), True
    groups = GROUPS_SBS if key == "sbs" else GROUPS_AHP
    grp = groups[gi]
    d1, d2 = month_bounds(ym)
    end = str(pd_timestamp_minus_day(d2))
    if key == "sbs":
        names = "、".join(f"{n}({STOCKS[n][1]}.HK)" for n in grp)
        q = f"{names} {d1}至{end}每个交易日的港股通持股占比"
        tool = "global_stock_quotes"
    else:
        names = "、".join(f"{n}({STOCKS[n][0]})" for n in grp)
        q = f"{names} {d1}至{end}每个交易日的AH股溢价率、收盘价、成交量、成交额、换手率"
        tool = "get_stock_performance"
    if log:
        log(f"ifind {key} {ym} g{gi} -> {q[:70]}...")
    ans = _call_retry(tool, q, log=log)
    rows = parse_answer(ans)
    m_found = re.search(r"找到(\d+)条", ans)
    found = int(m_found.group(1)) if m_found else None
    truncated = "以下为部分数据" in ans
    if truncated:
        # 不缓存截断结果，交给上层重试/换更小切片
        raise RuntimeError(f"truncated slice {key} {ym} g{gi}: found={found} rows={len(rows)} query={q[:80]}")
    if not rows:
        raise RuntimeError(f"empty rows {key} {ym} g{gi}: query={q[:80]}")
    meta = {"query": q, "key": key, "ym": ym, "g": gi, "rows": rows, "found": found, "truncated": False}
    os.makedirs(IF_DIR, exist_ok=True)
    tmp = fp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    os.replace(tmp, fp)
    return len(rows), False


def pd_timestamp_minus_day(date_str):
    from datetime import date, timedelta
    y, m, d = [int(x) for x in date_str.split("-")]
    return (date(y, m, d) - timedelta(days=1)).isoformat()


def build_slices(kind, months):
    """生成切片清单 [{'kind','ym','gi','path'}]；仅保留缓存缺失的（已缓存的列入 skip）。"""
    key = kind.split("_")[1] if kind.startswith("ifind_") else kind
    groups = GROUPS_SBS if key == "sbs" else GROUPS_AHP
    out = []
    for ym in months:
        for gi in range(len(groups)):
            out.append({"kind": key, "ym": ym, "gi": gi, "path": slice_path(key, ym, gi)})
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", choices=["sbs", "ahp"])
    ap.add_argument("months", nargs="+", help="如 202701 202702，或区间 202601-202612")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    months = []
    for tok in args.months:
        if "-" in tok:
            from config import ym_list
            a, b = tok.split("-")
            months += ym_list(a, b)
        else:
            months.append(tok)
    groups = GROUPS_SBS if args.kind == "sbs" else GROUPS_AHP
    for ym in months:
        for gi in range(len(groups)):
            n, cached = run_slice(args.kind, ym, gi, force=args.force, log=print)
            print(f"{args.kind} {ym} g{gi} rows={n} cached={cached}")
            time.sleep(0.9 + random.random() * 0.4)
