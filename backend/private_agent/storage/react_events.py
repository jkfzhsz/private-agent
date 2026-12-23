"""蓝图 §2.13 react_events 入库。

B6.2:ReAct 事件流持久化到 react_events 表。
event_type 枚举:thinking / tool_call / tool_result / final / error / checkpoint。
"""
from __future__ import annotations

import json
from typing import Any

import asyncpg

# 蓝图 §2.13 event_type 合法值
_VALID_EVENT_TYPES = frozenset(
    {
        "thinking",
        "tool_call",
        "tool_result",
        "final",
        "error",
        "checkpoint",
        "sandbox_execution",
        "memory_extracted",
        "memory_evicted",  # §4.4 [MVP]: 记忆淘汰事件(蓝图要求单独记录)
        "compress",
        "token_usage",
        "injection_alert",
        "injection_blocked",
        "tool_error",
        # 流式输出增量(逐句/逐字返回, Phase 2 流式对话)
        "delta",
        # V2 P1: 工具权限确认(蓝图 §5.12)
        "tool_confirmation_required",
        "tool_confirmation_result",
        # 项目优化(opencode Doom Loop 借鉴): 工具调用死循环检测告警
        "tool_loop_detected",
        # V1.5 项-1(ADR-012 M4): 子代理可观测事件(stalled/kill/zombie/心跳
        # 故障, 具体类型见 payload.kind)
        "subagent",
        # 0.5.1 A-1(2026-08-15): 上下文注入审计 —— 凡进入模型视野的注入
        # (Stable Zone 记忆/KB、hook additionalContext、状态栏、system_capabilities)
        # 落 context_injected 事件, 实现 DSH "model-visible means logged"。
        "context_injected",
        # 2026-12-15 M4(spec §2.5): 被三条硬门拒收的记录留痕。
        # **有意持久化**（用于统计门一拒绝率 A2、发现"某族恒被拒"），
        # 与 turn_paused/iteration_limit_reached 这类瞬态事件性质不同，不可 persist=False。
        "gate_rejected",
        # 2026-12-23 对话形态闸门(P0): 每轮形态判定记录(继承/统计) +
        # 产物门拦截留痕(artifact_allowed=False 轮拒绝落盘工具)。
        "turn_mode",
        "turn_mode_gate_rejected",
    }
)


def sanitize_payload_json(payload: dict[str, Any]) -> str:
    """把事件 payload 序列化为 jsonb 文本, 并清洗 Postgres 不接受的 NUL。

    2026-09-30(D-1): Postgres 的 text/jsonb 不接受 `\\u0000`; 工具输出或
    模型文本一旦携带 NUL, 旧实现会抛 `UntranslatableCharacterError` 并让
    整轮 run_turn 失败(实测 09-30 11:09 一次)。

    `json.dumps(ensure_ascii=False)` 会把 NUL 序列化为 `\\u0000` **转义
    序列**, 因此此处替换的是转义序列字面量(而非 `\\x00` 字节) —— 丢弃 NUL,
    其余内容原样保留(该字符仅出现在二进制/畸形输出中, 无语义价值)。

    Args:
        payload: 事件负载 dict。

    Returns:
        jsonb 可直接接受的 JSON 文本(不含 NUL)。
    """
    return json.dumps(payload, ensure_ascii=False).replace("\\u0000", "")


async def insert_react_event(
    conn: asyncpg.Connection,
    *,
    session_id: int,
    turn: int,
    event_type: str,
    payload: dict[str, Any],
) -> int:
    """插入一条 react_event,返回自增 id(蓝图 §2.13)。

    Args:
        conn: Postgres 连接。
        session_id: 会话 ID(外键 sessions.id)。
        turn: 当前轮次。
        event_type: 事件类型(thinking/tool_call/tool_result/final/error/checkpoint)。
        payload: 事件负载(JSONB)。

    Returns:
        新插入记录的 id。

    Raises:
        ValueError: event_type 不在合法枚举中。
    """
    if event_type not in _VALID_EVENT_TYPES:
        raise ValueError(
            f"event_type='{event_type}' 不合法,合法值: {sorted(_VALID_EVENT_TYPES)}"
        )
    payload_json = sanitize_payload_json(payload)
    event_id = await conn.fetchval(
        """
        INSERT INTO react_events (session_id, turn, event_type, payload)
        VALUES ($1, $2, $3, $4::jsonb)
        RETURNING id
        """,
        session_id,
        turn,
        event_type,
        payload_json,
    )
    return event_id
