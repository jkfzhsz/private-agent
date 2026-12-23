"""2026-12-23 对话形态闸门 (Turn Mode Gate)。

设计: docs/next-phase-plan-2026-12-23-turn-mode.md

- 三态: chat(直答) / lookup(轻操作) / deliver(交付) —— 只控迭代预算与输出形态提示。
- 独立布尔位 artifact_allowed: 是否允许写入工作区产物, 默认 False。
- 红线: 不隐藏任何工具(2026-11-01 教训: 隐藏工具 → 静默降级)。
- 判定纯函数 + DB 读 prev(继承状态), 失败绝不阻断会话。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

CHAT = "chat"
LOOKUP = "lookup"
DELIVER = "deliver"
TURN_MODES = (CHAT, LOOKUP, DELIVER)

DEFAULT_BUDGETS: dict[str, int] = {CHAT: 2, LOOKUP: 4, DELIVER: 8}

# 产物门工具集合: artifact_allowed=False 的轮次直接拒绝执行(回传 guidance)。
# 不改变工具可见性 —— 工具 schema 照常注入, 只是落盘类被门控拦下。
ARTIFACT_TOOLS = frozenset({"file_write", "render_preview", "ws_write", "ws_rm"})

# 豁免会话类型: 会议室(room) / 无涯开发(monitor) —— 产物是正常输出。
EXEMPT_SESSION_KINDS = frozenset({"room", "monitor"})

# ── 规则词表(收紧别名, 防误命中; 由单测锁死) ────────────────────────────────

# 否定表达: 只强制关闭产物位, 不终止模式判定。
_NEGATION_RE = re.compile(
    r"(直接说|直说|直接回答|直接给结论|"
    r"别写文件|不要写文件|不用写文件|别生成文件|不要生成文件|不用生成|"
    r"不用落盘|别落盘|不要落盘|别出报告|不要出报告|不用出报告|"
    r"口头说|口述就行|别保存|不要保存)",
    re.IGNORECASE,
)

# 显式交付: 交付动词 + 文件名词(或独立强动词 导出/落盘/export)。
_DELIVER_RE = re.compile(
    r"(导出|保存(?:到|为|成)|写入到|写到|写成|生成|整理成|输出(?:为|成)|"
    r"转成|转换为|做成|产出一份|出一份|出一页|做一份|写[一份个篇])"
    r".{0,12}?"
    r"(报告|文档|文件|表格|工作表|ppt|word|excel|html|pdf|csv|markdown|md|"
    r"docx|xlsx|pptx|图表|图片|示意图|流程图|清单|脚本|一页纸|总结|代码文件)",
    re.IGNORECASE,
)
# 独立强动词: 命中即视为交付请求("导出后发我" / "落盘" / "export ...")
_DELIVER_STANDALONE_RE = re.compile(
    r"(导出|落盘|export\b|save\s+as\b)",
    re.IGNORECASE,
)

# 承接确认/继续集合(整句 ≤8 字, 去标点后整体匹配) —— 有 prev 时继承上一轮形态。
_ACK_SET = frozenset(
    {
        "好的", "好", "好的好的", "可以", "行", "行吧", "继续", "开始",
        "现在跑", "现在做", "现在执行", "动手", "跑吧", "做吧", "来吧",
        "嗯", "嗯嗯", "确认", "没问题", "就这样", "接着来", "往下",
        "下一步", "继续吧", "好呀", "好啊", "收到", "明白", "继续做",
    }
)

# 纯寒暄/应答集合(整句 ≤12 字) —— 无 prev 时判 chat。
_GREETING_SET = frozenset(
    {
        "你好", "您好", "在吗", "在不在", "嗨", "hi", "hello", "hey",
        "谢谢", "多谢", "谢了", "辛苦了", "早上好", "早安", "晚安",
        "收到", "明白", "嗯", "好", "好的", "知道了",
    }
)

_PUNCT_RE = re.compile(r"[\s，。.!！?？~～…、,;；:：\"'“”‘’()（）\[\]【】]+")


@dataclass(frozen=True)
class TurnModeDecision:
    """单轮形态判定结果(不可变)。"""

    mode: str = LOOKUP
    artifact_allowed: bool = False
    source: str = "fallback_default"
    prev_mode: str | None = None
    prev_artifact_allowed: bool | None = None

    def payload(self, budget: int) -> dict[str, Any]:
        """turn_mode 事件负载(字段固定, 便于 SQL 统计)。"""
        return {
            "mode": self.mode,
            "artifact_allowed": bool(self.artifact_allowed),
            "source": self.source,
            "prev_mode": self.prev_mode,
            "prev_artifact_allowed": self.prev_artifact_allowed,
            "confidence": None,
            "reason": "",
            "classifier_ms": 0,
            "shadow": False,
            "budget": int(budget),
        }


def _normalize(text: str) -> str:
    return _PUNCT_RE.sub("", (text or "").strip())


def _is_ack(text: str) -> bool:
    s = _normalize(text)
    return 0 < len(s) <= 8 and s in _ACK_SET


def _is_greeting(text: str) -> bool:
    s = _normalize(text)
    return 0 < len(s) <= 12 and s.lower() in _GREETING_SET


def has_attachment(content: str) -> bool:
    """附件标记(与 react_loop._messages_contain_image 同款文本判据)。"""
    text = content or ""
    return "[用户粘贴图片:" in text or "[已上传文件:" in text


def decide_turn_mode(
    content: str,
    *,
    session_kind: str | None = None,
    has_room_meta: bool = False,
    prev_mode: str | None = None,
    prev_artifact_allowed: bool | None = None,
    resume: bool = False,
    resume_record_found: bool = False,
) -> TurnModeDecision:
    """P0 确定性判定(纯函数)。

    顺序(先命中先定): 豁免 → resume → 否定(仅关产物位) → 显式交付 →
    承接继承 → 寒暄 → 兜底 lookup/False。

    P0 no classifier: 歧义一律兜底 lookup(工具可用、不落盘)。
    """
    text = content or ""
    prev_valid = prev_mode in TURN_MODES and prev_artifact_allowed is not None
    prev_kw = {
        "prev_mode": prev_mode if prev_mode in TURN_MODES else None,
        "prev_artifact_allowed": (
            bool(prev_artifact_allowed)
            if prev_artifact_allowed is not None
            else None
        ),
    }

    # 1. 豁免会话(会议室 / 无涯开发)
    if session_kind in EXEMPT_SESSION_KINDS or has_room_meta:
        return TurnModeDecision(
            mode=DELIVER, artifact_allowed=True, source="exempt", **prev_kw
        )

    # 2. 断点恢复: 复用中断轮判定; 无记录按任务处理
    if resume:
        if resume_record_found and prev_valid:
            return TurnModeDecision(
                mode=prev_mode,
                artifact_allowed=bool(prev_artifact_allowed),
                source="resume",
                **prev_kw,
            )
        return TurnModeDecision(
            mode=DELIVER, artifact_allowed=True, source="resume", **prev_kw
        )

    # 3. 否定表达: 仅强制关闭产物位, 模式继续判定
    negated = bool(_NEGATION_RE.search(text))

    # 4. 显式交付
    if _DELIVER_STANDALONE_RE.search(text) or _DELIVER_RE.search(text):
        return TurnModeDecision(
            mode=DELIVER,
            artifact_allowed=False if negated else True,
            source="rule_explicit",
            **prev_kw,
        )

    # 5. 承接继承(先于寒暄: "好的" 在有任务的会话里是继续)
    if prev_valid and _is_ack(text):
        return TurnModeDecision(
            mode=prev_mode,
            artifact_allowed=False if negated else bool(prev_artifact_allowed),
            source="inherit",
            **prev_kw,
        )

    # 6. 寒暄
    if _is_greeting(text):
        return TurnModeDecision(
            mode=CHAT, artifact_allowed=False, source="rule_greeting", **prev_kw
        )

    # 7. 兜底: 工具可用、不落盘
    return TurnModeDecision(
        mode=LOOKUP, artifact_allowed=False, source="fallback_default", **prev_kw
    )


def resolve_budget(cfg: dict[str, Any] | None, mode: str) -> int:
    """按配置取模式预算(缺省用 DEFAULT_BUDGETS; 非法值回退默认)。"""
    default = DEFAULT_BUDGETS.get(mode, DEFAULT_BUDGETS[LOOKUP])
    try:
        tm = ((cfg or {}).get("context") or {}).get("turn_mode") or {}
        budgets = tm.get("budgets") or {}
        raw = budgets.get(mode, default)
        val = int(raw)
        return val if val >= 1 else default
    except Exception:  # noqa: BLE001
        return default


def render_mode_block(decision: TurnModeDecision) -> str:
    """每轮模式块(瞬时注入 messages 末尾, 不改 system prompt)。"""
    mode = decision.mode
    if mode == CHAT:
        return (
            "[本轮形态：直答]\n"
            "本轮按简单对话处理：直接作答，不创建任何文件/报告/产物，"
            "不展开多步研究；工具仅在某一步确有必要时使用。不套报告模板，"
            "尽量控制在 300 字内。如判断用户实际需要完整交付，先给结论，"
            "再用一句提问确认是否需要产出文件。"
        )
    if mode == LOOKUP:
        return (
            "[本轮形态：轻操作]\n"
            "本轮为单点查询/操作：可用工具，但只做得到结果所必需的步骤；"
            "结果与必要证据直接写在回复中，不创建文件/报告。"
            "若确需落盘，先向用户说明并等待确认。"
        )
    if decision.artifact_allowed:
        return (
            "[本轮形态：交付（可落盘）]\n"
            "按完整任务执行；确有产出物时在收尾一次性给出绝对路径与关键规格"
            "（基础规范中的「收尾四要素」仅在有产出物时适用）。"
        )
    return (
        "[本轮形态：交付（不落盘）]\n"
        "本轮允许多步处理与工具调用；但用户未要求文件产出——结论直接写在回复中，"
        "不要调用 file_write / render_preview / ws_write / ws_rm。"
        "确需文件时先询问用户。"
    )


def gate_rejection_message(mode: str) -> str:
    """产物门拒绝时回传给模型的 guidance。"""
    if mode == CHAT:
        lead = "本轮为直答形态，不创建文件产物。"
    elif mode == LOOKUP:
        lead = "本轮为轻操作形态，不创建文件产物。"
    else:
        lead = "本轮未收到文件产出要求，不创建文件产物。"
    return (
        lead
        + "请直接在对话中给出结果。若确需产出文件，请在回复中说明需要生成什么文件，"
        "并只给出一个明确选项等用户确认；用户确认后本轮可转为交付。"
    )


def _parse_payload(raw: Any) -> dict[str, Any]:
    """asyncpg JSONB 可能返回 str 或 dict, 统一成 dict。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            obj = json.loads(raw)
        except Exception:  # noqa: BLE001
            return {}
        return obj if isinstance(obj, dict) else {}
    return {}


async def load_prev_turn_mode(
    conn: Any,
    session_id: int,
    *,
    resume_turn: int | None = None,
) -> tuple[str | None, bool | None, bool]:
    """读本会话最近一条 turn_mode 事件(不存内存, 重启不丢)。

    Returns:
        (prev_mode, prev_artifact_allowed, record_found)
        任意查询/解析失败 → (None, None, False), 不阻断会话。
    """
    if conn is None:
        return None, None, False
    try:
        if resume_turn is not None:
            row = await conn.fetchrow(
                "SELECT payload FROM react_events "
                "WHERE session_id=$1 AND turn=$2 AND event_type='turn_mode' "
                "ORDER BY id DESC LIMIT 1",
                session_id,
                int(resume_turn),
            )
        else:
            row = await conn.fetchrow(
                "SELECT payload FROM react_events "
                "WHERE session_id=$1 AND event_type='turn_mode' "
                "ORDER BY id DESC LIMIT 1",
                session_id,
            )
        if row is None:
            return None, None, False
        payload = _parse_payload(row["payload"])
        mode = payload.get("mode")
        if mode not in TURN_MODES:
            return None, None, False
        art = payload.get("artifact_allowed")
        return mode, bool(art), True
    except Exception:  # noqa: BLE001
        return None, None, False


def turn_mode_enabled(cfg: dict[str, Any] | None) -> bool:
    """配置开关(代码默认 False 保守; config.yaml 显式 true)。"""
    try:
        tm = ((cfg or {}).get("context") or {}).get("turn_mode") or {}
        return bool(tm.get("enabled", False))
    except Exception:  # noqa: BLE001
        return False
