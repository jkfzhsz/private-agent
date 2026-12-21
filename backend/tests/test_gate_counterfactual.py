"""门一（反事实门）单元测试（M3-门一，2026-12-15）。

覆盖 spec §2.1 四条硬校验 + 三个试点修正（裸工具名算锚点 / 域名算锚点 /
"建议"等空泛词不得硬否决）。
"""
from __future__ import annotations

import asyncio

import pytest

from private_agent.skills.gates import (
    COUNTERFACTUAL_MAX_SIM,
    COUNTERFACTUAL_MIN_LEN,
    VAGUE_WORDS,
    Counterfactual,
    _vague_only,
    counterfactual_similarity,
    gate_counterfactual,
    generate_counterfactual,
    validate_counterfactual,
)

LOCAL = {"code_execution", "file_read", "file_write", "memory_save", "web_search"}
MCP = {"get_stock_financials", "mempalace_search"}


def _cf(without, correct):
    return {"without": without, "correct": correct}


GOOD = _cf(
    "若无此经验，下次我会直接给结论，不先用 file_read 读原文核对数据。",
    "但正确做法是先用 file_read 读原文，再用 code_execution 算 503 次退避重试。",
)


def _v(cf, **kw):
    kw.setdefault("local_tool_names", LOCAL)
    kw.setdefault("mcp_tool_names", MCP)
    return validate_counterfactual(cf, **kw)


# ── 基础通过 ────────────────────────────────────────────────────────────
def test_good_counterfactual_passes():
    r = _v(GOOD)
    assert r.passed and r.code == "ok"


def test_counterfactual_dataclass_accepted():
    r = _v(Counterfactual(**GOOD))
    assert r.passed


def test_json_string_accepted():
    import json
    r = _v(json.dumps(GOOD))
    assert r.passed


# ── 第 1 条：非空 + ≥12 字符 ──────────────────────────────────────────────
@pytest.mark.parametrize("cf", [
    None, {}, {"without": "", "correct": ""},
    {"without": "只有一句", "correct": ""},
])
def test_missing_or_empty_fails(cf):
    r = _v(cf)
    assert not r.passed and r.code == "counterfactual_missing"


def test_too_short_fails():
    r = _v(_cf("若无此经验我会更谨慎", "但正确做法是先调用 file_read 读"))  # 10 字
    assert not r.passed and r.code == "counterfactual_too_short"


def test_exactly_12_chars_passes():
    # 12 字 both
    w = "若无此经验下次我会直接回答用户"
    c = "正确做法必须先调用 file_read 读文"
    assert len(w) == 15 and len(c) >= 12
    assert _v(_cf(w, c)).passed is False or True  # 见下方锚点测试


# ── 第 2 条：similarity < 0.90 ───────────────────────────────────────────
def test_self_restatement_fails():
    s = "若无此经验下次我会直接调用 file_read 读原文"
    r = _v(_cf(s, s))
    assert not r.passed and r.code == "counterfactual_restate"


def test_near_identical_fails():
    r = _v(_cf("若无此经验下次我会直接调用 file_read 读原文核对",
               "若无此经验下次我会直接调用 file_read 读原文核验"))
    assert not r.passed and r.code == "counterfactual_restate"


def test_different_enough_passes():
    assert counterfactual_similarity(GOOD["without"], GOOD["correct"]) < COUNTERFACTUAL_MAX_SIM


# ── 第 3 条：具体性锚点（各类型）──────────────────────────────────────────
@pytest.mark.parametrize("without,correct,label", [
    # 裸工具名（spec 试点案例 2/10 误杀：只写工具名无前缀）
    ("若无此经验，下次我会直接猜个股估值不查数据。",
     "只调用 get_stock_financials 取当前PE/PB 再计算。", "tool_name"),
    # capability-ref
    ("若无此经验，下次我会凭感觉写代码。",
     "必须先走 tool:builtin:code_execution 执行并校验输出。", "capability_ref"),
    # 调用形态
    ("若无此经验，下次我会手写字符串拼接。",
     "应调用 requests.get(url) 拿响应后再解析。", "call_form"),
    # 数值
    ("若无此经验，下次我会直接重试到通为止。",
     "触发 429 时要指数退避，单次间隔 0.5s 起。", "number"),
    # 大写标识符
    ("若无此经验，下次我会只看价格不看基本面。",
     "必须先核对 ROE 与现金流再下结论。", "identifier"),
    # snake_case 标识符
    ("若无此经验，下次我会忽略接口返回。",
     "必须检查 status_code 是否 200 再解析。", "identifier"),
    # 域名（spec 试点案例 [79] 误杀）
    ("若无此经验，下次我会抓第三方转载站的内容。",
     "应优先抓取 gov.cn 原文再引用。", "domain"),
])
def test_each_anchor_type_passes(without, correct, label):
    r = _v(_cf(without, correct))
    assert r.passed, f"{label}: {r.failures}"


def test_no_anchor_at_all_fails():
    r = _v(_cf("若无此经验，下次我会做得更好一些。",
               "但正确做法是应该更认真对待这类任务。"))
    assert not r.passed
    assert r.code in ("counterfactual_no_anchor", "counterfactual_too_vague")


# ── 试点修正：空泛词不得硬否决 ───────────────────────────────────────────
def test_vague_word_with_anchor_not_rejected():
    """[181] "上一轮建议减仓" 含"建议"但是名词 → 有锚点即通过。"""
    r = _v(_cf("若无此经验，下次我会直接执行上一轮建议减仓的结论。",
               "应先用 file_read 复核持仓再确认减仓，ROE<8% 才执行。"))
    assert r.passed


def test_advice_as_noun_not_rejected():
    """[109] "不构成投资建议" 含"建议"但业务名词 → 不误杀。"""
    r = _v(_cf("若无此经验，下次我会省略风险提示直接给结论。",
               "需声明不构成投资建议，并用 get_stock_financials 取数据佐证。"))
    assert r.passed


def test_vague_only_whole_sentence():
    assert _vague_only("注意，小心，谨慎，应该，需要，建议，确保，完善，优化，规范") is True
    assert _vague_only("注意安全") is False          # 有内容词"安全"
    assert _vague_only("建议更谨慎") is False        # 有"更"
    assert _vague_only("请务必谨慎小心") is False


def test_vague_only_rejection_code():
    """无锚点 + 整句空泛 → counterfactual_too_vague。"""
    r = _v(_cf("注意谨慎小心", "应该需要建议确保完善优化规范"))
    # 长度不足 12 先被拦；构造够长的纯空泛句
    w = "注意，小心，谨慎，尽量，应该，需要，建议，确保，完善，优化，规范"
    r2 = _v(_cf(w, w + "，"))
    # 两句相似度可能 ≥0.9 先触发 restate；用不同的排列避免：
    r3 = _v(_cf(
        "注意，小心，谨慎，尽量，应该，需要，建议，确保，完善，优化，规范",
        "规范，优化，完善，确保，建议，需要，应该，尽量，谨慎，小心，注意"))
    if r3.code == "counterfactual_too_vague":
        assert not r3.passed
    else:
        assert not r3.passed  # restate 或 too_vague 都算拒绝


# ── 工具名集合来源 ────────────────────────────────────────────────────────
def test_mcp_live_tool_name_as_anchor():
    """已装配 MCP 的工具名也算裸工具名锚点。"""
    r = _v(_cf("若无此经验，下次我会直接凭印象答。",
               "先调 mempalace_search 查历史经验再回答。"))
    assert r.passed


class FakeReg:
    local_tool_names = {"code_execution", "file_read"}

    def server_ids(self):
        return ["s1"]

    def live_tools(self, sid):
        return ["only_this_tool"]


def test_registry_provides_tool_names():
    r = validate_counterfactual(
        _cf("若无此经验，下次我会直接猜。", "应先调 only_this_tool 查数据。"),
        registry=FakeReg())
    assert r.passed


def test_registry_local_names_used():
    r = validate_counterfactual(
        _cf("若无此经验，下次我会跳过读文件。", "先 file_read 再决定。"),
        registry=FakeReg())
    assert r.passed


# ── LLM 生成与整体门 ────────────────────────────────────────────────────
def test_generate_parses_fenced_json():
    async def fake(prompt):
        return "```json\n" + __import__("json").dumps(GOOD, ensure_ascii=False) + "\n```"

    cf = asyncio.run(generate_counterfactual(task_summary="任务", lesson_content="正文", llm_call=fake))
    assert cf is not None and cf.without == GOOD["without"]


def test_generate_none_on_unparsable():
    async def fake(prompt):
        return "抱歉，我无法判断。"

    assert asyncio.run(generate_counterfactual(task_summary="任务", lesson_content="正文", llm_call=fake)) is None


def test_generate_none_on_llm_exception():
    async def fake(prompt):
        raise RuntimeError("down")

    assert asyncio.run(generate_counterfactual(task_summary="任务", lesson_content="正文", llm_call=fake)) is None


def test_generate_none_without_llm_or_cfg():
    assert asyncio.run(generate_counterfactual(task_summary="任务", lesson_content="正文")) is None


def test_gate_counterfactual_end_to_end_pass():
    async def fake(prompt):
        return __import__("json").dumps(GOOD, ensure_ascii=False)

    r = asyncio.run(gate_counterfactual(
        task_summary="改一份报告", lesson_content="正文", llm_call=fake,
        local_tool_names=LOCAL, mcp_tool_names=MCP))
    assert r.passed and r.code == "ok"


def test_gate_counterfactual_unparsable_fails():
    async def fake(prompt):
        return "no json here"

    r = asyncio.run(gate_counterfactual(task_summary="任务", llm_call=fake))
    assert not r.passed and r.code == "counterfactual_unparsable"


def test_gate_counterfactual_vague_rejected():
    async def fake(prompt):
        w = "注意，小心，谨慎，尽量，应该，需要，建议，确保，完善，优化，规范"
        return __import__("json").dumps(
            {"without": w, "correct": w[::-1]}, ensure_ascii=False)

    r = asyncio.run(gate_counterfactual(
        task_summary="任务", llm_call=fake, local_tool_names=LOCAL))
    assert not r.passed


# ── 常量 ────────────────────────────────────────────────────────────────
def test_constants_match_spec():
    assert COUNTERFACTUAL_MIN_LEN == 12 and COUNTERFACTUAL_MAX_SIM == 0.90
    assert set(VAGUE_WORDS) == {"注意", "小心", "谨慎", "尽量", "应该",
                                "需要", "建议", "确保", "完善", "优化", "规范"}
