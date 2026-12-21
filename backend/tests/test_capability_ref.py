"""capability_ref 单元测试（M1，2026-12-15）。

覆盖 spec §1.6.2 命名空间与 §1.4 指纹归一（A10）。
"""
from __future__ import annotations

import pytest

from private_agent.core.capability_ref import (
    CapabilityRef,
    CapabilityRefError,
    normalize_for_fingerprint,
    parse_ref,
)


# ── 合法形态 ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,kind", [
    ("tool:builtin:code_execution", "builtin"),
    ("tool:builtin:file_read", "builtin"),
    ("tool:mcp:mempalace/mempalace_search", "mcp"),
    ("tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials", "mcp"),
    ("tool:mcp:qcc/search_company", "mcp"),
    ("skill:docx", "skill"),
    ("lesson:317", "lesson"),
])
def test_parse_valid(text, kind):
    ref = parse_ref(text)
    assert ref.kind == kind
    assert ref.raw == text  # 往返一致


def test_parse_strips_whitespace():
    assert parse_ref("  tool:builtin:web_search  ").raw == "tool:builtin:web_search"


def test_mcp_keeps_server_with_hyphen():
    ref = parse_ref("tool:mcp:hexin-ifind-ds-news-mcp/search_news")
    assert ref.server == "hexin-ifind-ds-news-mcp"
    assert ref.tool == "search_news"


# ── 非法形态（错误码是契约，供上层分类统计）─────────────────────────────
@pytest.mark.parametrize("bad,code", [
    ("", "empty"),
    ("   ", "empty"),
    ("code_execution", "bare_name"),
    ("file_read", "bare_name"),
    ("tool:builtin:Code-Execution", "bad_builtin_name"),
    ("tool:builtin:123", "bad_builtin_name"),
    ("tool:builtin:", "bad_builtin_name"),
    ("tool:mcp:mempalace", "bad_mcp_ref"),
    ("tool:mcp:mempalace/a/b", "bad_mcp_ref"),
    ("tool:mcp:/mempalace_search", "bad_server_id"),
    ("tool:mcp:mempalace/", "bad_mcp_tool"),
    ("skill:", "bad_skill_name"),
    ("lesson:0", "bad_lesson_id"),
    ("lesson:abc", "bad_lesson_id"),
    ("weird:x", "unknown_namespace"),
])
def test_parse_invalid(bad, code):
    with pytest.raises(CapabilityRefError) as ei:
        parse_ref(bad)
    assert ei.value.code == code


@pytest.mark.parametrize("text", [
    "tool:mcp:mempalace/*",
    "tool:mcp:*/mempalace_search",
    "tool:mcp:*",
    "skill:*",
])
def test_wildcard_forbidden_everywhere(text):
    """§1.6.2：ref 必须指向确定目标，通配只存在于 skill_binding 装配声明。"""
    with pytest.raises(CapabilityRefError) as ei:
        parse_ref(text)
    assert ei.value.code == "wildcard_forbidden"


# ── 指纹归一（§1.4 / A10）────────────────────────────────────────────────
def test_fingerprint_normalize_mcp_is_star():
    a = parse_ref("tool:mcp:mempalace/mempalace_search")
    b = parse_ref("tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials")
    assert a.normalize_for_fingerprint() == "tool:mcp:*"
    assert b.normalize_for_fingerprint() == "tool:mcp:*"
    # 不同 server/tool 归一为同一值 —— server 改名/增删不影响任务指纹
    assert a.normalize_for_fingerprint() == b.normalize_for_fingerprint()


@pytest.mark.parametrize("text", [
    "tool:builtin:code_execution",
    "skill:docx",
    "lesson:317",
])
def test_fingerprint_normalize_others_keep_raw(text):
    assert normalize_for_fingerprint(text) == text


def test_normalize_function_accepts_ref_or_text():
    ref = parse_ref("tool:mcp:mempalace/mempalace_search")
    assert normalize_for_fingerprint(ref) == "tool:mcp:*"
    assert normalize_for_fingerprint(ref.raw) == "tool:mcp:*"


# ── 便捷构造与不可变性 ────────────────────────────────────────────────────
def test_factory_helpers():
    assert CapabilityRef.builtin("file_read").raw == "tool:builtin:file_read"
    assert CapabilityRef.mcp("mempalace", "mempalace_search").raw == (
        "tool:mcp:mempalace/mempalace_search")
    assert CapabilityRef.skill("docx").raw == "skill:docx"
    assert CapabilityRef.lesson(317).raw == "lesson:317"


def test_ref_hashable_and_frozen():
    a = parse_ref("tool:builtin:file_read")
    b = parse_ref("tool:builtin:file_read")
    assert a == b and hash(a) == hash(b)
    assert {a: 1}[b] == 1
    with pytest.raises(Exception):
        a.name = "x"  # type: ignore[misc]
