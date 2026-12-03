"""0.6.0 P1 监控数据链路测试(四窗口架构)。

覆盖(见 docs/next-phase-plan-2026-08-08-four-windows.md §4):
- system_metrics / optim_log 表迁移幂等
- MetricsCollector.collect_once 采集落库(系统级/服务级/会话级)
- MetricsCollector.query 历史查询(范围/名称/会话过滤)
- MetricsCollector.latest_summary 摘要文本(主智能体注入用)
- 监控工具: system_metrics_query / system_status / optim_plan / apply_optim
- optim_log 审批流 API(GET 列表 / PUT 审批)
"""

import pytest
import asyncpg

from private_agent.core.metrics_collector import MetricsCollector

TEST_DSN = "postgresql://postgres:123123@localhost:5432/private_agent_test"


@pytest.fixture
async def schema():
    """重建测试库 schema(幂等迁移, 含 P1 system_metrics/optim_log)。"""
    conn = await asyncpg.connect(TEST_DSN)
    try:
        await conn.execute("DROP SCHEMA public CASCADE")
        await conn.execute("CREATE SCHEMA public")
        await conn.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
        await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        from private_agent.storage import migrations

        await migrations.migrate_all(conn)
    finally:
        await conn.close()


@pytest.fixture
async def conn(schema):
    conn = await asyncpg.connect(TEST_DSN)
    yield conn
    await conn.close()


@pytest.fixture(autouse=True)
def _patch_db_to_test(monkeypatch):
    """工具 handler 内 db.connect 指向测试库(默认连生产 private_agent)。"""
    from private_agent.storage import db

    async def _fake_connect(cfg=None):
        return await asyncpg.connect(TEST_DSN)

    monkeypatch.setattr(db, "connect", _fake_connect)


# ── 表迁移 ───────────────────────────────────────────────────────────────


async def test_monitor_tables_created(schema):
    """system_metrics / optim_log 表已建(新部署)。"""
    conn = await asyncpg.connect(TEST_DSN)
    try:
        for t in ("system_metrics", "optim_log"):
            exists = await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_tables "
                "WHERE schemaname='public' AND tablename=$1)",
                t,
            )
            assert exists, f"{t} 表缺失"
        # 幂等: 再跑一次 migrate_all
        from private_agent.storage import migrations

        await migrations.migrate_all(conn)
    finally:
        await conn.close()


# ── 采集器 ───────────────────────────────────────────────────────────────


async def test_collect_once_inserts_metrics(conn):
    """collect_once 采集并落库(ws_conns 走运行时计数器, 服务三项走 DB 聚合)。

    2026-12-01 语义变更: active_turns / provider_ok / provider_fail 不再读
    runtime_stats(全仓无写入点, 自上线起恒为 0 的假数据), 改为从
    react_events 聚合。因此 runtime_stats 里塞值只影响 ws_conns。
    """
    collector = MetricsCollector(db=None, interval_sec=60)
    collector.runtime_stats["ws_conns"] = 2.0
    collector.runtime_stats["active_turns"] = 1.0  # 不再生效, 见下断言
    metrics = await collector.collect_once(conn)
    assert "ws_conns" in metrics
    assert metrics["ws_conns"] == 2.0
    # 落库
    rows = await conn.fetch(
        "SELECT name, value FROM system_metrics ORDER BY id"
    )
    names = {r["name"]: r["value"] for r in rows}
    assert names["ws_conns"] == 2.0
    # 空库无 react_events → 聚合结果 0; 关键断言: 不取 runtime_stats 的 1.0
    assert names["active_turns"] == 0.0
    assert "provider_ok" in names and "provider_fail" in names
    # kind=system 必须有 ws_conns
    kinds = await conn.fetch(
        "SELECT DISTINCT kind FROM system_metrics"
    )
    assert "system" in {r["kind"] for r in kinds}


async def test_service_metrics_from_events(conn):
    """服务级三项从 react_events 聚合(2026-12-01 新增链路)。

    - active_turns: 5 分钟内 thinking/delta/tool_call/tool_result 的会话数
    - provider_ok:   30 分钟内 token_usage 条数
    - provider_fail: 30 分钟内 error 且 stage=resilience 的条数
    """
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    sid1 = await conn.fetchval(
        "INSERT INTO sessions (title, model_id) VALUES ('s1', 'mock') RETURNING id"
    )
    sid2 = await conn.fetchval(
        "INSERT INTO sessions (title, model_id) VALUES ('s2', 'mock') RETURNING id"
    )
    # 会话1: 两个活动事件 + 一条成功用量 + 一条 resilience 失败
    for et, payload in (
        ("thinking", "{}"),
        ("delta", "{}"),
        ("token_usage", '{"input_tokens": 10, "total_tokens": 20}'),
        ("error", '{"stage": "resilience"}'),
    ):
        await conn.execute(
            "INSERT INTO react_events (session_id, turn, event_type, payload, created_at) "
            "VALUES ($1, 1, $2, $3, now())",
            sid1, et, payload,
        )
    # 会话2: 只有成功用量(不计入 active)
    await conn.execute(
        "INSERT INTO react_events (session_id, turn, event_type, payload, created_at) "
        "VALUES ($1, 1, 'token_usage', $2, now())",
        sid2, '{"input_tokens": 5, "total_tokens": 5}',
    )
    # 窗口外事件(6 分钟前)不应计入 active_turns
    await conn.execute(
        "INSERT INTO react_events (session_id, turn, event_type, payload, created_at) "
        "VALUES ($1, 1, 'delta', '{}', now() - interval '6 minutes')",
        sid2,
    )

    collector = MetricsCollector(db=None, interval_sec=60)
    svc = await collector._aggregate_service_metrics(conn, now)
    assert svc["active_turns"] == 1.0, "只有会话1在 5 分钟窗口内有活动"
    assert svc["provider_ok"] == 2.0
    assert svc["provider_fail"] == 1.0


async def test_collect_session_metrics(conn):
    """react_events 聚合: 会话级指标(工具调用/失败)。"""
    # 造一条会话 + react_events
    sid = await conn.fetchval(
        "INSERT INTO sessions (title, model_id) VALUES ('m', 'mock') RETURNING id"
    )
    for et in ("final", "tool_call", "tool_error", "delta"):
        await conn.execute(
            "INSERT INTO react_events (session_id, turn, event_type, payload, created_at) "
            "VALUES ($1, 1, $2, '{}', now())",
            sid,
            et,
        )
    collector = MetricsCollector(db=None)
    await collector.collect_once(conn)
    rows = await conn.fetch(
        "SELECT name, value, session_id FROM system_metrics "
        "WHERE kind='session'"
    )
    assert len(rows) >= 3  # turn_count/tool_calls/tool_failures
    by_name = {r["name"]: r for r in rows}
    assert by_name["turn_count"]["value"] >= 1
    assert by_name["tool_calls"]["value"] >= 1
    assert by_name["tool_failures"]["value"] >= 1
    # 会话归属正确
    assert by_name["turn_count"]["session_id"] == sid


async def test_query_filters(conn):
    """query 支持名称/时间范围/会话过滤。"""
    collector = MetricsCollector(db=None)
    collector.runtime_stats["ws_conns"] = 1.0
    await collector.collect_once(conn)
    rows = await collector.query(conn, names=["ws_conns"], since_hours=1)
    assert len(rows) == 1
    assert rows[0]["name"] == "ws_conns"
    # 不存在的名称 → 空
    empty = await collector.query(conn, names=["nonexistent"], since_hours=1)
    assert empty == []


async def test_latest_summary(conn):
    """latest_summary 生成摘要文本(注入主智能体)。"""
    collector = MetricsCollector(db=None)
    collector.runtime_stats["ws_conns"] = 4.0
    collector.runtime_stats["active_turns"] = 2.0
    await collector.collect_once(conn)
    summary = await collector.latest_summary(conn, since_hours=1)
    assert summary.startswith("[System Metrics]")
    assert "ws" in summary


async def test_latest_summary_takes_newest_value(conn):
    """latest_summary 必须取窗口内**最新**一条, 而非最旧(2026-12-01 回归)。

    原实现: query() 是 ORDER BY ts DESC, 循环里无条件 `latest[name] = value`,
    最后一次赋值落在**最旧**一条上。后果是开机瞬间 cpu 99% 的冷启动峰值
    长期冒充"当前值"(实测注入 99.2%, psutil 现采 33.6%), 不报错、不异常,
    只能靠现场实采对比才发现。本测试锁死取值方向。
    """
    await conn.execute(
        "INSERT INTO system_metrics (ts, kind, name, value, meta) "
        "VALUES (now() - interval '40 minutes', 'system', 'cpu_percent', 99.2, '{}')"
    )
    await conn.execute(
        "INSERT INTO system_metrics (ts, kind, name, value, meta) "
        "VALUES (now() - interval '3 minutes', 'system', 'cpu_percent', 21.0, '{}')"
    )
    await conn.execute(
        "INSERT INTO system_metrics (ts, kind, name, value, meta) "
        "VALUES (now() - interval '2 minutes', 'system', 'cpu_percent', 23.0, '{}')"
    )
    collector = MetricsCollector(db=None)
    summary = await collector.latest_summary(conn, since_hours=1)
    # 2026-12-01: 主值改为最近 15 样本 P50(抗瞬时尖峰), 旧峰值只允许出现在
    # "(峰值 X%)" 里, 不能再冒充"当前值"。99.2 是 40 分钟前的冷启动峰值。
    assert "cpu 中位 23%" in summary
    assert "峰值 99%" in summary
    assert "cpu 99%" not in summary


async def test_summary_token_label_is_cumulative(conn):
    """摘要里的 token 数必须标明"累计消耗", 不能被读成上下文大小。

    2026-12-01: 原标签 "近30min tokens≈N" 中 N 是**该会话 30 分钟内所有轮次
    的累计消耗**(含历史轮次), 与"上下文有多大"可差一个数量级。无涯曾据此
    误报"单轮 12.87 万 token"。本测试锁住措辞, 防止后续被改回模糊表述。
    """
    sid = await conn.fetchval(
        "INSERT INTO sessions (title, model_id) VALUES ('t', 'mock') RETURNING id"
    )
    await conn.execute(
        "INSERT INTO react_events (session_id, turn, event_type, payload, created_at) "
        "VALUES ($1, 1, 'token_usage', $2, now())",
        sid, '{"input_tokens": 100, "total_tokens": 1234}',
    )
    collector = MetricsCollector(db=None)
    await collector.collect_once(conn)
    summary = await collector.latest_summary(conn, since_hours=1)
    assert "累计消耗" in summary
    assert "tokens≈" not in summary


async def test_apply_optim_returns_receipt(conn, monkeypatch):
    """apply_optim 执行后必须回传执行回执(4 项硬指标)。

    2026-12-01(蒋先生要求): 此前批准后条目从审批面板消失, 用户既看不到
    改了哪些文件, 也看不到有没有验证, 却在此时被询问"是否 commit" ——
    审批没有判断依据。回执必须同时进 ToolResult(模型可见) 与 optim_log.result
    (前端 8s 轮询展示), 且两者是同一份文本。
    """
    from private_agent.tools.builtins.monitor_tools import _apply_optim_handler

    oid = await conn.fetchval(
        "INSERT INTO optim_log (proposal, category, status) "
        "VALUES ('t', 'context', 'approved') RETURNING id"
    )
    tr = await _apply_optim_handler({"optim_id": oid})
    assert not tr.error, tr.error
    output = tr.output or ""
    assert "【执行回执】" in output
    for key in ("本次变更", "行数:", "测试结果:", "提交状态:"):
        assert key in output, f"回执缺 {key}: {output}"

    stored = await conn.fetchval(
        "SELECT result FROM optim_log WHERE id = $1", oid
    )
    assert "【执行回执】" in (stored or ""), "回执必须落库供前端轮询展示"
    assert stored == output, "DB 与 ToolResult 必须是同一份文本(否则审计漂移)"


# ── 监控工具 ─────────────────────────────────────────────────────────────


async def test_optim_plan_tool(conn, monkeypatch):
    """optim_plan 落库 optim_log(pending)。"""
    from private_agent.tools.builtins.monitor_tools import _optim_plan_handler

    # mock ctx
    class _Ctx:
        session_id = 1

    result = await _optim_plan_handler(
        {"proposal": "建议调整上下文压缩阈值", "category": "context"}, ctx=_Ctx()
    )
    assert result.error is None
    assert "已提交" in (result.output or "")
    row = await conn.fetchrow(
        "SELECT id, proposal, status FROM optim_log ORDER BY id DESC LIMIT 1"
    )
    assert row["status"] == "pending"
    assert "压缩" in row["proposal"]
    # 缺 proposal → 报错
    err = await _optim_plan_handler({}, ctx=_Ctx())
    assert err.error is not None


async def test_apply_optim_requires_approved(conn, monkeypatch):
    """apply_optim 仅执行 approved 状态, 且限低风险类别。"""
    from private_agent.tools.builtins.monitor_tools import _apply_optim_handler

    # pending → 拒绝执行
    pid = await conn.fetchval(
        "INSERT INTO optim_log (proposal, category, status) "
        "VALUES ('测试建议', 'context', 'pending') RETURNING id"
    )
    r = await _apply_optim_handler({"optim_id": pid})
    assert r.error is not None
    assert "仅 approved" in r.error
    # 批准后执行
    await conn.execute(
        "UPDATE optim_log SET status='approved' WHERE id=$1", pid
    )
    r2 = await _apply_optim_handler({"optim_id": pid})
    assert r2.error is None
    row = await conn.fetchrow(
        "SELECT status, result FROM optim_log WHERE id=$1", pid
    )
    assert row["status"] == "applied"
    assert row["result"] is not None


async def test_apply_optim_rejects_high_risk_category(conn):
    """高危类别(file/tool)超出 V1 白名单 → 拒绝。"""
    from private_agent.tools.builtins.monitor_tools import _apply_optim_handler

    hid = await conn.fetchval(
        "INSERT INTO optim_log (proposal, category, status) "
        "VALUES ('改文件', 'tool', 'approved') RETURNING id"
    )
    r = await _apply_optim_handler({"optim_id": hid})
    assert r.error is not None
    assert "白名单" in r.error


# ── 审批流 API ───────────────────────────────────────────────────────────


async def test_optim_log_api(conn):
    """GET /admin/optim-log + PUT 审批流转。"""
    from fastapi.testclient import TestClient

    # 注入 db 连接为测试库
    from private_agent.storage import db
    from private_agent.api import admin as admin_mod

    async def _fake_connect(cfg=None):
        return await asyncpg.connect(TEST_DSN)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(db, "connect", _fake_connect)

    # 插入一条 pending
    await conn.execute(
        "INSERT INTO optim_log (proposal, category) VALUES ('建议1', 'performance')"
    )
    from private_agent.main import app

    client = TestClient(app)
    # GET 列表
    resp = client.get(
        "/admin/optim-log", headers={"X-Admin-Token": "test-admin-token"}
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert any("建议1" in x["proposal"] for x in data)
    # PUT 审批 approved
    target = next(x for x in data if "建议1" in x["proposal"])
    put = client.put(
        f"/admin/optim-log/{target['id']}",
        headers={"X-Admin-Token": "test-admin-token"},
        json={"status": "approved"},
    )
    assert put.status_code == 200, put.text
    assert put.json()["status"] == "approved"
    # 非法状态 → 400
    bad = client.put(
        f"/admin/optim-log/{target['id']}",
        headers={"X-Admin-Token": "test-admin-token"},
        json={"status": "invalid"},
    )
    assert bad.status_code == 400
    monkeypatch.undo()


# ── 0.6.0 P3: monitor 会话装配 ───────────────────────────────────────────


async def test_monitor_session_prompt(schema):
    """kind='monitor' 会话 system_prompt 用专属监控提示词 + 指标摘要。"""
    from private_agent.main import _monitor_system_prompt

    conn = await asyncpg.connect(TEST_DSN)
    try:
        # 造 monitor 会话(注: sessions 表无 kind 列时插入用 DEFAULT 'main')
        sid = await conn.fetchval(
            "INSERT INTO sessions (title, model_id, kind) "
            "VALUES ('monitor', 'mock', 'monitor') RETURNING id"
        )
        prompt = await _monitor_system_prompt({}, sid, conn)
        # 专属提示词命中
        assert "主智能体" in prompt or "系统监控" in prompt
        # 无指标数据时摘要为空, 提示词仍完整
        assert prompt.strip() != ""
    finally:
        await conn.close()


async def test_monitor_get_system_prompt_is_string(schema, monkeypatch):
    """2026-08-13 fix 回归: _get_system_prompt 对 monitor 会话此前缺 await,
    base_prompt 变成 '<coroutine object _monitor_system_prompt ...>' repr,
    monitor 会话(无涯)系统提示词损坏(见 session-35 导出第 14 行)。
    修复后返回真实提示词字符串。"""
    from private_agent.main import _get_system_prompt, _identity_prompt

    # 简化依赖: identity 返回空(避免受环境配置影响); MCP guide 构建失败会降级
    monkeypatch.setattr("private_agent.main._identity_prompt", lambda cfg: "")

    conn = await asyncpg.connect(TEST_DSN)
    try:
        sid = await conn.fetchval(
            "INSERT INTO sessions (title, model_id, kind) "
            "VALUES ('monitor-fix', 'mock', 'monitor') RETURNING id"
        )
        prompt = await _get_system_prompt({}, sid, conn)
        assert isinstance(prompt, str), f"monitor prompt 应为 str, got {type(prompt)}"
        assert "coroutine" not in prompt.lower()
        assert "系统监控" in prompt or "主智能体" in prompt
    finally:
        await conn.close()


async def test_monitor_tools_registered_only_for_monitor(conn):
    """监控工具仅在 monitor 会话注册, 通用内置 10 个不含监控工具。"""
    from private_agent.tools.builtins import (
        register_all_builtins, register_monitor_tools,
    )
    from private_agent.tools.registry import ToolRegistry

    r = ToolRegistry()
    register_all_builtins(r)
    names = {t.name for t in r.list_tools()}
    assert "system_metrics_query" not in names  # 场景会话不暴露
    assert "optim_plan" not in names

    r2 = ToolRegistry()
    register_monitor_tools(r2)
    names2 = {t.name for t in r2.list_tools()}
    assert "system_metrics_query" in names2
    assert "apply_optim" in names2


# ── plan 结构契约(2026-12-03) ────────────────────────────────────────────

def test_normalize_plan_accepts_action_key():
    """#11 的 plan 用 `action` 键, 必须被接受并归一为 `tool`。

    2026-12-03: #11 每步写 {"action": "code_execution"}, 而 apply_optim 只读
    step["tool"] → 全部判空 → 5 步零执行。批准后用户看到"没有任何结果"。
    """
    from private_agent.tools.builtins.monitor_tools import _normalize_plan

    out, errs = _normalize_plan([
        {"step": 1, "action": "code_execution", "desc": "备份文件"},
        {"step": 2, "action": "file_write", "args": {"path": "a.py"}},
    ])
    assert errs == []
    assert out == [
        {"tool": "code_execution", "args": {}},
        {"tool": "file_write", "args": {"path": "a.py"}},
    ]


def test_normalize_plan_rejects_bad_steps():
    """缺工具名 / 非白名单工具 / 非对象步骤 都要被点名报错。"""
    from private_agent.tools.builtins.monitor_tools import _normalize_plan

    out, errs = _normalize_plan([
        {"step": 1},
        {"step": 2, "tool": "shell"},
        "not-a-dict",
        {"step": 4, "tool": "file_read", "args": "oops"},
    ])
    assert out == []
    assert len(errs) == 4
    assert any("缺 tool" in e for e in errs)
    assert any("不在白名单" in e for e in errs)
    assert any("不是对象" in e for e in errs)
    assert any("args 必须是对象" in e for e in errs)


async def test_optim_plan_rejects_invalid_plan_before_insert(conn, monkeypatch):
    """非法 plan 必须在**提交时**就被拒绝, 不得落库。

    否则用户会批准一份注定零执行的方案 —— 这正是 #11 发生的事:
    提交成功 → 用户批准 → 执行 0 步 → 用户看不到任何结果。
    """
    from private_agent.tools.builtins.monitor_tools import _optim_plan_handler

    before = await conn.fetchval("SELECT count(*) FROM optim_log")
    tr = await _optim_plan_handler({"proposal": "t", "plan": [{"step": 1}]})
    assert tr.error, "非法 plan 必须报错"
    assert "校验未通过" in tr.error
    after = await conn.fetchval("SELECT count(*) FROM optim_log")
    assert after == before, "非法 plan 不得写入 optim_log"


async def test_optim_plan_accepts_action_style_plan(conn, monkeypatch):
    """action 风格的合法 plan 应能提交, 且落库时已归一为 tool 键。"""
    from private_agent.tools.builtins.monitor_tools import _optim_plan_handler

    tr = await _optim_plan_handler({
        "proposal": "t",
        "plan": [{"action": "code_execution", "args": {"code": "print(1)"}}],
    })
    assert not tr.error, tr.error
    oid = int(tr.output.split("#id=")[1].split(" ")[0])
    stored = await conn.fetchval(
        "SELECT plan_json FROM optim_log WHERE id = $1", oid
    )
    import json as _json

    parsed = _json.loads(stored) if isinstance(stored, str) else stored
    assert parsed == [{"tool": "code_execution", "args": {"code": "print(1)"}}]
