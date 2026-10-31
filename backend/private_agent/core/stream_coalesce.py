"""流式增量合流器 —— 事件风暴治理 A-1(2026-09-30)。

背景
----
推理模型(如 `deepseek-v4.1-flash-global`)流式逐 token 返回
`reasoning_content`, 旧实现对**每个 chunk** 都调
`ReactLoop._emit_event(persist=True)` —— 一条 DB INSERT + 一条 WS 推送。
实测无涯窗口单轮产生 **26,723 条 thinking**(402 秒内共 27,905 条事件,
峰值 **224 条/秒**), 前端逐条 `setState` 打满渲染主线程 → 现象为
"内容一直不显示, 但轮次上限弹窗正常"(弹窗走 `persist=False`, 且出现在
迭代上限挂起、事件流停止的窗口)。

诊断报告: `docs/diagnosis-2026-09-30-thinking-event-storm.md`。

本模块做什么
------------
把逐 token 增量合并为**按「时间 or 长度」阈值**触发的事件块:

- 事件数由 O(token) 降为 O(时间) —— 默认 200ms/200 字符 → 约 -92% 以上;
- **不丢内容、不改顺序**: 块内按到达顺序拼接, 尾部由调用方强制 flush;
- flush 时整块落库 + 整块推送, 保留块级审计(DSH "model-visible means logged"),
  不做 `persist=False` 降级 —— 合流本身已把写入量降两个数量级;
- 首个 chunk **立即** flush(打字机首字延迟不增加), 之后按阈值合并。

可回退
------
`context.stream_coalesce.enabled=false` 时调用方绕过本模块, 恢复逐 chunk
行为(零回归路径, 供排障与对照实验)。
"""
from __future__ import annotations

import time
from typing import Awaitable, Callable

__all__ = ["StreamCoalescer", "DEFAULT_THINKING", "DEFAULT_DELTA"]

# 默认阈值(ms, 字符)。thinking 推理块可稍粗; delta 是正文打字机, 取更细。
DEFAULT_THINKING: dict[str, int] = {"interval_ms": 200, "min_chars": 200}
DEFAULT_DELTA: dict[str, int] = {"interval_ms": 80, "min_chars": 40}


class StreamCoalescer:
    """把高频流式增量合并为低频事件块。

    Args:
        emit: `async (text: str) -> None` —— 块级发送回调(落库 + 推送由调用方决定)。
        interval_ms: 时间阈值(ms)。距上次 flush 超过该值即 flush 一次。
        min_chars: 长度阈值(字符)。缓冲达到该长度即立即 flush(不被时间阈值拖住)。
        clock: 单调时钟注入点(便于测试, 默认 `time.monotonic`)。

    Notes:
        - 首个 chunk 无历史 flush 记录 → 立即 flush, 保证流式首字延迟不劣化。
        - `feed()` 与 `flush()` 均为协程; flush 内部 `await emit(...)` 串行执行,
          与原逐 chunk 路径相比 await 次数减少 1~2 个数量级, 反而降低阻塞。
        - 累计 0 字符时 `flush()` 为空操作(不产生空事件)。
    """

    __slots__ = (
        "_emit",
        "_interval",
        "_min_chars",
        "_clock",
        "_buf",
        "_buf_len",
        "_last_flush",
        "_flushes",
        "_max_buf_chars",
    )

    def __init__(
        self,
        emit: Callable[[str], Awaitable[None]],
        *,
        interval_ms: float = DEFAULT_THINKING["interval_ms"],
        min_chars: int = DEFAULT_THINKING["min_chars"],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._emit = emit
        self._interval = max(0.0, float(interval_ms) / 1000.0)
        self._min_chars = max(1, int(min_chars))
        self._clock = clock
        self._buf: list[str] = []
        self._buf_len = 0
        # None → 尚未 flush 过: 首个 chunk 立即发出(首字无损)。
        self._last_flush: float | None = None
        # 观测计数(供测试与诊断; 不参与控制流)
        self._flushes = 0
        self._max_buf_chars = 0

    # ── 主路径 ────────────────────────────────────────────────────────────

    async def feed(self, text: str) -> None:
        """投喂一个流式增量(空串直接忽略)。"""
        if not text:
            return
        self._buf.append(text)
        self._buf_len += len(text)
        if self._buf_len > self._max_buf_chars:
            self._max_buf_chars = self._buf_len
        if self._buf_len >= self._min_chars:
            await self.flush()
            return
        now = self._clock()
        if self._last_flush is None or (now - self._last_flush) >= self._interval:
            await self.flush()

    async def flush(self) -> None:
        """强制发出缓冲中的内容(尾部收口; 缓冲为空则空操作)。"""
        if not self._buf:
            return
        text = "".join(self._buf)
        self._buf.clear()
        self._buf_len = 0
        self._last_flush = self._clock()
        self._flushes += 1
        await self._emit(text)

    # ── 观测 ──────────────────────────────────────────────────────────────

    @property
    def pending_chars(self) -> int:
        """当前缓冲未发出的字符数(>0 表示有待 flush 的尾部)。"""
        return self._buf_len

    @property
    def flush_count(self) -> int:
        """累计 flush 次数(= 由本合流器产生的事件数)。"""
        return self._flushes

    @property
    def max_buffered_chars(self) -> int:
        """缓冲峰值字符数(诊断事件粒度用)。"""
        return self._max_buf_chars
