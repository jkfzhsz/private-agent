"""A-1 / D-1 回归：流式增量合流器 + 事件 payload NUL 清洗（纯桩，无 DB 往返）。

背景与验收口径见 `docs/diagnosis-2026-09-30-thinking-event-storm.md`：

- 无涯窗口单轮产生 26,723 条 thinking（峰值 224 条/秒）→ 前端逐条 setState
  打满渲染主线程 → "内容一直不显示, 但轮次上限弹窗正常"。
- 合流器把逐 token 增量按「时间 or 长度」阈值合并为块，事件数 O(token) → O(时间)，
  且**内容与顺序不变**（本文件的用例 4/6 即为此断言）。
- D-1：工具输出携带 NUL 时不得让整轮 run_turn 失败（清洗在 jsonb 序列化层完成）。
"""
from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from private_agent.core.stream_coalesce import (
    DEFAULT_DELTA,
    DEFAULT_THINKING,
    StreamCoalescer,
)
from private_agent.storage.react_events import sanitize_payload_json

# ──────────────────────────────────────────────────────────────────────────────
# 测试替身
# ──────────────────────────────────────────────────────────────────────────────


class _FakeClock:
    """可推进的单调时钟 —— 让"时间阈值"用例确定性可测。"""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _collector() -> tuple[list[str], Callable[[str], Awaitable[None]]]:
    out: list[str] = []

    async def emit(text: str) -> None:
        out.append(text)

    return out, emit


# ──────────────────────────────────────────────────────────────────────────────
# A-1 合流器
# ──────────────────────────────────────────────────────────────────────────────


async def test_first_chunk_flushes_immediately() -> None:
    """首个 chunk 立即发出 —— 流式首字延迟不得劣化。"""
    clock = _FakeClock()
    out, emit = _collector()
    c = StreamCoalescer(emit, interval_ms=200, min_chars=200, clock=clock)

    await c.feed("你")

    assert out == ["你"]
    assert c.flush_count == 1


async def test_min_chars_triggers_flush_ignoring_time() -> None:
    """长度阈值（块内累计）先到就立即发出，不被时间阈值拖住。"""
    clock = _FakeClock()
    out, emit = _collector()
    c = StreamCoalescer(emit, interval_ms=10_000, min_chars=10, clock=clock)

    await c.feed("aaaaa")  # 首 chunk → 立即（缓冲清空）
    await c.feed("bbbbb")  # 块内 5 字符，未达阈值且时间未到 → 仅缓冲
    assert out == ["aaaaa"]
    assert c.pending_chars == 5

    await c.feed("ccccc")  # 块内累计 10 字符 → 立即发出
    assert out == ["aaaaa", "bbbbbccccc"]
    assert c.pending_chars == 0

    await c.feed("d")  # 新块重新计时，仅缓冲
    assert out == ["aaaaa", "bbbbbccccc"]
    assert c.pending_chars == 1


async def test_interval_triggers_flush() -> None:
    """距上次 flush 超过 interval → 合并发出。"""
    clock = _FakeClock()
    out, emit = _collector()
    c = StreamCoalescer(emit, interval_ms=200, min_chars=1000, clock=clock)

    await c.feed("a")  # 首 chunk 立即
    await c.feed("b")  # ≤200ms → 仅缓冲
    await c.feed("c")
    assert out == ["a"]
    assert c.pending_chars == 2

    clock.advance(0.25)
    await c.feed("d")  # 超过 200ms → 块 bcd 发出
    assert out == ["a", "bcd"]


async def test_tail_flush_loses_nothing_and_keeps_order() -> None:
    """尾部 flush 后：内容完整、顺序不变、缓冲归零；重复 flush 幂等。"""
    clock = _FakeClock()
    out, emit = _collector()
    c = StreamCoalescer(emit, interval_ms=200, min_chars=200, clock=clock)
    chunks = [f"t{i}" for i in range(500)]

    for t in chunks:
        await c.feed(t)
    assert c.pending_chars > 0, "尾部应有未发出的残余"

    await c.flush()
    assert "".join(out) == "".join(chunks)
    assert c.pending_chars == 0

    n = len(out)
    await c.flush()  # 空缓冲 → no-op
    assert len(out) == n


async def test_empty_input_is_noop() -> None:
    """空增量不产生事件，也不制造"空块"。"""
    out, emit = _collector()
    c = StreamCoalescer(emit)

    await c.feed("")
    await c.flush()

    assert out == []
    assert c.flush_count == 0


async def test_event_count_reduction_on_worst_case() -> None:
    """回归口径：26,723 个逐 token chunk（09-30 实测峰值）合流后的事件数。

    chunk 到达速率按实测 ≈66 条/秒 近似（每 chunk 15ms），断言事件数相较
    逐 chunk 至少下降 90%，且拼接内容一字不差。
    """
    clock = _FakeClock()
    out, emit = _collector()
    c = StreamCoalescer(
        emit,
        interval_ms=DEFAULT_THINKING["interval_ms"],
        min_chars=DEFAULT_THINKING["min_chars"],
        clock=clock,
    )

    n_chunks = 26723
    for _ in range(n_chunks):
        await c.feed("字")
        clock.advance(0.015)
    await c.flush()

    assert len(out) < n_chunks * 0.1, f"降幅不足: {len(out)} / {n_chunks}"
    assert "".join(out) == "字" * n_chunks
    assert c.flush_count == len(out)


async def test_delta_defaults_are_finer_than_thinking() -> None:
    """正文(delta)阈值须比推理(thinking)更细，保打字机手感。"""
    assert DEFAULT_DELTA["interval_ms"] < DEFAULT_THINKING["interval_ms"]
    assert DEFAULT_DELTA["min_chars"] < DEFAULT_THINKING["min_chars"]


async def test_coalescer_emit_exception_propagates() -> None:
    """emit 抛异常必须上抛（不吞）—— 落库降级在 _emit_event 层处理。"""
    calls: list[str] = []

    async def boom(text: str) -> None:
        calls.append(text)
        raise RuntimeError("db down")

    c = StreamCoalescer(boom, interval_ms=200, min_chars=1)
    try:
        await c.feed("x")
    except RuntimeError:
        pass
    else:  # pragma: no cover - 断言分支
        raise AssertionError("emit 异常被吞掉了")
    assert calls == ["x"]


# ──────────────────────────────────────────────────────────────────────────────
# D-1 NUL 清洗
# ──────────────────────────────────────────────────────────────────────────────


def test_sanitize_payload_json_strips_nul() -> None:
    """NUL 必须被清洗 —— 否则 jsonb 插入抛 UntranslatableCharacterError。"""
    raw: dict[str, Any] = {
        "output": "abc\x00def",
        "nested": {"k": "\x00", "keep": "ok"},
        "n": 1,
    }

    s = sanitize_payload_json(raw)

    assert "\\u0000" not in s
    assert "\x00" not in s
    back = json.loads(s)
    assert back["output"] == "abcdef"
    assert back["nested"]["k"] == ""
    assert back["nested"]["keep"] == "ok"
    assert back["n"] == 1


def test_sanitize_payload_json_keeps_normal_content() -> None:
    """常规内容（含中文/路径/换行）不得被改动。"""
    raw: dict[str, Any] = {
        "content": "中文内容 ✅ 正常",
        "path": "D:\\Private agent\\backend\\a.py",
        "text": "line1\nline2\ttab",
    }

    assert json.loads(sanitize_payload_json(raw)) == raw
