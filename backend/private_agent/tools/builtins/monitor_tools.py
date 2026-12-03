"""0.5.0 P1: 主智能体监控工具集(四窗口架构, 仅 monitor 会话白名单装配)。

工具清单(见 docs/next-phase-plan-2026-08-08-four-windows.md §4.2):
- system_metrics_query: 查询历史指标(范围/聚合) —— 低风险, 安全等级 none
- system_status:       即时采集一次当前系统状态 —— 低风险, 安全等级 none
- optim_plan:          优化建议落库 optim_log(pending) —— 低风险, 安全等级 none
- apply_optim:         执行已批准的优化方案 —— 高风险, 安全等级 elevated
                        (走 WS 60s 权限确认 + 会话缓存)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from private_agent.tools.defs import ToolDef, ToolResult

logger = logging.getLogger(__name__)

# apply_optim 允许的低风险优化动作白名单(安全边界, 见设计文档 §4.4):
# V1 仅允许"上下文压缩参数调整"类可回滚配置修改; 文件操作/高危配置禁止
LOW_RISK_ACTIONS = {"context.compression", "context.memory"}

# optim_plan 的 plan 步骤允许的工具(与 apply_optim 执行白名单同一份)
_ALLOWED_PLAN_TOOLS = {"code_execution", "file_write", "file_read"}

# 执行回执: 最多列出的改动文件数(超出只报计数, 防回执刷屏)
_RECEIPT_FILE_LIMIT = 12


def _collector() -> Any:
    """延迟获取采集器单例(避免 import 循环; main.py 启动时注入)。

    2026-12-01: 改双通道 —— 优先模块级单例, 回退 app.state。

    2026-12-03 补正根因: 原实现 `from private_agent.main import app` 在
    `python -m private_agent.main` 启动下拿到的是**第二个空白 app** ——
    `-m` 让模块以 `__main__` 身份执行, sys.modules 里没有 `private_agent.main`,
    于是这行 import 会重新执行整个 main.py, 造出一个没跑 lifespan 的空 app,
    state 里什么都没有。所以 12-01 的"工具失效"报告其实是**真的**; 当时
    以 ws_conns=1 反驳是错的 —— ws_conns 走的是 `__main__` 内直接引用的
    app, 与跨模块 import 拿到的不是同一个。最小复现见 backend/logs/mtest/。
    """
    from private_agent.core.metrics_collector import get_collector

    collector = get_collector()
    if collector is not None:
        return collector
    try:
        # 回退必须用 get_app(): 它认得 `__main__` 身份, 返回真正在跑的那个
        from private_agent.main import get_app

        collector = getattr(get_app().state, "metrics_collector", None)
    except Exception:  # noqa: BLE001 - import 失败按未初始化处理
        collector = None
    if collector is None:
        # 原实现静默返回 None, 工具只回一句"not initialized", 无 pid、无
        # 通道信息 —— 自检时无法区分"注入失败"与"根本没注入"。
        logger.warning(
            "metrics collector unavailable (pid=%s): "
            "模块级单例与 app.state 均为空",
            os.getpid(),
        )
    return collector


# ── 执行回执(2026-12-01, 蒋先生要求) ────────────────────────────────────
# 背景: apply_optim 执行后, 用户既看不到改了哪些文件, 也看不到有没有验证,
# 却在此时被询问"是否 commit" —— 审批没有判断依据。且前端只渲染 pending
# 项, 批准后条目从面板消失, 结果无处可见。故执行完必须产出结构化回执:
#   {改动文件, 行数, 测试结果, 是否 commit}
# 数据一律**实测**(git 前后对比 + plan 输出解析), 不采信 plan 里的自述。


def _repo_root() -> Path | None:
    """定位 git 工作区根(自本文件向上找 .git); 找不到返回 None。"""
    try:
        for parent in Path(__file__).resolve().parents:
            if (parent / ".git").exists():
                return parent
    except OSError:
        return None
    return None


async def _git_snapshot() -> dict[str, Any]:
    """采集执行前的 git 基线(HEAD / 脏文件 / 未提交变更行数)。

    用 to_thread 跑 subprocess: 既避免 asyncio 子进程在 Windows 事件循环
    上的兼容差异, 也不阻塞主循环。任何失败都降级为空 dict —— 回执不能
    因为 git 不可用而中断执行。

    Returns:
        {repo, head, dirty:set[str], shortstat:str} 或 {}
    """
    repo = _repo_root()
    if repo is None:
        return {}

    def _run() -> dict[str, Any]:
        def _git(*args: str) -> str:
            try:
                r = subprocess.run(
                    ["git", "-C", str(repo), *args],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                )
                return r.stdout if r.returncode == 0 else ""
            except Exception:  # noqa: BLE001 - git 缺失/超时一律降级
                return ""

        head = _git("rev-parse", "HEAD").strip()
        status = _git("status", "--porcelain")
        # diff HEAD: 同时包含已暂存与未暂存, 即"相对最近提交的全部变动"
        shortstat = _git("diff", "HEAD", "--shortstat").strip()
        return {
            "repo": str(repo),
            "head": head,
            "dirty": {
                ln[3:].strip() for ln in status.splitlines() if len(ln) > 3
            },
            "shortstat": shortstat,
        }

    return await asyncio.to_thread(_run)


def _parse_test_result(results: list[str]) -> str:
    """从 plan 执行输出里提取测试结论(取最后一次出现的 pytest 汇总行)。

    Returns:
        "15 passed" / "2 failed, 13 passed" / "未执行测试(plan 无测试步骤)"
    """
    for line in reversed("\n".join(results).splitlines()):
        if not any(k in line for k in (" passed", " failed", " error")):
            continue
        m = re.search(
            r"\d+ (?:passed|failed|error)[^\n]*", line
        )
        if m:
            return m.group(0).strip().rstrip("=").strip()
    return "未执行测试(plan 无测试步骤)"


def _format_receipt(
    optim_id: int,
    category: str,
    pre: dict[str, Any],
    post: dict[str, Any],
    results: list[str],
    executed: int,
    skipped: list[str],
) -> str:
    """生成执行回执文本(面向用户与模型, 4 项硬指标)。

    格式固定为 4 行硬指标 + 明细, 便于前端逐项渲染与模型可靠引用。
    """
    lines: list[str] = [
        f"【执行回执】#{optim_id} [{category}] 执行 {executed} 步"
        + (f", 跳过 {len(skipped)} 步" if skipped else "")
    ]

    # ── 1) 改动文件 ────────────────────────────────────────────────────
    if not pre or not post:
        lines.append("改动文件: (非 git 工作区, 无法统计)")
    else:
        pre_dirty = pre.get("dirty") or set()
        post_dirty = post.get("dirty") or set()
        touched = sorted(post_dirty - pre_dirty)
        head_changed = bool(post.get("head")) and post.get("head") != pre.get("head")
        if touched:
            shown = touched[:_RECEIPT_FILE_LIMIT]
            more = len(touched) - len(shown)
            files = "、".join(shown) + (f" 等 {len(touched)} 个" if more > 0 else "")
            lines.append(f"本次新增变更({len(touched)}): {files}")
        elif head_changed:
            lines.append("本次变更: 已随提交入库(工作区无残留)")
        else:
            lines.append("本次变更: 无(工作区未产生新变动)")

        # ── 2) 行数 ────────────────────────────────────────────────────
        # 口径说明: git 无法把行数精确归因到"本次执行", 这里报相对 HEAD 的
        # 全部未提交变更。执行前工作区已有脏文件时必须标注, 否则用户会把
        # 历史未提交量误读成本次改动量(今天 #11 就撞上 11-01 的 538 行存量)。
        shortstat = (post.get("shortstat") or "").strip()
        if shortstat:
            scope = " (含执行前已有未提交变更)" if pre_dirty else ""
            lines.append(f"行数: {shortstat}{scope}")
        else:
            lines.append("行数: 无未提交变更")

        # ── 4) 是否 commit ─────────────────────────────────────────────
        if head_changed:
            lines.append(
                f"提交状态: 已提交 {pre.get('head', '')[:7]} → "
                f"{post.get('head', '')[:7]}"
            )
        else:
            # 不用 markdown 强调符: 回执同时给用户(纯文本渲染)和模型看,
            # 星号在用户侧只是噪音。
            lines.append(
                f"提交状态: 未提交(HEAD 未变 {post.get('head', '')[:7]})"
                " — 需你批准后再提交"
            )

    # ── 3) 测试结果 ────────────────────────────────────────────────────
    lines.append(f"测试结果: {_parse_test_result(results)}")

    lines.append(f"回执时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    return "\n".join(lines)


def _normalize_plan(plan: Any) -> tuple[list[dict], list[str]]:
    """校验并规范化 optim_plan 的 plan 结构。

    2026-12-03 根因: #11 的每步写成 `{"action": "code_execution", "step": 1}`
    而 `apply_optim` 读的是 `step["tool"]`, 键名不一致 → `get("tool", "")`
    全部返回空串 → 5 步全判"不在白名单" → 零执行。错误只回给模型, 用户
    批准后看到的是"没有任何结果", 完全无从判断。

    这里同时做三件事: 兼容 `action` 键(历史数据)、校验工具名、补齐 args。

    Returns:
        (规范化后的步骤列表, 错误信息列表)。错误非空时调用方应拒绝提交。
    """
    if plan is None:
        return [], []
    if not isinstance(plan, list):
        return [], [f"plan 必须是数组, 实际是 {type(plan).__name__}"]
    out: list[dict] = []
    errors: list[str] = []
    for idx, step in enumerate(plan, 1):
        if not isinstance(step, dict):
            errors.append(f"step{idx}: 不是对象(实际 {type(step).__name__})")
            continue
        tool_name = str(step.get("tool") or step.get("action") or "").strip()
        if not tool_name:
            errors.append(
                f"step{idx}: 缺 tool 字段(可用键: tool / action)"
            )
            continue
        if tool_name not in _ALLOWED_PLAN_TOOLS:
            errors.append(
                f"step{idx}[{tool_name}]: 不在白名单 "
                f"{sorted(_ALLOWED_PLAN_TOOLS)}"
            )
            continue
        raw_args = step.get("args")
        if raw_args is not None and not isinstance(raw_args, dict):
            errors.append(f"step{idx}[{tool_name}]: args 必须是对象")
            continue
        out.append({"tool": tool_name, "args": dict(raw_args or {})})
    return out, errors


async def _system_metrics_query_handler(
    args: dict, ctx: Any | None = None, **kwargs: Any
) -> ToolResult:
    """查询历史系统指标(主智能体分析用)。

    Args:
        names: 指标名列表(可选, 如 ["cpu_percent", "ram_percent"])。
        since_hours: 最近 N 小时(默认 24)。
        session_id: 会话过滤(可选)。
        limit: 返回条数上限(默认 200)。
    """
    collector = _collector()
    if collector is None:
        return ToolResult(output="", error="metrics collector not initialized")
    conn = None
    try:
        from private_agent.storage import db

        conn = await db.connect()
        rows = await collector.query(
            conn,
            names=args.get("names"),
            since_hours=float(args.get("since_hours", 24)),
            session_id=args.get("session_id"),
            limit=int(args.get("limit", 200)),
        )
        if not rows:
            return ToolResult(output="(查询范围内无指标数据)")
        # 摘要输出(避免全文刷屏): 按 name 聚合展示最近值
        latest: dict[str, dict] = {}
        for r in rows:
            if r["name"] not in latest:
                latest[r["name"]] = r
        lines = [f"共 {len(rows)} 条, 展示各指标最近值:"]
        for name, r in latest.items():
            sid = f" session={r['session_id']}" if r["session_id"] else ""
            lines.append(
                f"- {name}: {r['value']:.2f} (at {r['ts'].isoformat()}){sid}"
            )
        return ToolResult(output="\n".join(lines))
    except Exception as e:  # noqa: BLE001
        return ToolResult(output="", error=f"system_metrics_query failed: {e}")
    finally:
        if conn is not None:
            await conn.close()


async def _system_status_handler(
    args: dict, ctx: Any | None = None, **kwargs: Any
) -> ToolResult:
    """即时采集一次系统状态(不依赖最近指标快照)。"""
    collector = _collector()
    if collector is None:
        return ToolResult(output="", error="metrics collector not initialized")
    conn = None
    try:
        from private_agent.storage import db

        conn = await db.connect()
        metrics = await collector.collect_once(conn)
        if not metrics:
            return ToolResult(output="(采集无数据)")
        lines = [
            f"system_status @ {datetime.now(timezone.utc).isoformat()}",
        ]
        for name, value in sorted(metrics.items()):
            lines.append(f"- {name}: {value:.2f}")
        return ToolResult(output="\n".join(lines))
    except Exception as e:  # noqa: BLE001
        return ToolResult(output="", error=f"system_status failed: {e}")
    finally:
        if conn is not None:
            await conn.close()


async def _optim_plan_handler(
    args: dict, ctx: Any | None = None, **kwargs: Any
) -> ToolResult:
    """将优化建议落库 optim_log(状态=pending, 供用户审批)。

    Args:
        proposal: 优化建议文本(必填)。
        category: 类别(context/tool/model/memory/performance, 可选)。
        plan: 结构化执行步骤 JSON 数组(可选, 如
              [{"tool": "code_execution", "args": {...}}, ...])。
    """
    proposal = str(args.get("proposal") or "").strip()
    if not proposal:
        return ToolResult(output="", error="proposal required")
    category = str(args.get("category") or "performance")
    plan = args.get("plan")
    if plan is None:
        # 默认建议用户审批后由 apply_optim 生成 plan
        plan = []
    # 2026-12-03: plan 结构**必须在提交时**校验 —— #11 就是每步写了
    # {"action": "code_execution"} 而 apply_optim 读 step["tool"], 键名不一致
    # 导致批准后零执行(5 步全判"不在白名单"), 而错误只回给模型、用户看不到。
    # 与其等批准后才发现, 不如在这里拦下并让它改。
    normalized, plan_errors = _normalize_plan(plan)
    if plan_errors:
        return ToolResult(
            output="",
            error=(
                "plan 校验未通过, 未提交。请修正后重新提交:\n"
                + "\n".join(plan_errors)
                + '\n正确格式: [{"tool": "code_execution", "args": {...}}, ...]'
                + f"(白名单: {sorted(_ALLOWED_PLAN_TOOLS)})"
            ),
        )
    plan = normalized
    conn = None
    try:
        from private_agent.storage import db

        conn = await db.connect()
        session_id = None
        if ctx is not None:
            session_id = getattr(ctx, "session_id", None)
        row = await conn.fetchrow(
            """
            INSERT INTO optim_log (proposal, category, plan_json, session_id)
            VALUES ($1, $2, $3, $4)
            RETURNING id, status
            """,
            proposal,
            category,
            json.dumps(plan, ensure_ascii=False),
            session_id,
        )
        return ToolResult(
            output=(
                f"优化建议已提交 #id={row['id']} 状态={row['status']}。\n"
                "请在监控窗口的「优化审批」列表中确认后执行(apply_optim)。"
            )
        )
    except Exception as e:  # noqa: BLE001
        return ToolResult(output="", error=f"optim_plan failed: {e}")
    finally:
        if conn is not None:
            await conn.close()


async def _apply_optim_handler(
    args: dict, ctx: Any | None = None, **kwargs: Any
) -> ToolResult:
    """执行已批准的优化方案(高安全: 仅限 optim_log status=approved)。

    2026-08-16(阶段1-b, agent-upgrader 设计文档 §3): 从"模拟执行"改为
    **真执行** —— approved 后按 plan 逐步执行白名单动作(code_execution /
    file_write / file_read), 打通"无涯提方案 → 用户审批 → 自动执行"闭环。
    plan 内动作不再单独触发权限确认(已由 apply_optim 的确认覆盖)。

    安全边界:
    - 仅 approved 可执行; pending/rejected/applied 拒绝
    - plan 工具白名单: code_execution(跑脚本/测试) + file_write(写文件)
      + file_read(只读); 其他工具跳过并记录
    - 无 plan 时回退低风险 category 路径(context 配置类, 保留旧行为)

    Args:
        optim_id: optim_log id(必填)。
    """
    optim_id = args.get("optim_id")
    if optim_id is None:
        return ToolResult(output="", error="optim_id required")
    conn = None
    try:
        from private_agent.storage import db

        conn = await db.connect()
        row = await conn.fetchrow(
            "SELECT id, proposal, category, status, plan_json FROM optim_log "
            "WHERE id = $1",
            int(optim_id),
        )
        if row is None:
            return ToolResult(output="", error=f"optim_log #{optim_id} 不存在")
        if row["status"] != "approved":
            return ToolResult(
                output="",
                error=(
                    f"optim_log #{optim_id} 状态为 {row['status']}, "
                    "仅 approved 可执行(请先在审批列表批准)"
                ),
            )
        plan = row["plan_json"] or []
        # asyncpg JSONB 返回 str(2026-08-15 教训): 需解析为 list
        if isinstance(plan, str):
            try:
                plan = json.loads(plan)
            except Exception:  # noqa: BLE001
                plan = []
        if not isinstance(plan, list):
            plan = []
        category = row["category"] or ""

        # 2026-12-01(蒋先生要求): 执行前采集 git 基线 —— 执行后与之对比,
        # 得出「改动文件 / 行数 / 是否 commit」。数据必须实测, 不采信 plan
        # 里的自述(自述可能漏、可能错)。
        pre_snap = await _git_snapshot()

        # ── 真执行: 按 plan 逐步执行白名单动作 ──────────────────────────
        if plan:
            from private_agent.tools.builtins.code_execution import (
                code_execution_handler,
            )
            from private_agent.tools.builtins.file_write import (
                file_write_handler,
            )

            allowed = _ALLOWED_PLAN_TOOLS
            session_id = None
            if ctx is not None:
                session_id = getattr(ctx, "session_id", None)
            results: list[str] = []
            executed = 0
            skipped: list[str] = []
            for i, step in enumerate(plan, start=1):
                if not isinstance(step, dict):
                    skipped.append(f"step{i}: 非法步骤(非 dict)")
                    continue
                # 2026-12-03: 兼容历史 plan 的 action 键 —— #11 全篇用 action,
                # 只读 tool 会让整份 plan 变成"零执行"。
                tool_name = str(step.get("tool") or step.get("action") or "").strip()
                step_args = dict(step.get("args") or {})
                if tool_name not in allowed:
                    skipped.append(f"step{i}[{tool_name or '空'}]: 不在白名单")
                    continue
                try:
                    if tool_name == "code_execution":
                        if session_id is not None:
                            step_args.setdefault("session_id", str(session_id))
                        tr = await code_execution_handler(step_args)
                    elif tool_name == "file_write":
                        tr = await file_write_handler(step_args)
                    else:  # file_read 只读
                        from private_agent.tools.builtins.file_read import (
                            file_read_handler,
                        )

                        tr = await file_read_handler(step_args)
                except Exception as e:  # noqa: BLE001
                    results.append(
                        f"step{i}[{tool_name}] 执行异常: {type(e).__name__}: {e}"
                    )
                    continue
                if tr.error:
                    results.append(f"step{i}[{tool_name}] 失败: {tr.error}")
                else:
                    executed += 1
                    output_snippet = str(tr.output or "")[:200].replace("\n", " ")
                    results.append(f"step{i}[{tool_name}] OK: {output_snippet}")
            skip_note = f"; 跳过 {len(skipped)} 步" if skipped else ""
            result = (
                f"已执行优化 #{row['id']} [{category}] {executed} 步{skip_note}\n"
                + "\n".join(results)
            )
            if skipped:
                result += "\n跳过明细: " + "; ".join(skipped[:5])
            # 2026-12-01: 追加执行回执。必须在写库之前拼好, 保证 DB 里的
            # result 与返回给模型的 ToolResult 是同一份文本(两处各写一套
            # 必然漂移, 而"数据库说的"与"模型看到的"不一致正是审计噩梦)。
            result += "\n\n" + _format_receipt(
                int(row["id"]),
                category,
                pre_snap,
                await _git_snapshot(),
                results,
                executed,
                skipped,
            )
            # 2026-09-11(session-78067 反馈#1): 零执行不得标记 applied ——
            # 原实现 plan 步骤全非法(非 dict)时 executed=0 仍 UPDATE applied,
            # 用户侧看到"已执行"但实际什么都没做(确认 1 次 + 1 分钟白等)。
            # 改为: 零执行 → 保持 approved(可修正 plan 后重试), 返回明确 error。
            if executed == 0 and skipped:
                await conn.execute(
                    "UPDATE optim_log SET result=$2, reviewed_at=now() "
                    "WHERE id=$1",
                    int(optim_id),
                    result,
                )
                return ToolResult(
                    output="",
                    error=(
                        f"optim #{row['id']} 零执行: plan 无有效可执行步骤"
                        f"(跳过 {len(skipped)} 步)。已保持 approved 状态, "
                        "请修正 plan(每步需为 dict 且 tool 在 "
                        "code_execution/file_write/file_read 白名单)后重试。\n"
                        + "跳过明细: " + "; ".join(skipped[:5])
                    ),
                )
            await conn.execute(
                "UPDATE optim_log SET status='applied', result=$2, reviewed_at=now() "
                "WHERE id=$1",
                int(optim_id),
                result,
            )
            return ToolResult(output=result)

        # ── 无 plan: 回退低风险 category 路径(保留旧模拟行为) ────────────
        if category not in LOW_RISK_ACTIONS and category not in ("context",):
            return ToolResult(
                output="",
                error=(
                    f"category={category} 无 plan 且不在自动执行白名单 "
                    f"({sorted(LOW_RISK_ACTIONS)})"
                ),
            )
        result = (
            f"已执行优化 #{row['id']} [{category}]: "
            f"{row['proposal'][:80]}...\n"
            f"(无 plan, 仅记录执行摘要)"
        )
        result += "\n\n" + _format_receipt(
            int(row["id"]), category, pre_snap, await _git_snapshot(), [], 0, []
        )
        await conn.execute(
            "UPDATE optim_log SET status='applied', result=$2, reviewed_at=now() "
            "WHERE id=$1",
            int(optim_id),
            result,
        )
        return ToolResult(output=result)
    except Exception as e:  # noqa: BLE001
        return ToolResult(output="", error=f"apply_optim failed: {e}")
    finally:
        if conn is not None:
            await conn.close()


async def _subagent_status_handler(
    args: dict, ctx: Any | None = None, **kwargs: Any
) -> ToolResult:
    """查询所有会话最近的子代理委派状态(成功/取消/失败/超时)。

    2026-08-13 修复(问题3 第一环): 全局智能体此前无跨会话子任务查询工具,
    "调查子任务取消原因连事件都找不到"。本工具打通 subagents 表查询。

    Args:
        since_hours: 最近 N 小时(默认 24)。
        status: 可选过滤(cancelled/failed/succeeded/running)。
        limit: 返回条数上限(默认 50)。
    """
    conn = None
    try:
        from collections import Counter

        from private_agent.storage import db

        conn = await db.connect()
        since_hours = float(args.get("since_hours", 24))
        status = args.get("status")
        limit = int(args.get("limit", 50))
        if status:
            rows = await conn.fetch(
                """
                SELECT id, session_id, status, error, tool_calls,
                       created_at, started_at, finished_at
                FROM subagents
                WHERE created_at > now() - make_interval(hours => $1)
                  AND status = $2
                ORDER BY id DESC LIMIT $3
                """,
                since_hours, str(status), limit,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT id, session_id, status, error, tool_calls,
                       created_at, started_at, finished_at
                FROM subagents
                WHERE created_at > now() - make_interval(hours => $1)
                ORDER BY id DESC LIMIT $2
                """,
                since_hours, limit,
            )
        if not rows:
            return ToolResult(output=f"(最近 {since_hours}h 无子代理委派记录)")
        cnt = Counter(r["status"] for r in rows)
        dist = ", ".join(f"{k}={v}" for k, v in cnt.items())
        lines = [f"最近 {since_hours}h 共 {len(rows)} 条子代理记录, 状态分布: {dist}"]
        for r in rows:
            lines.append(
                f"- #{r['id']} session={r['session_id']} status={r['status']} "
                f"tool_calls={r['tool_calls']} error={r['error'] or '-'} "
                f"started={r['started_at']} finished={r['finished_at']}"
            )
        return ToolResult(output="\n".join(lines))
    except Exception as e:  # noqa: BLE001
        return ToolResult(output="", error=f"subagent_status failed: {e}")
    finally:
        if conn is not None:
            await conn.close()


async def _session_events_handler(
    args: dict, ctx: Any | None = None, **kwargs: Any
) -> ToolResult:
    """查询指定会话的 react_events 事件流(跨会话, 全局智能体可查任意会话)。

    2026-08-13 修复(问题3 第一环): 让全局智能体"回放"任意会话的事件,
    定位子任务取消/超时/报错的真实原因。

    Args:
        session_id: 会话 id(必填)。
        event_type: 可选过滤(subagent/error/tool_error/tool_result/final 等)。
        limit: 返回条数上限(默认 100)。
    """
    session_id = args.get("session_id")
    if session_id is None:
        return ToolResult(output="", error="session_id required")
    conn = None
    try:
        from private_agent.storage import db

        conn = await db.connect()
        event_type = args.get("event_type")
        limit = int(args.get("limit", 100))
        if event_type:
            rows = await conn.fetch(
                """
                SELECT id, turn, event_type, payload, created_at
                FROM react_events
                WHERE session_id = $1 AND event_type = $2
                ORDER BY id DESC LIMIT $3
                """,
                int(session_id), str(event_type), limit,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT id, turn, event_type, payload, created_at
                FROM react_events
                WHERE session_id = $1
                ORDER BY id DESC LIMIT $2
                """,
                int(session_id), limit,
            )
        if not rows:
            return ToolResult(output=f"(session {session_id} 无匹配事件)")
        lines = [f"session {session_id} 共 {len(rows)} 条事件(倒序):"]
        for r in rows:
            payload = r["payload"]
            if isinstance(payload, str):
                snippet = payload[:140]
            else:
                snippet = str(payload)[:140]
            lines.append(
                f"- [{r['event_type']}] turn={r['turn']} {snippet} "
                f"(at {r['created_at']})"
            )
        return ToolResult(output="\n".join(lines))
    except Exception as e:  # noqa: BLE001
        return ToolResult(output="", error=f"session_events failed: {e}")
    finally:
        if conn is not None:
            await conn.close()


# 工具注册表(monitor 会话专属白名单, 由 skills/loader 或 main.py 装配)
MONITOR_TOOLS: list[ToolDef] = [
    ToolDef(
        name="system_metrics_query",
        description=(
            "查询系统历史性能指标(CPU/内存/WS连接/会话token/工具失败率)。"
            "用于主智能体分析系统状态, 支持按指标名/时间范围/会话过滤。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "指标名列表(可选, 空=全部)",
                },
                "since_hours": {
                    "type": "number",
                    "description": "最近 N 小时(默认 24)",
                },
                "session_id": {"type": "integer", "description": "会话过滤(可选)"},
                "limit": {"type": "integer", "description": "返回条数上限"},
            },
        },
        handler=_system_metrics_query_handler,
        is_kernel=False,
        safety_level="none",
    ),
    ToolDef(
        name="system_status",
        description="即时采集一次当前系统状态(CPU/内存/连接数等), 不依赖历史快照。",
        parameters_schema={"type": "object", "properties": {}},
        handler=_system_status_handler,
        is_kernel=False,
        safety_level="none",
    ),
    ToolDef(
        name="optim_plan",
        description=(
            "提交系统优化建议到审批列表(optim_log, 状态 pending)。"
            "主智能体分析发现可优化点时调用, 用户审批后执行。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "proposal": {"type": "string", "description": "优化建议文本(必填)"},
                "category": {
                    "type": "string",
                    "description": "类别: context/tool/model/memory/performance",
                },
                "plan": {
                    "type": "array",
                    "description": "结构化执行步骤(可选)",
                },
            },
            "required": ["proposal"],
        },
        handler=_optim_plan_handler,
        is_kernel=False,
        safety_level="none",
    ),
    ToolDef(
        name="apply_optim",
        description=(
            "执行一条已批准(approved)的优化方案: 按 plan 真执行白名单动作"
            "(code_execution/file_write/file_read), 会触发权限确认。"
            "plan 内步骤不再单独确认(已由本确认覆盖)。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "optim_id": {"type": "integer", "description": "optim_log id(必填)"},
            },
            "required": ["optim_id"],
        },
        handler=_apply_optim_handler,
        is_kernel=False,
        safety_level="elevated",  # 触发 WS 60s 权限确认
    ),
    ToolDef(
        name="subagent_status",
        description=(
            "查询所有会话最近的子代理委派状态(成功/取消/失败/超时)。"
            "用于全局智能体发现其他对话中子任务被取消/超时的异常, "
            "支持按时间范围/状态过滤。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "since_hours": {
                    "type": "number",
                    "description": "最近 N 小时(默认 24)",
                },
                "status": {
                    "type": "string",
                    "description": "状态过滤: cancelled/failed/succeeded/running",
                },
                "limit": {"type": "integer", "description": "返回条数上限(默认 50)"},
            },
        },
        handler=_subagent_status_handler,
        is_kernel=False,
        safety_level="none",
    ),
    ToolDef(
        name="session_events",
        description=(
            "查询指定会话的 react_events 事件流(跨会话, 可查任意会话)。"
            "用于全局智能体回放某次对话的事件, 定位子任务取消/工具超时/报错"
            "的真实原因。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "session_id": {"type": "integer", "description": "会话 id(必填)"},
                "event_type": {
                    "type": "string",
                    "description": (
                        "事件类型过滤: subagent/error/tool_error/tool_result/"
                        "final/tool_confirmation_required 等"
                    ),
                },
                "limit": {"type": "integer", "description": "返回条数上限(默认 100)"},
            },
            "required": ["session_id"],
        },
        handler=_session_events_handler,
        is_kernel=False,
        safety_level="none",
    ),
]
