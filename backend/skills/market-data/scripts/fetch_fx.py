# -*- coding: utf-8 -*-
"""央行人民币汇率中间价（港元，100 港元兑人民币）日序列刷新。

用法：python fetch_fx.py [--force]
产物：raw/fx_currency_boc_safe.csv（列含 日期 / 港元 等 26 列）
说明：优先 akshare.currency_boc_safe()（akshare 依赖 requests+bs4+lxml+pandas，系统 Python 已装）；
      若 akshare 不可用则保留现有缓存并报错，不破坏已有文件。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import RAW  # noqa: E402

OUT = os.path.join(RAW, "fx_currency_boc_safe.csv")


def refresh():
    import akshare as ak
    df = ak.currency_boc_safe()
    if df is None or len(df) < 100 or "港元" not in df.columns:
        raise RuntimeError("currency_boc_safe 返回异常，保留旧缓存")
    tmp = OUT + ".tmp"
    df.to_csv(tmp, index=False, encoding="utf-8-sig")
    os.replace(tmp, OUT)
    return len(df), str(df["日期"].max())


if __name__ == "__main__":
    n, last = refresh()
    print(f"fx refreshed: rows={n} last={last} -> {OUT}")
