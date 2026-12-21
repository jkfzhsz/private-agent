"""常驻提示词片段（prompt segments）。

2026-12-13 新增。承载「从 skill_lessons 转常驻」的内容（spec §4.3 / §4.4）：

这些规范**十次有八次想不起要检索**，靠 recall 必然失效；本身又短，常驻成本低，
故注入 system prompt 而非留在经验库。与 `context.identity`（身份/协作规则）分开，
因为语义不同：identity 是"我是谁"，这里是"收尾与安全怎么做"。

设计：
- 内容存文件（`config/prompt_segments/*.md`），改规则不必改代码；
- 按 mtime 缓存，避免每次会话读盘；
- 文件缺失或读取失败一律返回空串 —— **注入失败绝不阻断会话**。

注意：本段文本变化会改变 frozen_hash，旧会话走 `replace_frozen_zone` 自动重建（已有机制）。
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

_SEGMENT_DIR = Path(__file__).resolve().parents[2] / "config" / "prompt_segments"

# path -> (mtime, content)
_CACHE: dict[str, tuple[float, str]] = {}


def _load(name: str, *, drop_first_heading: bool = True) -> str:
    """读取一个片段文件（带 mtime 缓存）。失败返回空串。"""
    path = _SEGMENT_DIR / name
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    hit = _CACHE.get(str(path))
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        text = path.read_text(encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        logger.warning("prompt segment read failed name=%s err=%s", name, e)
        return ""
    if drop_first_heading:
        # 去掉文件首行一级标题（文件本身是给维护者看的，注入时不需要重复标题）
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.startswith("# "):
                text = "\n".join(lines[i + 1:]).lstrip("\n")
                break
        # 去掉 HTML 注释（维护说明，不注入 prompt 以省 token）
        text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
        # 去掉注释删除后残留的尾部分隔线
        text = re.sub(r"\n\s*-{3,}\s*$", "", text).strip()
    _CACHE[str(path)] = (mtime, text)
    return text


def load_delivery_and_safety() -> str:
    """「交付与安全规范」段（来源：18 条 skill_lessons 转常驻）。"""
    body = _load("delivery_and_safety.md")
    if not body.strip():
        return ""
    return body.strip()


def clear_cache() -> None:
    """清缓存（改完片段文件后无需重启可直接生效）。"""
    _CACHE.clear()
