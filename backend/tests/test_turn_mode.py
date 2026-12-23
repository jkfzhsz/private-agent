"""2026-12-23 对话形态闸门 —— 判定规则 / 预算 / 模式块 / 事件负载(纯函数单测)。

设计: docs/next-phase-plan-2026-12-23-turn-mode.md §3 / §4。
"""
from __future__ import annotations

import json

import pytest

from private_agent.core import turn_mode as tm
from private_agent.core.turn_mode import (
    CHAT,
    DELIVER,
    LOOKUP,
    TurnModeDecision,
    decide_turn_mode,
    gate_rejection_message,
    has_attachment,
    load_prev_turn_mode,
    render_mode_block,
    resolve_budget,
    turn_mode_enabled,
)

# ── 规则预筛(P0 无分类器: 非显式/非承接/非寒暄 一律兜底 lookup+False) ──────────


@pytest.mark.parametrize(
    "text",
    [
        "今天周几",
        "解释一下久期",
        "查一下茅台今天股价",
        "帮我研究 AH 溢价为什么不收敛",
        "同步一下代码",
        "把这个删掉",
        "解释一下这份报告写了什么",
    ],
)
def test_plain_questions_fall_back_to_lookup_without_artifact(text: str):
    d = decide_turn_mode(text)
    assert d.mode == LOOKUP
    assert d.artifact_allowed is False
    assert d.source == "fallback_default"


@pytest.mark.parametrize(
    "text",
    [
        "把上面结论整理成报告",
        "导出后发我",
        "帮我写个脚本",
        "写一份总结",
        "好的，出一页总结",
        "生成一份 ppt 放到工作区",
    ],
)
def test_explicit_deliver_rule_enables_artifact(text: str):
    d = decide_turn_mode(text)
    assert d.mode == DELIVER
    assert d.artifact_allowed is True
    assert d.source == "rule_explicit"


def test_negation_forces_artifact_off_but_keeps_deliver_mode():
    d = decide_turn_mode("生成报告，但先别写文件")
    assert d.mode == DELIVER
    assert d.artifact_allowed is False
    assert d.source == "rule_explicit"


def test_negation_only_on_plain_question_keeps_no_artifact():
    d = decide_turn_mode("直接说，别写文件")
    assert d.artifact_allowed is False
    assert d.mode == LOOKUP


def test_negative_examples_do_not_trigger_deliver():
    for text in ("同步一下代码", "把这个删掉", "解释一下这份报告"):
        assert decide_turn_mode(text).source != "rule_explicit"


# ── 承接继承 / 寒暄 ──────────────────────────────────────────────────────────


def test_ack_inherits_previous_deliver_and_artifact():
    d = decide_turn_mode(
        "好的", prev_mode=DELIVER, prev_artifact_allowed=True
    )
    assert d.mode == DELIVER
    assert d.artifact_allowed is True
    assert d.source == "inherit"
    assert d.prev_mode == DELIVER


def test_ack_inherits_previous_chat_not_deliver():
    d = decide_turn_mode("继续", prev_mode=CHAT, prev_artifact_allowed=False)
    assert d.mode == CHAT
    assert d.artifact_allowed is False
    assert d.source == "inherit"


def test_ack_with_negation_inherits_mode_but_artifact_off():
    d = decide_turn_mode(
        "好的，别写文件", prev_mode=DELIVER, prev_artifact_allowed=True
    )
    # 归一化后 6 字("好的别写文件")不在 ACK 集合 → 不继承, 兜底 lookup
    assert d.artifact_allowed is False
    d2 = decide_turn_mode(
        "好的", prev_mode=DELIVER, prev_artifact_allowed=True
    )
    assert d2.artifact_allowed is True


def test_ack_without_previous_mode_does_not_inherit():
    d = decide_turn_mode("继续")
    assert d.source != "inherit"
    assert d.mode == LOOKUP
    assert d.artifact_allowed is False


def test_greeting_maps_to_chat_when_no_previous():
    for text in ("你好", "谢谢", "好的"):
        d = decide_turn_mode(text)
        assert d.mode == CHAT
        assert d.artifact_allowed is False
        assert d.source == "rule_greeting"


def test_long_ack_like_sentence_is_not_treated_as_ack():
    d = decide_turn_mode(
        "好的，请继续把剩下的那部分做完",
        prev_mode=DELIVER,
        prev_artifact_allowed=True,
    )
    assert d.source != "inherit"


# ── 豁免 / resume ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["room", "monitor"])
def test_exempt_session_kinds_default_to_deliver_with_artifact(kind: str):
    d = decide_turn_mode("随便问问", session_kind=kind)
    assert d.mode == DELIVER
    assert d.artifact_allowed is True
    assert d.source == "exempt"


def test_room_meta_exempts():
    d = decide_turn_mode("随便问问", has_room_meta=True)
    assert d.mode == DELIVER
    assert d.artifact_allowed is True
    assert d.source == "exempt"


def test_resume_reuses_recorded_turn_mode():
    d = decide_turn_mode(
        "",
        resume=True,
        resume_record_found=True,
        prev_mode=CHAT,
        prev_artifact_allowed=False,
    )
    assert d.mode == CHAT
    assert d.artifact_allowed is False
    assert d.source == "resume"


def test_resume_without_record_defaults_to_deliver():
    d = decide_turn_mode("", resume=True, resume_record_found=False)
    assert d.mode == DELIVER
    assert d.artifact_allowed is True
    assert d.source == "resume"


# ── 配置 / 预算 / 渲染 ───────────────────────────────────────────────────────


def test_budget_defaults_and_overrides():
    assert resolve_budget(None, CHAT) == 2
    assert resolve_budget(None, LOOKUP) == 4
    assert resolve_budget(None, DELIVER) == 8
    cfg = {"context": {"turn_mode": {"budgets": {"chat": 1, "lookup": 3}}}}
    assert resolve_budget(cfg, CHAT) == 1
    assert resolve_budget(cfg, LOOKUP) == 3
    assert resolve_budget(cfg, DELIVER) == 8
    bad = {"context": {"turn_mode": {"budgets": {"chat": "oops", "lookup": 0}}}}
    assert resolve_budget(bad, CHAT) == 2
    assert resolve_budget(bad, LOOKUP) == 4


def test_turn_mode_enabled_default_false_and_explicit_true():
    assert turn_mode_enabled(None) is False
    assert turn_mode_enabled({}) is False
    assert turn_mode_enabled({"context": {"turn_mode": {"enabled": True}}}) is True
    assert turn_mode_enabled({"context": {"turn_mode": {"enabled": False}}}) is False


def test_render_mode_block_has_four_variants():
    chat = render_mode_block(TurnModeDecision(mode=CHAT, artifact_allowed=False))
    lookup = render_mode_block(TurnModeDecision(mode=LOOKUP, artifact_allowed=False))
    deliver_no = render_mode_block(
        TurnModeDecision(mode=DELIVER, artifact_allowed=False)
    )
    deliver_yes = render_mode_block(
        TurnModeDecision(mode=DELIVER, artifact_allowed=True)
    )
    assert chat.startswith("[本轮形态：直答]") and "不创建任何文件" in chat
    assert lookup.startswith("[本轮形态：轻操作]") and "不创建文件/报告" in lookup
    assert deliver_no.startswith("[本轮形态：交付（不落盘）]")
    assert "file_write" in deliver_no
    assert deliver_yes.startswith("[本轮形态：交付（可落盘）]")


def test_gate_rejection_message_mentions_mode_and_escalation():
    msg = gate_rejection_message(LOOKUP)
    assert "轻操作" in msg
    assert "不创建文件产物" in msg
    assert "用户确认后本轮可转为交付" in msg
    assert "直答" in gate_rejection_message(CHAT)
    assert "未收到文件产出要求" in gate_rejection_message(DELIVER)


def test_has_attachment_markers():
    assert has_attachment("[用户粘贴图片: a.png]") is True
    assert has_attachment("[已上传文件: x.xlsx]") is True
    assert has_attachment("普通文本") is False


def test_decision_payload_shape():
    d = decide_turn_mode("好的", prev_mode=DELIVER, prev_artifact_allowed=True)
    p = d.payload(8)
    assert p["mode"] == DELIVER
    assert p["artifact_allowed"] is True
    assert p["source"] == "inherit"
    assert p["prev_mode"] == DELIVER
    assert p["budget"] == 8
    assert p["shadow"] is False
    # 可 JSON 序列化(insert_react_event 走 jsonb)
    json.dumps(p, ensure_ascii=False)


# ── load_prev_turn_mode(异步 DB 读, 用假 conn) ──────────────────────────────


class _FakeConn:
    def __init__(self, row=None, exc: Exception | None = None) -> None:
        self._row = row
        self._exc = exc
        self.queries: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql: str, *args):
        self.queries.append((sql, args))
        if self._exc is not None:
            raise self._exc
        return self._row


def test_load_prev_turn_mode_parses_jsonb_string():
    conn = _FakeConn(
        row={
            "payload": json.dumps(
                {"mode": DELIVER, "artifact_allowed": True}, ensure_ascii=False
            )
        }
    )
    mode, art, found = asyncio_run(load_prev_turn_mode(conn, 7))
    assert (mode, art, found) == (DELIVER, True, True)


def test_load_prev_turn_mode_accepts_dict_payload():
    conn = _FakeConn(row={"payload": {"mode": CHAT, "artifact_allowed": False}})
    assert asyncio_run(load_prev_turn_mode(conn, 7)) == (CHAT, False, True)


def test_load_prev_turn_mode_ignores_invalid_or_missing():
    assert asyncio_run(load_prev_turn_mode(_FakeConn(row=None), 7)) == (
        None,
        None,
        False,
    )
    bad = _FakeConn(row={"payload": json.dumps({"mode": "weird"})})
    assert asyncio_run(load_prev_turn_mode(bad, 7)) == (None, None, False)
    broken = _FakeConn(row={"payload": "not-json"})
    assert asyncio_run(load_prev_turn_mode(broken, 7)) == (None, None, False)


def test_load_prev_turn_mode_never_raises():
    conn = _FakeConn(exc=RuntimeError("db down"))
    assert asyncio_run(load_prev_turn_mode(conn, 7)) == (None, None, False)


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)
