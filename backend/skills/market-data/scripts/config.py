# -*- coding: utf-8 -*-
"""market-data 公共配置：路径、股票池、原子 JSON。

数据根目录默认 D:/PA/data/market/ah（可用环境变量 PA_MARKET_DATA 覆盖用于测试）。
jobs 目录固定为 <数据根>/../jobs（即 D:/PA/data/market/jobs）。
"""
import json
import os
import tempfile
from collections import OrderedDict
from datetime import datetime, timezone, timedelta

CST = timezone(timedelta(hours=8))
LIB = os.path.abspath(os.environ.get("PA_MARKET_DATA") or r"D:/PA/data/market/ah")
RAW = os.path.join(LIB, "raw")
META = os.path.join(LIB, "meta")
JOBS = os.path.abspath(os.environ.get("PA_MARKET_JOBS") or os.path.join(os.path.dirname(LIB), "jobs"))
IFIND_DIR = os.path.abspath(
    os.environ.get("PA_IFIND_SKILL")
    or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "ifind-finance-data")
)
IFIND_DIR = os.path.normpath(IFIND_DIR)

# 11 只 A+H 股票池：name -> (A 代码, H 代码, 分组)
STOCKS = OrderedDict([
    ("中芯国际", ("688981", "00981", "存量-成长")),
    ("招商银行", ("600036", "03968", "存量-高股息")),
    ("宁德时代", ("300750", "03750", "存量-成长")),
    ("中国移动", ("600941", "00941", "存量-高股息")),
    ("中国石油", ("601857", "00857", "存量-高股息")),
    ("紫金矿业", ("601899", "02899", "存量-高股息")),
    ("美的集团", ("000333", "00300", "新上市-2024")),
    ("顺丰控股", ("002352", "06936", "新上市-2024")),
    ("恒瑞医药", ("600276", "01276", "新上市-2025")),
    ("海天味业", ("603288", "03288", "新上市-2025")),
    ("三花智控", ("002050", "02050", "新上市-2025")),
])


def now_str():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")


def ensure_dirs():
    for d in (LIB, RAW, META, JOBS):
        os.makedirs(d, exist_ok=True)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, obj):
    """原子写：同目录临时文件 + os.replace。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def ym_list(start_ym, end_ym):
    """['202401', ..., '202612']"""
    out, y, m = [], int(start_ym[:4]), int(start_ym[4:])
    ey, em = int(end_ym[:4]), int(end_ym[4:])
    while (y, m) <= (ey, em):
        out.append(f"{y}{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def sym_a(code_a):
    return ("sh" if code_a[0] in "69" else "sz") + code_a


def sym_h(code_h):
    return "hk" + code_h
