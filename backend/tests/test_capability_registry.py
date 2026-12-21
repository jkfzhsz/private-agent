"""capability_registry 单元测试（M1，2026-12-15）。

覆盖 spec §1.6.3 两级解析（写入宽松 / 使用严格）、A3（拦幻觉内置名）、
A7（未装配 MCP 仍可写入）、A10（server 增删指纹不变）。
"""
from __future__ import annotations

import hashlib

import pytest

from private_agent.core.capability_ref import parse_ref
from private_agent.core.capability_registry import (
    CapabilityRegistry,
    collect_local_tool_names,
)


def _cfg(servers):
    return {"tools": {"mcp": {"servers": servers}}}


def _reg(cfg, **kw):
    kw.setdefault("local_tool_names", {"code_execution", "file_read", "web_search"})
    return CapabilityRegistry(cfg, **kw)


# ── 本地名单 ──────────────────────────────────────────────────────────────
def test_collect_local_names_includes_dynamic():
    names = collect_local_tool_names()
    # 模块级扫描得到的
    assert "code_execution" in names and "git_commit" in names
    # 函数内动态构造的 4 个（模块级扫描不到，必须补齐）
    for n in ("delegate_subtask", "mission_create", "mission_status", "mission_control"):
        assert n in names, n
    assert len(names) >= 40


# ── 内置：A3 拦幻觉工具 ──────────────────────────────────────────────────
def test_builtin_resolved():
    reg = _reg(_cfg([]))
    r = reg.resolve(parse_ref("tool:builtin:code_execution"))
    assert r.ok and r.code == "resolved" and r.write_allowed


def test_builtin_unknown_rejected_for_write():
    """A3：不存在的内置工具 → 写入侧必须拒绝（write_allowed=False）。"""
    reg = _reg(_cfg([]))
    r = reg.resolve(parse_ref("tool:builtin:no_such_tool"))
    assert not r.ok
    assert r.code == "builtin_unknown"
    assert r.write_allowed is False
    assert "no_such_tool" in r.detail


# ── MCP：写入宽松（A7）──────────────────────────────────────────────────
def test_mcp_unconfigured_write_allowed_but_not_usable():
    reg = _reg(_cfg([{"id": "mempalace", "enabled": True}]))
    ref = parse_ref("tool:mcp:hexin-ifind-ds-quote/get_stock_financials")
    r = reg.resolve(ref)
    assert not r.ok and r.code == "mcp_unconfigured"
    # 宽松写入：未配置的 server 仍可写入经验（等将来装配后可用）
    assert r.write_allowed is True
    assert "mcp_unconfigured" in r.unavailable_text


def test_mcp_disabled_write_allowed_not_usable():
    """A7 核心：iFinD 全 enabled=False 时，含 tool:mcp:* 的经验仍能写入。"""
    reg = _reg(_cfg([{"id": "hexin-ifind-ds-stock-mcp", "enabled": False}]))
    r = reg.resolve(parse_ref("tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials"))
    assert not r.ok and r.code == "mcp_disabled"
    assert r.write_allowed is True


def test_mcp_unverified_when_no_live_tools():
    reg = _reg(_cfg([{"id": "mempalace", "enabled": True}]))
    r = reg.resolve(parse_ref("tool:mcp:mempalace/mempalace_search"))
    assert not r.ok and r.code == "mcp_unverified"
    assert r.write_allowed is True


def test_mcp_resolved_with_live_provider():
    reg = _reg(
        _cfg([{"id": "mempalace", "enabled": True}]),
        live_tools_provider=lambda sid: ["mempalace_search", "mempalace_add_drawer"],
    )
    assert reg.resolve(parse_ref("tool:mcp:mempalace/mempalace_search")).ok
    r = reg.resolve(parse_ref("tool:mcp:mempalace/kg_query"))
    assert not r.ok and r.code == "mcp_tool_unknown"
    # 编造的工具名一旦有实时清单就精确识别（A3 的 MCP 侧）
    assert r.write_allowed is True  # 写入仍宽松；使用侧严格


def test_mcp_live_provider_cached():
    calls = {"n": 0}

    def prov(sid):
        calls["n"] += 1
        return ["x_tool"]

    reg = _reg(_cfg([{"id": "s1", "enabled": True}]), live_tools_provider=prov, ttl=60)
    reg.resolve(parse_ref("tool:mcp:s1/x_tool"))
    reg.resolve(parse_ref("tool:mcp:s1/x_tool"))
    assert calls["n"] == 1


def test_mcp_live_provider_exception_is_unverified_not_crash():
    def prov(sid):
        raise RuntimeError("boom")

    reg = _reg(_cfg([{"id": "s1", "enabled": True}]), live_tools_provider=prov)
    r = reg.resolve(parse_ref("tool:mcp:s1/x_tool"))
    assert not r.ok and r.code == "mcp_unverified"


# ── 动态读配置（不硬编码）────────────────────────────────────────────────
def test_servers_read_dynamically_from_cfg():
    cfg = _cfg([
        {"id": "mempalace", "enabled": True},
        {"id": "hexin-ifind-ds-stock-mcp", "enabled": True},
    ])
    assert set(_reg(cfg).server_ids()) == {"mempalace", "hexin-ifind-ds-stock-mcp"}
    # 换一份配置（server 改名）→ registry 跟着变，无硬编码残留
    cfg2 = _cfg([{"id": "new-name-mcp", "enabled": True}])
    reg2 = _reg(cfg2)
    assert reg2.server_ids() == ["new-name-mcp"]
    assert not reg2.resolve(parse_ref("tool:mcp:mempalace/mempalace_search")).ok


# ── A10：server 增删前后指纹不变 ─────────────────────────────────────────
def _fp(refs):
    parts = sorted({parse_ref(r).normalize_for_fingerprint() for r in refs})
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:8]


def test_fingerprint_stable_across_mcp_changes():
    task_refs = [
        "tool:mcp:hexin-ifind-ds-stock-mcp/get_stock_financials",
        "tool:builtin:code_execution",
    ]
    # 模拟 server 改名 / 增删后同一任务记录的 ref 变化
    after_refs = [
        "tool:mcp:hexin-ifind-ds-quote/get_stock_financials",
        "tool:builtin:code_execution",
    ]
    assert _fp(task_refs) == _fp(after_refs)


# ── skill / lesson 占位解析（M1 未接入）──────────────────────────────────
@pytest.mark.parametrize("text,code", [
    ("skill:docx", "skill_unresolved"),
    ("lesson:317", "lesson_unresolved"),
])
def test_skill_lesson_placeholder(text, code):
    reg = _reg(_cfg([]))
    r = reg.resolve(parse_ref(text))
    assert not r.ok and r.code == code
    assert r.write_allowed is True
