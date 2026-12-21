"""signature（TaskSignature）单元测试（M2，2026-12-15）。

覆盖 spec §1.1–§1.5：canonical_text / 指纹（A10）/ io_kind 代码推导 /
family 受控枚举（LLM 注入）/ 双生成时机。
"""
from __future__ import annotations

import asyncio

import pytest

from private_agent.skills import signature as sig
from private_agent.skills.signature import (
    FAMILIES,
    INPUT_KINDS,
    OUTPUT_KINDS,
    TaskSignature,
    build_signature,
    canonical_text,
    classify_family,
    clear_family_cache,
    coarse_vec,
    compute_fingerprint,
    infer_io_kind,
)


# ── canonical_text（§1.1）────────────────────────────────────────────────
def test_canonical_text_three_segments():
    assert canonical_text("doc_edit", "docx", "把报告改完") == "doc_edit | docx | 把报告改完"


# ── 指纹（§1.4 / A10）────────────────────────────────────────────────────
def test_fingerprint_order_independent():
    a = compute_fingerprint(["tool:builtin:file_read", "tool:builtin:code_execution"])
    b = compute_fingerprint(["code_execution", "file_read"])
    assert a == b is not None and len(a) == 8


def test_fingerprint_excludes_readonly_scout_tools():
    """只读侦查类（web_search 等）不进指纹：两类任务仅差搜什么，方法相同。"""
    with_web = compute_fingerprint(["tool:builtin:web_search", "tool:builtin:code_execution"])
    without = compute_fingerprint(["tool:builtin:code_execution"])
    assert with_web == without
    # 全是侦查类 → 无核心工具 → None
    assert compute_fingerprint(["web_search", "memory_search", "search_lessons", "system_capabilities"]) is None


def test_fingerprint_mcp_normalized_to_star():
    """A10：MCP server 改名/增删前后指纹不变。"""
    before = compute_fingerprint([
        "tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials",
        "tool:builtin:code_execution",
    ])
    after = compute_fingerprint([
        "tool:mcp:hexin-ifind-ds-quote/get_stock_financials",   # 换个 server 名
        "tool:builtin:code_execution",
    ])
    assert before == after
    # mcp__srv__tool 形态同样归一
    assert compute_fingerprint(["mcp__mempalace__mempalace_search"]) == compute_fingerprint(
        ["tool:mcp:other/xtool"])


def test_fingerprint_empty_and_illegal():
    assert compute_fingerprint([]) is None
    assert compute_fingerprint(None) is None
    # 非法 ref 忽略不抛
    assert compute_fingerprint(["not a ref !!", "tool:builtin:code_execution"]) == compute_fingerprint(
        ["code_execution"])


def test_fingerprint_differs_by_core_toolset():
    a = compute_fingerprint(["code_execution"])
    b = compute_fingerprint(["code_execution", "file_write"])
    assert a != b


# ── io_kind 推导（§1.3，纯代码）─────────────────────────────────────────
def test_io_kind_no_files():
    assert infer_io_kind([]) == ("text", "answer")
    assert infer_io_kind([{"name": "calculator", "args": {"expression": "1+1"}}]) == ("text", "answer")


def test_io_kind_read_pdf_write_docx():
    calls = [
        {"name": "file_read", "args": {"path": "D:/x/paper.pdf"}},
        {"name": "file_write", "args": {"path": "D:/x/out.docx"}},
    ]
    assert infer_io_kind(calls) == ("pdf", "docx")


@pytest.mark.parametrize("path,expect", [
    ("报告.docx", "docx"), ("a.xlsx", "xlsx"), ("b.pptx", "docx"),
    ("c.png", "image"), ("d.py", "code"), ("e.csv", "data"), ("f.md", "text"),
])
def test_io_kind_ext_mapping(path, expect):
    kind, _ = infer_io_kind([{"name": "file_read", "args": {"path": path}}])
    assert kind == expect


def test_io_kind_mixed_input():
    calls = [
        {"name": "file_read", "args": {"path": "a.pdf"}},
        {"name": "file_read", "args": {"path": "b.xlsx"}},
    ]
    assert infer_io_kind(calls)[0] == "mixed"


def test_io_kind_url_input():
    calls = [{"name": "http_request", "args": {"url": "https://example.com"}}]
    assert infer_io_kind(calls)[0] == "url"


def test_io_kind_output_priority():
    calls = [
        {"name": "file_write", "args": {"path": "a.md"}},
        {"name": "file_write", "args": {"path": "b.docx"}},
    ]
    assert infer_io_kind(calls)[1] == "docx"


def test_io_kind_args_as_json_string():
    calls = [{"name": "file_read", "args": '{"path": "D:\\\\x\\\\y.xlsx"}'}]
    assert infer_io_kind(calls)[0] == "xlsx"


# ── family 判定（LLM 受控枚举，§1.2）────────────────────────────────────
def test_classify_family_valid():
    clear_family_cache()

    async def fake(prompt):
        return '{"family": "doc_edit"}'

    fam = asyncio.run(classify_family("改一份报告", "正文", llm_call=fake))
    assert fam == "doc_edit"


def test_classify_family_out_of_enum_falls_to_other():
    clear_family_cache()

    async def fake(prompt):
        return '{"family": "consult_qa"}'   # 已删除的族（§1.2）

    assert asyncio.run(classify_family("闲聊", "随便聊聊", llm_call=fake)) == "other"


def test_classify_family_llm_error_falls_to_other():
    clear_family_cache()

    async def fake(prompt):
        raise RuntimeError("boom")

    assert asyncio.run(classify_family("任务", "正文", llm_call=fake)) == "other"


def test_classify_family_cached():
    clear_family_cache()
    calls = {"n": 0}

    async def fake(prompt):
        calls["n"] += 1
        return '{"family": "data_derive"}'

    async def run():
        return [await classify_family("算一下持仓盈亏", "正文", llm_call=fake) for _ in range(3)]

    out = asyncio.run(run())
    assert out == ["data_derive"] * 3
    assert calls["n"] == 1


def test_classify_family_prompt_contains_all_families():
    for f in FAMILIES:
        assert f in sig._FAMILY_PROMPT


def test_classify_family_empty_inputs():
    clear_family_cache()
    assert asyncio.run(classify_family("", "")) == "other"


# ── build_signature 组装 ─────────────────────────────────────────────────
def test_build_signature_composes_fields():
    async def embed(s):
        return [0.1] * 1024

    ts = asyncio.run(build_signature(
        family="doc_edit", scene="office", task_summary="改报告",
        tool_refs=["file_read", "file_write"],
        tool_calls=[{"name": "file_read", "args": {"path": "a.docx"}}],
        embed_fn=embed, vec_model="BAAI/bge-small-zh-v1.5",
        family_already=True,
    ))
    assert ts.family == "doc_edit" and ts.scene == "office"
    assert ts.input_kind == "docx"
    assert ts.tool_fingerprint and len(ts.tool_fingerprint) == 8
    assert len(ts.vec) == 1024 and ts.vec_model == "BAAI/bge-small-zh-v1.5"


def test_build_signature_bad_scene_raises():
    with pytest.raises(ValueError):
        asyncio.run(build_signature(
            family="doc_edit", scene="nope", task_summary="x", family_already=True))


def test_build_signature_illegal_family_falls_to_other():
    ts = asyncio.run(build_signature(
        family="consult_qa", scene="office", task_summary="x", family_already=True))
    assert ts.family == "other"


def test_build_signature_canonical_used_for_vec():
    seen = {}

    async def embed(s):
        seen["text"] = s
        return [0.0] * 1024

    ts = asyncio.run(build_signature(
        family="doc_edit", scene="office", task_summary="改报告",
        tool_calls=[{"name": "file_write", "args": {"path": "out.docx"}}],
        embed_fn=embed, family_already=True,
    ))
    assert seen["text"] == "doc_edit | docx | 改报告"
    assert ts.output_kind == "docx"


def test_signature_frozen():
    ts = TaskSignature(family="doc_edit", scene="office", input_kind="text",
                       output_kind="answer", tool_fingerprint=None)
    with pytest.raises(Exception):
        ts.family = "x"  # type: ignore[misc]


# ── 双生成时机（§1.5）───────────────────────────────────────────────────
def test_coarse_vec_uses_user_message_not_canonical():
    seen = {}

    async def embed(s):
        seen["text"] = s
        return [0.2] * 1024

    v = asyncio.run(coarse_vec("帮我把这份报告改一下", embed))
    assert seen["text"] == "帮我把这份报告改一下"      # 宽召回：原文，不拼 canonical
    assert len(v) == 1024


# ── 枚举完整性 ───────────────────────────────────────────────────────────
def test_enums_match_spec():
    assert len(FAMILIES) == 12 and "other" in FAMILIES and "academic_coach" in FAMILIES
    assert "consult_qa" not in FAMILIES           # 已删除，不得回流
    assert set(INPUT_KINDS) == {"text", "docx", "xlsx", "pdf", "image", "url", "code", "data", "mixed"}
    assert set(OUTPUT_KINDS) == {"docx", "xlsx", "pptx", "code", "report_text", "answer", "none"}


def test_family_prompt_info_collect_file_excerpt_rule():
    """2026-12-15: 词表补规则 ——「读文件/摘录后直接回答」归 info_collect。

    背景：同任务 298 判 other / 301 判 data_derive 摇摆 → A6 告警；
    规则：读文件取前几行、摘录要点直接回复、查资料转述 → info_collect（不要求落库归档）。
    """
    from private_agent.skills import signature as sig

    assert "读文件/摘录后直接回答也归此族" in sig._FAMILY_PROMPT
    assert "摘录" in sig._FAMILY_SKELETONS["info_collect"]
    # 枚举未变（仍 12 族，受控）
    assert sig.FAMILIES[-1] == "other" and len(sig.FAMILIES) == 12
