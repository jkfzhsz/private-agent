"""蓝图 §2.15 Python Sidecar 启动入口 (§2.2 uvicorn+asyncio).

集成 /health 控制面、/ws 数据面,端口与日志由 config.yaml 驱动(蓝图 §9.13)。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timedelta

from fastapi import Depends, FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from private_agent.api import admin, eval, files
from private_agent.config import loader
from private_agent.core.checkpoint import CheckpointManager
from private_agent.core.context_manager import ContextManager, FrozenHashMismatchError
from private_agent.core.react_loop import ReactLoop
from private_agent.core.reflection import ReflectionEngine
from private_agent.eval.online_failure_collector import OnlineFailureCollector
from private_agent.eval.repos import ReviewQueueRepo
from private_agent.memory.manager import MemoryManager
from private_agent.memory.memories_repo import MemoriesRepo
from private_agent.observability.logging import setup_logger
from private_agent.security.auth import ensure_admin_token, require_admin
from private_agent.skills.evolution_repo import EvolutionRepo
from private_agent.storage import db, ws_offset

app = FastAPI(title="Private Agent Sidecar", version="0.1.0")

# ── `-m` 启动的模块身份归一(2026-12-03) ──────────────────────────────────
# `python -m private_agent.main` 会让本模块以 `__main__` 身份执行, 而
# sys.modules 里**没有** `private_agent.main` 条目。于是任何
# `from private_agent.main import app` 都会**重新执行整个文件**, 造出一个
# 没跑 lifespan 的空白 app —— 跨模块读 `app.state` 静默拿到 None。
# 这里把本模块登记到 `private_agent.main` 名下, 使两种启动方式的后续
# import 都命中同一个模块对象, 从根上消除双份。
if __name__ == "__main__":
    import sys as _sys

    _sys.modules.setdefault("private_agent.main", _sys.modules[__name__])


def get_app() -> FastAPI:
    """取**正在运行**的 app 实例 —— 跨模块访问 `app.state` 时必须走这里。

    坑(2026-12-03 实测证实): PA 以 `python -m private_agent.main` 启动,
    此时本模块以 `__main__` 身份执行, `sys.modules` 里**没有**
    `private_agent.main` 条目。之后任何 `from private_agent.main import app`
    都会**重新执行本文件**, 产生一个**第二个 app**: 它是空白的 —— 没跑
    lifespan, `state` 里什么都没有。

    症状极隐蔽: `/ws`、prompt 注入等在 `__main__` 内直接引用 `app` 的代码
    工作正常; 而跨模块 import 的代码读到 `None` 后静默降级, 不报错。
    2026-12-01 的 `/admin/metrics/summary` 返回"(指标采集器未启动)"、
    监控工具报 "metrics collector not initialized" 均为此因。

    上面的 `sys.modules` 登记已从根上消除双份; 本函数是第二道防线 ——
    兼容"模块被显式 reload"或插件式加载等边界。

    最小复现见 `backend/logs/mtest/`(gitignore)。
    """
    import sys

    main_mod = sys.modules.get("__main__")
    if main_mod is not None and getattr(main_mod, "__file__", None) == __file__:
        running = getattr(main_mod, "app", None)
        if running is not None:
            return running
    # 非 -m 启动(测试/被 import)时, 本模块的 app 就是运行实例
    return app

# ── 阶段二批次 1: CORS 白名单收窄(审查 A.3.10/B.2.1) ──────────────────────────
# 原 allow_origins=["*"] 全开 → 白名单(config security.cors.allow_origins 可覆盖)
_DEFAULT_CORS_ORIGINS = [
    "http://localhost:5173",   # vite dev 默认端口
    "http://127.0.0.1:5173",
    "http://localhost:4173",   # vite preview
    "http://127.0.0.1:4173",
    "app://.",                 # Electron 生产(file:// 场景 origin 为 app://.)
]


def _cors_origins() -> list[str]:
    """CORS 白名单: config security.cors.allow_origins > 默认本机 dev 端口。"""
    try:
        origins = loader.load_config().get("security", {}).get("cors", {}).get(
            "allow_origins"
        )
        if origins:
            return list(origins)
    except Exception:  # noqa: BLE001
        pass
    return list(_DEFAULT_CORS_ORIGINS)


def _cors_dev_regex() -> str | None:
    """dev 模式放宽: PA_ENV=dev(vite 端口占用自动切换 5174 等)或 config 显式
    dev_wildcard=true 时, 放行 localhost/127.0.0.1 任意端口。"""
    if os.environ.get("PA_ENV") == "dev":
        return r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
    try:
        cfg = loader.load_config().get("security", {}).get("cors", {})
        if cfg.get("dev_wildcard", False):
            return r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
    except Exception:  # noqa: BLE001
        pass
    return None


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_origin_regex=_cors_dev_regex(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "X-Admin-Token", "Authorization"],
)

# 阶段二批次 1: admin/eval 控制面统一挂鉴权(router 级单点生效;
# 独立 app 的单元测试不受影响, 生产入口 main.app 全量保护)
# 2026-08-04 修复: files.router 不再挂 require_admin —— /files/outputs/* 是
# 纯产物读取(壁纸/预览图), 前端 <img>/<video> src 直连不带 X-Admin-Token,
# 整体鉴权导致壁纸 401 永远加载失败; 该路由无写/删操作, 公开可读可接受。
app.include_router(admin.router, dependencies=[Depends(require_admin)])
app.include_router(eval.router, dependencies=[Depends(require_admin)])
app.include_router(files.router)

# B1 P1-2: 模块级仅持有 logger 句柄(无 handler),file_path 由 _on_startup / run_sidecar 延迟配置
_logger = logging.getLogger("private_agent.main")

# 2026-08-18(故障修复): run_turn 全局超时秒数 —— LLM/内部卡死时中断本轮,
# 释放会话锁(08-18 09:49 故障: run_turn 卡 9+ 分钟无日志, 重连 replay 永久
# 等锁 → "重连不上"; LLM 中转实测正常, 根因在 PA 无轮级超时)。
# 2026-08-18 21:25(全量回归误杀修复): wall-clock 240s 会把正常长任务
# (全量 pytest 回归等持续事件输出/工具执行)误判为卡死中断 —— 改为
# **idle 超时**: 仅当 N 秒内无任何事件(LLM/内部卡死, 09:49 故障场景)
# 才中断本轮。默认 180s, 可用环境变量 PA_RUN_TURN_IDLE_TIMEOUT 调整。
_RUN_TURN_IDLE_TIMEOUT = float(
    os.environ.get("PA_RUN_TURN_IDLE_TIMEOUT", "180")
)

_scheduler = None  # APScheduler 单例(startup 创建,shutdown 停止)

# 2026-09-11(session-85 断连诊断): 进程启动时刻(monotonic), 供 shutdown 日志
# 报告运行时长。判定规则见 _on_shutdown docstring。
_STARTED_MONO: float | None = None
# MCP 外轨工具管理器(进程级单例, 懒连接 + 缓存, shutdown 时关闭)
_mcp_manager = None  # type: ignore[assignment]
# V2 P1: per-session 运行锁(user_message 改 create_task 后防同会话并发 turn 冲突)
_session_locks: dict[int, "asyncio.Lock"] = {}
# 打断/停止: per-session 运行 task 集合(T-3 架构修订 P0-4 修复——
# 原单槽 dict 被并发 user_message 覆盖导致 cancel 打错目标)
def _rowcount(result) -> int:
    """解析 asyncpg execute() 状态串("UPDATE N")受影响行数(教训: 恒 False 比较)。"""
    try:
        return int(str(result).split()[-1])
    except (ValueError, IndexError):
        return 0


# 0.6.0 D-3(W10): mission spawn factory 注册表(session_id → runner_factory;
# 供 WS mission_control approve 后重启续跑)
_mission_spawn_factories: dict[int, Any] = {}

_session_tasks: dict[int, "set[asyncio.Task]"] = {}
# 2026-08-16(阶段2 反馈): per-session 当前 ReactLoop 实例引用 ——
# WS continue_iteration/stop_iteration 消息定位到挂起中的循环(迭代上限询问)
_session_loops: dict[int, "ReactLoop"] = {}
# V2 P1: per-session 权限确认管理器(蓝图 §5.12, tool_confirmation 消息 resolve)
_permission_managers: dict[int, "PermissionManager"] = {}
# V1.5 项-5: per-session 流程级暂停控制器(生成中挂起, 区别于 cancel 终止)
_pause_controls: dict[int, "_PauseController"] = {}


class _PauseController:
    """会话级流程暂停控制器(项-5)。

    暂停语义: 生成中用户点"暂停" → is_paused()=True + event 清空,
    ReactLoop 迭代开始检查时产出 turn_paused 并 await wait() 挂起;
    "继续" → is_paused()=False + event 置位, 挂起的循环继续。
    初始状态为"未暂停"(event 置位, wait() 立即返回)。
    """

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._event.set()  # 默认未暂停
        self._paused = False

    def is_paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        self._paused = True
        self._event.clear()

    def resume(self) -> None:
        self._paused = False
        self._event.set()

    async def wait(self) -> None:
        await self._event.wait()


def _get_pause_controller(session_id: int) -> _PauseController:
    """惰性创建会话级暂停控制器。"""
    ctrl = _pause_controls.get(session_id)
    if ctrl is None:
        ctrl = _PauseController()
        _pause_controls[session_id] = ctrl
    return ctrl


def _permission_confirm_timeout() -> float:
    """确认弹窗等待超时(秒): PA_CONFIRM_TIMEOUT env > config permission.confirm_timeout_sec > 默认 300。

    2026-09-11(session-78067 反馈#3): 原硬编码 60s 太短, 用户漏看/离开时
    fail-closed 拒绝 → 工具未执行、任务失败(本会话已两次踩坑)。改为可配置,
    默认拉长到 300s(5 分钟)给足反应窗口; 超时后的拒绝语义不变(安全边界)。
    """
    env = os.environ.get("PA_CONFIRM_TIMEOUT", "").strip()
    if env:
        try:
            return float(env)
        except ValueError:
            pass
    try:
        cfg = loader.load_config()
        return float(cfg.get("permission", {}).get("confirm_timeout_sec", 300.0))
    except Exception:  # noqa: BLE001
        return 300.0


def _get_permission_manager(session_id: int):
    """惰性创建会话级 PermissionManager(缓存确认结果按会话隔离)。"""
    global _permission_managers
    pm = _permission_managers.get(session_id)
    if pm is None:
        from private_agent.tools.permission_manager import PermissionManager

        pm = PermissionManager(timeout=_permission_confirm_timeout())
        _permission_managers[session_id] = pm
    return pm


async def _build_skill_permission_rules(conn, session_id: int, cfg: dict) -> list:
    """从会话锁定 Skill 的 manifest.permissions 构建权限规则(阶段三批次1/3)。

    映射(蓝图 §7.2 SkillPermissions + 阶段三 T3.1 细粒度 rules → 规则 DSL):
    - allow_file_write → allow:file_write + allow:file_read
    - allow_network → allow:http_request + allow:web_search
    - permissions.rules[].paths → allow:Tool(path 模式)(source=skill)
    - permissions.rules[].domains → allow:Tool(*domain*)(匹配 args.url)

    Returns:
        PermissionRule 列表(无锁定 Skill 或未声明 → 空列表)。
    """
    from private_agent.skills.loader import SkillLoader
    from private_agent.tools.permission import parse_rule

    locked_skill = await conn.fetchval(
        "SELECT locked_skill_name FROM sessions WHERE id = $1", session_id
    )
    if not locked_skill:
        return []
    try:
        loader = SkillLoader.from_cfg(cfg)
        skill = await loader.load(locked_skill, conn)
    except Exception:  # noqa: BLE001 - Skill 加载失败不阻塞权限链路
        return []
    perms = skill.manifest.permissions
    rules: list = []
    if perms.allow_file_write:
        rules.append(parse_rule("allow:file_write", source="skill"))
        rules.append(parse_rule("allow:file_read", source="skill"))
    if perms.allow_network:
        rules.append(parse_rule("allow:http_request", source="skill"))
        rules.append(parse_rule("allow:web_search", source="skill"))
    # T3.1: 细粒度规则声明 → 带 specifier 的 allow 规则
    for r in getattr(perms, "rules", []) or []:
        for path in r.paths or []:
            try:
                rules.append(
                    parse_rule(f"allow:{r.tool}({path})", source="skill")
                )
            except Exception:  # noqa: BLE001 - 单条非法规则跳过
                continue
        for domain in r.domains or []:
            try:
                rules.append(
                    parse_rule(f"allow:{r.tool}(*{domain}*)", source="skill")
                )
            except Exception:  # noqa: BLE001
                continue
    return rules


async def _sync_permission_manager(pm, conn, session_id: int, cfg: dict) -> None:
    """同步会话级权限模式与 Skill 规则(阶段三批次1 T1.2/T3.1)。

    - 模式变化时 set_mode(内部清缓存, 旧确认不再适用);
    - 规则每次重建, 仅变化时 set_rules(不频繁触发)。
    """
    mode = (
        await conn.fetchval(
            "SELECT permission_mode FROM sessions WHERE id = $1", session_id
        )
        or "default"
    )
    if mode != pm.mode:
        pm.set_mode(mode)
    rules = await _build_skill_permission_rules(conn, session_id, cfg)
    if rules != pm.rules:
        pm.set_rules(rules)


def _get_mcp_manager():
    """惰性初始化 MCPToolManager(避免 import 时产生循环依赖)。

    2026-08-23(skill_binding 语义重构): 改为引用 mcp_tools 模块级单例
    get_mcp_manager() —— main.py 与 mcp_browse 工具共享同一实例(双连接/双缓存)。
    """
    global _mcp_manager
    if _mcp_manager is None:
        from private_agent.tools.mcp_tools import get_mcp_manager

        _mcp_manager = get_mcp_manager()
    return _mcp_manager


def _build_adapter(cfg):
    """构造模型适配器(默认 FallbackChain,测试可 monkeypatch)。"""
    from private_agent.models.registry import build_fallback_chain
    return build_fallback_chain(cfg)


def _build_session_adapter(cfg, model_id: str | None):
    """按会话选择的模型构建 adapter(对话级模型选择)。

    - model_id 为空或 'auto' → fallback 链(自动模式, 可降级)
    - model_id 为具体 provider → 单模型 FallbackChain(手动模式, 锁定该模型,
      失败不降级, 直接报错提示)
    """
    from private_agent.models.base import FallbackChain
    from private_agent.models.registry import build_fallback_chain, get_adapter

    if not model_id or model_id == "auto":
        return build_fallback_chain(cfg)
    adapter = get_adapter(model_id, cfg)
    return FallbackChain([adapter])


def _build_contextual_adapter(cfg, model_id: str | None):
    """0.5.1(2026-08-10 双链架构): 构建按语境路由的 (text, vision) 双链。

    - 自动模式: text_chain(纯文本优先) / vision_chain(多模态优先),
      均未配置时回退 fallback_chain(向后兼容)。
    - 会话手动锁定: 锁定模型作为 text 链; 若锁定模型是多模态则同时作
      vision 链, 否则 vision 用 vision_chain(发图语境自动切换, 不锁死)。
    """
    from private_agent.models.base import FallbackChain
    from private_agent.models.registry import build_fallback_chain, get_adapter

    text_chain = build_fallback_chain(cfg, "text_chain")
    vision_chain = build_fallback_chain(cfg, "vision_chain")
    if not model_id or model_id == "auto":
        return text_chain, vision_chain
    locked = get_adapter(model_id, cfg)
    locked_vision = getattr(getattr(locked, "capability", None), "vision", False)
    vision = locked if locked_vision else vision_chain
    return FallbackChain([locked]), vision


def _build_compress_adapter(cfg):
    """构造压缩模型适配器(蓝图 §4.2,spec AC-7),测试可 monkeypatch。"""
    from private_agent.models.registry import build_compress_adapter
    return build_compress_adapter(cfg)


def _build_memory_manager(conn, cfg):
    """构造 MemoryManager(蓝图 §4.2-§4.5) —— 2026-09-07 抽取共享。

    供两处使用: ① _handle_user_message 每轮结束后的间隔提取;
    ② WebSocketDisconnect 会话结束提取(S4 接线, 此前 on_session_end
    全仓零调用, 会话结束提取路径从未生效)。
    react_events_insert 用 partial 绑定 conn —— 2026-08-19 修复前
    误传裸模块函数(需 conn 首参) → TypeError → turn_end 后崩溃误报
    user_message_failed。
    """
    from functools import partial

    from private_agent.storage.react_events import insert_react_event

    memories_repo = MemoriesRepo(conn)
    return MemoryManager(
        memories_repo=memories_repo,
        compress_adapter=_build_compress_adapter(cfg),
        react_events_insert=partial(insert_react_event, conn),
        extract_interval_turns=cfg.get("memory", {}).get(
            "extract_interval_turns", 8
        ),
        inject_limit=cfg.get("memory", {}).get("inject_limit", 10),
        inject_global_n=cfg.get("memory", {}).get(
            "inject_ratio", {}
        ).get("global", 2),
        eviction_max_active=cfg.get("memory", {}).get(
            "eviction", {}
        ).get("max_active_count", 200),
        eviction_min_importance=cfg.get("memory", {}).get(
            "eviction", {}
        ).get("min_importance_threshold", 0.3),
        eviction_expire_days=cfg.get("memory", {}).get(
            "eviction", {}
        ).get("expire_days", 30),
        archive_before_evict=bool(
            cfg.get("memory", {}).get("archive_before_evict", True)
        ),
        # ── 2026-10-11 记忆召回升级(A/B 档) ──────────────────────────
        # 类默认全为 0/关闭; 是否启用由 config.yaml 决定, 改配置即回滚。
        # 阈值校准依据 docs/next-phase-plan-2026-10-11-memory-recall-upgrade.md §二
        inject_diversity_cap=int(
            cfg.get("memory", {}).get("inject_diversity_cap", 0) or 0
        ),
        inject_diversity_threshold=float(
            cfg.get("memory", {}).get("inject_diversity_threshold", 0.55) or 0.55
        ),
        recall_per_turn_limit=int(
            (cfg.get("memory", {}).get("recall") or {}).get("per_turn_limit", 3) or 3
        ),
        merge_similarity_threshold=float(
            cfg.get("memory", {}).get("merge_similarity_threshold", 0.0) or 0.0
        ),
        todo_ttl_days=int(cfg.get("memory", {}).get("todo_ttl_days", 0) or 0),
        supersede_threshold=float(
            cfg.get("memory", {}).get("supersede_threshold", 0.0) or 0.0
        ),
    )


async def _session_end_memory_extract(conn, session_id: int) -> None:
    """会话结束(WS 断连)时补触发记忆提取(2026-09-07 S4 接线)。

    背景: on_session_end 此前全仓零调用; 真实会话平均仅 1.6~3.7 轮,
    间隔提取(每 8 轮)生产全库仅触发 3 次 → 自动提取管线空转。

    触发守卫: 距上次间隔提取的尾部轮次 ≥ 2 才提取 —— 1 轮短会话
    (office 的主体形态)提取价值低、且每会话一次 LLM 调用成本高;
    尾部 0/1 轮说明刚在 8 的倍数轮提取过或几乎无新内容。

    2026-10-26 A1 幂等守卫(生产取证: 10-25 sess 42693 六轮会话 46 分钟
    内触发 7 次全量提取、落库 78 条近重复记忆):
    原守卫只有 `max_turn % interval < 2` —— 长轮次期间前端 WS 周期断连
    重连时 max_turn 未推进, 该判据恒为假 → 每次断连都全量提取同一段
    对话, 提取模型反复产出同义记忆(语义近重复绕过 B-1 的 0.70 阈值)。
    新增两道守卫(叠加在原守卫之后, 零回归):
      ① 无新增轮次: max_turn - 上次提取时 turn < 2 → 跳过;
      ② 冷却期: 距上次提取 < memory.extract_cooldown_minutes(默认 30)
         → 跳过, 防同一段对话在短时间内被反复提取。
    判定用 SQL 计算时间差(EXTRACT EPOCH now()-created_at), 避免
    created_at 时区/naive 类型差异。

    失败静默(记日志), 不影响断连主流程。
    """
    try:
        row = await conn.fetchrow(
            "SELECT memory_enabled, locked_skill_name "
            "FROM sessions WHERE id = $1",
            session_id,
        )
        if not row or row["memory_enabled"] is False:
            return
        max_turn = int(
            await conn.fetchval(
                "SELECT COALESCE(MAX(turn), 0) FROM messages "
                "WHERE session_id = $1 AND role = 'user'",
                session_id,
            )
            or 0
        )
        cfg = await _load_cfg_with_runtime()
        interval = int(
            cfg.get("memory", {}).get("extract_interval_turns", 8)
        )
        if max_turn % max(1, interval) < 2:
            return

        # A1: 幂等守卫 —— 上次成功提取的轮次与时间(无记录则放行)
        cooldown_minutes = float(
            cfg.get("memory", {}).get("extract_cooldown_minutes", 30) or 0
        )
        try:
            last = await conn.fetchrow(
                "SELECT turn, "
                "EXTRACT(EPOCH FROM (now() - created_at)) AS age_sec "
                "FROM react_events "
                "WHERE session_id = $1 AND event_type = 'memory_extracted' "
                "ORDER BY id DESC LIMIT 1",
                session_id,
            )
        except Exception:  # noqa: BLE001 - 查询失败降级为放行(不阻断提取)
            last = None
        if last is not None:
            last_turn = int(last["turn"] or 0)
            if max_turn - last_turn < 2:
                # 无新增轮次(断连重连原场景) → 跳过
                return
            age_sec = float(last["age_sec"] or 0)
            if cooldown_minutes > 0 and age_sec < cooldown_minutes * 60:
                # 冷却期内(同一段对话被反复提取) → 跳过
                return

        mgr = _build_memory_manager(conn, cfg)
        await mgr.on_session_end(
            session_id=session_id,
            current_turn=max_turn,
            scope=row["locked_skill_name"],
        )
    except Exception:  # noqa: BLE001 - 提取失败不影响断连主流程
        _logger.exception(
            "session-end memory extract failed (session=%s)", session_id
        )


def _build_hook_runner(cfg):
    """构造 Hooks 调度器(阶段三批次2 B-1)。

    从 cfg['hooks'](config.yaml + config_runtime 合并)解析 HookConfig;
    空配置 → None(默认零回归)。mcp_tool 类型 hook 注入 MCP 调用回调。
    """
    from private_agent.core.hooks import HookRunner

    hooks = cfg.get("hooks") or []
    if not hooks:
        return None
    try:
        configs = HookRunner.configs_from_list(hooks)
    except Exception:  # noqa: BLE001 - 配置非法时禁用 hooks 不崩溃
        return None
    if not configs:
        return None
    mcp_call = None
    if any(c.type == "mcp_tool" for c in configs):
        async def _mcp_call(server: str, tool: str, payload: dict) -> dict:
            mgr = _get_mcp_manager()
            result = await mgr.call_tool(server, tool, payload)
            return {"result": result}

        mcp_call = _mcp_call
    return HookRunner(hooks=configs, mcp_call=mcp_call)


async def _get_supplementary_skill_names(conn, session_id: int) -> list[str]:
    """读取会话附加技能名列表(2026-08-12 Phase 2 多技能叠加)。"""
    rows = await conn.fetch(
        "SELECT skill_name FROM session_supplementary_skills "
        "WHERE session_id = $1 ORDER BY id",
        session_id,
    )
    return [r["skill_name"] for r in rows]


async def _resolve_harness_tool_descriptions(
    cfg: dict, session_id: int, conn
) -> dict:
    """A-1: 解析会话 harness 工具描述覆盖(供 ReactLoop schema 组装)。

    通道:
    - monitor 会话(无涯): agent-profile.json harness.tool_descriptions
    - 场景 skill 会话: skill.yaml harness.tool_descriptions(锁定 skill)
    - 无 harness 配置 → 返回空 dict(零回归, 描述与现状一致)

    Returns:
        {tool_name: description} 映射(未命中工具不受影响)。
    """
    try:
        session_kind = await conn.fetchval(
            "SELECT kind FROM sessions WHERE id = $1", session_id
        )
        if session_kind == "monitor":
            profile = _load_agent_profile_harness(cfg)
            if profile and profile.get("enabled", True):
                descs = profile.get("tool_descriptions") or {}
                if isinstance(descs, dict):
                    return dict(descs)
            return {}
        locked_skill = await conn.fetchval(
            "SELECT locked_skill_name FROM sessions WHERE id = $1",
            session_id,
        )
        if not locked_skill:
            return {}
        from private_agent.skills.loader import SkillLoader

        loader = SkillLoader.from_cfg(cfg)
        skill = await loader.load(locked_skill, conn)
        harness = skill.manifest.harness or {}
        if not harness.get("enabled"):
            return {}
        descs = harness.get("tool_descriptions") or {}
        return dict(descs) if isinstance(descs, dict) else {}
    except Exception:  # noqa: BLE001 - harness 解析失败零回归
        return {}


# 跨场景基础记忆工具: 不受 skill 白名单过滤(始终可用)。
# 2026-08-13 修复: memory_save 因不在各 skill.yaml 白名单被过滤, 用户反馈
# "工具列表没有 memory_save"。记忆写入/检索是跨场景基础能力(与 file_read/
# file_write 同级), 应始终可用 —— 此处作为白名单强约束的明确例外 union 豁免。
_ALWAYS_AVAILABLE_TOOLS = {"memory_save", "memory_search", "system_capabilities"}


def _ensure_scene_fallback_tools(tools: list) -> list:
    """场景会话工具池补 mcp_browse(按需访问兜底入口)。

    2026-11-01(P0, 见 docs/assess-2026-11-01-anchor-slimming.md):
    场景会话(子瞻/白圭/清和)此前**没有任何**「把工具装回来」的通道 ——
    MCP_MANAGER_TOOLS 只在 monitor 装配, 而选择器一旦让某工具落选、或某
    server 未装配, 模型就永久看不见它(代码里无 tool_discover 机制)。

    仅下放 mcp_browse, **不放开 mcp_server_add**(后者是改配置的写操作):
      action=list           → 已启用 server 的工具索引(可发现)
      action=exec           → 直接调用某工具, 定义不进上下文(零 schema 开销)
      action=assemble/remove → 装回/移除(走既有权限确认通道)

    幂等: 已在池中则不重复追加。调用点须放在 frozen_tools 之后 ——
    mcp_browse 不进 frozen_tools, 不参与 frozen_hash, 无冻结区重建影响。

    Args:
        tools: 当前会话已装配的工具列表。

    Returns:
        原列表(已含 mcp_browse)或追加后的新列表。
    """
    from private_agent.tools.builtins.mcp_config_manager import MCP_BROWSE_TOOL

    if any(getattr(t, "name", None) == MCP_BROWSE_TOOL.name for t in tools):
        return tools
    return [*tools, MCP_BROWSE_TOOL]


async def _get_frozen_tools(cfg, session_id: int, conn):
    """内置工具按 skill 白名单过滤(与 activate_skill 完全同源)。

    用于 ContextManager 的 Frozen Zone hash 计算——MCP 工具属运行时扩展,
    不参与锁定 hash, 保证 activate 时与 WS 处理时 hash 一致。

    - session 未 activate → 全部内置工具
    - session 已 activate → skill manifest.dependencies.tools 白名单过滤(AC-3)
    - 2026-08-12 Phase 2: 附加技能工具白名单取并集(主技能 ∪ 附加技能)
    """
    from private_agent.skills.loader import SkillLoader
    from private_agent.tools.builtins import register_all_builtins
    from private_agent.tools.registry import ToolRegistry

    registry = ToolRegistry()
    register_all_builtins(registry)

    locked_skill = await conn.fetchval(
        "SELECT locked_skill_name FROM sessions WHERE id = $1",
        session_id,
    )
    if not locked_skill:
        # 未激活主技能: 附加技能单独存在时仅附加技能白名单
        supp = await _get_supplementary_skill_names(conn, session_id)
        if not supp:
            return registry.list_tools()
        whitelist: set[str] = set()
        loader = SkillLoader.from_cfg(cfg)
        for sname in supp:
            try:
                skill = await loader.load(sname, conn)
                whitelist.update(
                    t.name for t in skill.manifest.dependencies.tools if t.enabled
                )
            except Exception:  # noqa: BLE001
                continue
        whitelist |= _ALWAYS_AVAILABLE_TOOLS
        return registry.list_tools_for_session(sorted(whitelist))

    loader = SkillLoader.from_cfg(cfg)
    skill = await loader.load(locked_skill, conn)
    whitelist = {t.name for t in skill.manifest.dependencies.tools if t.enabled}
    # 2026-08-12 Phase 2: 附加技能白名单并集
    supp = await _get_supplementary_skill_names(conn, session_id)
    for sname in supp:
        try:
            s = await loader.load(sname, conn)
            whitelist.update(t.name for t in s.manifest.dependencies.tools if t.enabled)
        except Exception:  # noqa: BLE001
            continue
    whitelist |= _ALWAYS_AVAILABLE_TOOLS
    return registry.list_tools_for_session(sorted(whitelist))


async def _get_tools(cfg, session_id: int, conn):
    """获取工具列表: 内置白名单(frozen 同源) + MCP 外轨(按 skill 绑定过滤)。

    流畅度优化(方向一): MCP server 按当前会话 skill 的绑定列表装配
    (config tools.mcp.skill_binding), 未绑定的 server 不装配 —— 工具池
    从 231 收敛到 skill 相关子集; 每轮再由 ToolSelector 选 top-N 注入模型。

    B-1(2026-08-15): compress_now 工具按 config context.compression.
    compress_now_tool 条件注册(默认 false = 不注册, 零回归)。

    - frozen_tools 供 ContextManager hash 锁定(与 activate 一致)
    - 全部工具供 ReactLoop 调用(内置 + mcp__ 前缀工具)
    """
    frozen_tools = await _get_frozen_tools(cfg, session_id, conn)
    # skill → MCP server 绑定(会话锁定 skill 决定装配哪些 MCP)
    server_ids: list[str] | None = None
    try:
        skill_name = await conn.fetchval(
            "SELECT locked_skill_name FROM sessions WHERE id = $1",
            session_id,
        )
        if skill_name:
            binding = (
                cfg.get("tools", {}).get("mcp", {}).get("skill_binding", {}) or {}
            )
            bound = binding.get(skill_name)
            if bound is not None:
                server_ids = list(bound)
    except Exception:
        server_ids = None
    mcp_tools = await _get_mcp_manager().get_tools(cfg, server_ids)
    tools = frozen_tools + mcp_tools
    # B-1: compress_now 工具条件注册(不进 frozen_tools → 不影响 frozen hash)
    comp_cfg = cfg.get("context", {}).get("compression", {})
    if comp_cfg.get("compress_now_tool"):
        from private_agent.tools.builtins.compress_now import COMPRESS_NOW_TOOL

        if not any(t.name == "compress_now" for t in tools):
            tools = [*tools, COMPRESS_NOW_TOOL]
    return tools


# 项目优化(Hermes SOUL.md 借鉴): 稳定身份层, 永远在 system prompt 首位。
# 单文件静态定义, 跨会话一致; config context.identity 可覆盖。
_DEFAULT_IDENTITY = (
    "你是 Private Agent —— 运行在用户本机的个人桌面智能体。\n"
    "协作规则:\n"
    "1. 提建议时给出明确选项 + 理由, 不要列开放式菜单。\n"
    "2. 安全明确的任务直接执行再汇报, 不先请示; 危险/不可逆操作先确认。\n"
    "3. 回答基于证据、结构清晰、没有废话; 不确定时明确承认。\n"
    "4. 使用与用户一致的语言交流。"
)


def _identity_prompt(cfg: dict) -> str:
    """构造身份段(SOUL 层): config 覆盖 > 内置默认。"""
    configured = (cfg.get("context", {}) or {}).get("identity", "")
    return (configured or _DEFAULT_IDENTITY).strip()


async def _monitor_system_prompt(cfg, session_id: int, conn):
    """0.5.0 P3: 主智能体(monitor)专属系统提示词 + 实时指标摘要注入。

    读取 skills/monitor/system_prompt.md, 末尾附加最近指标摘要
    (collector.latest_summary), 让主智能体会话启动即感知系统状态。

    A-1(2026-08-15): 追加 [Scene Profile] 块 —— harness 经 agent-profile.json
    (MONITOR_SCENE_PROFILE + harness.tool_descriptions 关联)。无 harness
    配置 → 行为不变(零回归)。
    """
    from pathlib import Path

    # monitor 提示词文件(内置, 非 skill.yaml 驱动)
    prompt_path = Path(__file__).resolve().parents[2] / "skills" / "monitor" / "system_prompt.md"
    try:
        base = prompt_path.read_text(encoding="utf-8")
    except OSError:
        base = "你是系统监控与优化者(monitor)。"
    # 追加实时指标摘要(注入上下文, 供模型分析)
    try:
        collector = getattr(app.state, "metrics_collector", None)
        if collector is not None:
            summary = await collector.latest_summary(conn, since_hours=1.0)
            if summary:
                base = f"{base}\n\n{summary}"
    except Exception:  # noqa: BLE001 - 指标摘要注入失败不影响提示词
        pass
    # A-1: [Scene Profile] 块注入(monitor 通道 = agent-profile.json harness)
    try:
        from private_agent.skills.harness import (
            MONITOR_SCENE_PROFILE,
            build_scene_profile_block,
        )

        profile = _load_agent_profile_harness(cfg)
        if profile and profile.get("enabled", True):
            block = build_scene_profile_block(MONITOR_SCENE_PROFILE)
            if block:
                base = f"{base}\n\n{block}"
    except Exception:  # noqa: BLE001 - harness 注入失败不影响提示词
        pass
    return base


def _load_agent_profile_harness(cfg: dict) -> dict | None:
    """读取 agent-profile.json 的 harness 段(A-1, monitor 通道)。

    agent-profile.json 位置: ${PA_USER_DATA}/agent-profile.json(与 admin
    API _agent_profile_path 同源); PA_USER_DATA 未设置 → 回退 WORKSPACE。
    文件不存在 / 无 harness 段 / JSON 损坏 → 返回 None(零回归)。
    """
    try:
        import json as _json
        import os as _os
        from pathlib import Path as _Path

        root = _os.path.expandvars(
            _os.environ.get("PA_USER_DATA", "")
        ).strip()
        if not root:
            root = _os.path.expandvars(_os.environ.get("WORKSPACE", "")).strip()
        if not root:
            return None
        p = _Path(root) / "agent-profile.json"
        if not p.exists():
            return None
        data = _json.loads(p.read_text(encoding="utf-8"))
        harness = data.get("harness")
        return harness if isinstance(harness, dict) else None
    except Exception:  # noqa: BLE001 - 读取失败返回 None(零回归)
        return None


async def _get_system_prompt(cfg, session_id: int, conn):
    """获取系统提示词(测试可 monkeypatch)。

    - session 未 activate (locked_skill_name IS NULL) → 返回默认提示词(M1 行为)
    - session 已 activate → 返回锁定 skill 的 system_prompt(模板替换 + 少样本,
      与 activate_skill 生成完全一致,保证 Frozen Zone hash 稳定,AC-3)
    - V2 P2: 追加 MCP 工具速查指南(按 server 分类的工具名清单, 帮助模型
      选对工具; 完整 schema 已在 tools 字段)。注意: 该文本变化会改变
      frozen_hash → 旧会话走 replace_frozen_zone 自动重建(已有机制)。
    """
    from private_agent.skills.example_loader import ExampleLoader
    from private_agent.skills.loader import SkillLoader
    from private_agent.skills.manager import SkillManager
    from private_agent.tools.builtins import register_all_builtins
    from private_agent.tools.mcp_tools import build_tools_guide
    from private_agent.tools.registry import ToolRegistry

    # 0.6.0 P1 会议室: 一次取回 locked_skill/kind/room_meta/workspace。
    # room_meta 供下方「会议室约定」注入使用(房间会话与其成员子会话均非空,
    # 其余会话为 NULL → 零影响); 合并查询避免为房间场景多打一次往返。
    sess_row = await conn.fetchrow(
        "SELECT locked_skill_name, kind, room_meta, workspace "
        "FROM sessions WHERE id = $1",
        session_id,
    )
    locked_skill = sess_row["locked_skill_name"] if sess_row is not None else None
    # 0.5.0 P3: monitor 会话(主智能体) → 专属监控提示词
    session_kind = sess_row["kind"] if sess_row is not None else None
    if session_kind == "monitor":
        # 2026-08-13 fix: _monitor_system_prompt 是 async, 此前缺 await →
        # base_prompt 变成 coroutine repr, monitor 会话(无涯)系统提示词损坏
        # (session-35 导出可见 "<coroutine object _monitor_system_prompt>")
        base_prompt = await _monitor_system_prompt(cfg, session_id, conn)
    elif not locked_skill:
        base_prompt = "You are a helpful assistant."
    else:
        loader = SkillLoader.from_cfg(cfg)
        skill = await loader.load(locked_skill, conn)
        registry = ToolRegistry()
        register_all_builtins(registry)
        mgr = SkillManager(
            loader=loader,
            example_loader=ExampleLoader.from_cfg(cfg),
            tool_registry=registry,
        )
        base_prompt = await mgr.build_system_prompt(
            skill, locked_skill, session_id, conn
        )

    # 2026-08-12 Phase 2: 附加技能 system_prompt 合并(多技能叠加)。
    # 只注入精简段(核心指令 + 工具说明), 不注入完整模板/少样本, 防 prompt 过长。
    supp_names = await _get_supplementary_skill_names(conn, session_id)
    if supp_names:
        loader = SkillLoader.from_cfg(cfg)
        sections: list[str] = []
        for sname in supp_names:
            try:
                s = await loader.load(sname, conn)
                display = (
                    s.manifest.display_name or s.manifest.scene_name or s.name
                )
                prompt = s.system_prompt.strip()
                # 精简: 取前 1200 字符作为核心指令(技能自身模板变量未替换,
                # 附加技能通常无需会话级变量)
                snippet = prompt[:1200]
                sections.append(
                    f"### 附加技能「{display}」({s.name})\n{snippet}"
                )
            except Exception:  # noqa: BLE001
                continue
        if sections:
            base_prompt += (
                "\n\n---\n\n# 附加技能(按需使用以下能力, 与主技能互不冲突)\n\n"
                + "\n\n".join(sections)
            )

    # V2 P2: MCP 工具速查指南(读已装配的 tools cache, 不重复连接)
    # 项目优化(Hermes SOUL.md 借鉴): 身份段置于 system prompt 最前
    identity = _identity_prompt(cfg)
    if identity:
        base_prompt = f"{identity}\n\n{base_prompt}"
    # 0.5.1 B+C(蒋先生反馈 2026-08-09): 文件落地约定 + 决策输出约束。
    # 所有会话统一注入: ①LLM 明确"工作区/uploads/沙箱目录"约定, 不再猜路径;
    # ②需要用户决策时选项必须写入可见回复(禁止只写推理中 → 用户看不到)。
    # 注意: 文本变化改变 frozen_hash → 旧会话 replace_frozen_zone 自动重建。
    try:
        ws_root = os.path.expandvars(
            str(cfg.get("system", {}).get("workspace_root", ""))
        )
        # 多模态能力声明(蒋先生反馈 2026-08-09): 链上存在 multimodal 模型时
        # 告知 AI 具备图片识别, 避免主动否认"没有图片识别功能"。
        # 2026-09-29(P5-1 看链不看字典): 原判定扫描 providers 字典的
        # `multimodal` 字段 —— 与真实装配脱钩(曾因漏判 enabled 而对已禁用的
        # glm-vision 谎报能力, 是 AI 自我分析误判视觉能力、误导用户实测的
        # 直接原因)。现改为**按 vision_chain 的实际解析结果**判定:
        # build_fallback_chain 会自动过滤 disabled/deleted, 且 vision_chain
        # 未配置/为空时回退 fallback_chain —— 与发图轮的真实行为完全一致。
        vision_note = ""
        try:
            from private_agent.models.registry import build_fallback_chain

            if build_fallback_chain(cfg, "vision_chain").has_vision:
                vision_note = (
                    "\n- 你具备图片识别能力(已配置多模态模型)。用户粘贴/上传图片时"
                    "你会收到图片内容, 请直接识别并回答, 不要说'无法处理图片'。"
                )
        except Exception:  # noqa: BLE001
            pass
        runtime_guidelines = (
            f"\n\n[运行时约定]\n"
            f"- 工作区根目录: {ws_root or '(未配置)'}(所有会话共享)。"
            f"沙箱代码执行目录: {ws_root}/.sandbox/{{session_id}};"
            f"用户上传的文件统一存放: {ws_root}/uploads/。"
            f"当用户说\"文件在工作区/已解压/上传了\"时, 先检查上述两个目录, "
            f"找不到再请用户把文件放入 uploads/ 或 .sandbox/{{session_id}}, "
            f"不要猜测其他任意路径。\n"
            f"- 用户上传/粘贴了文件(图片/文档/压缩包)时, 必须读取其真实内容: "
            f"图片直接识别(你会收到图像), 文档/代码用 file_read 读取(大文件分块), "
            f"压缩包先解压再读; 禁止仅凭文件名/路径推测内容, 也禁止声称"
            f"\"只能看到路径\"/\"无法读取文件\"。\n"
            f"- 记忆与知识调用规则(2026-08-10 蒋先生确认):\n"
            f"  写入: 用户说\"记住/记录/保存\"某事 → 用 memory_save 写入原生"
            f"记忆(PG, scope 按当前场景, 全局偏好用 global), 用户明确要求时"
            f"同步写入记忆宫殿; 用户说\"整理/归档/建立知识\" → 以记忆宫殿为主。\n"
            f"  调取: ① 回忆习惯/偏好/概况(如\"我说过/我要求过/我习惯\") → "
            f"原生记忆(自动注入 + memory_search); ② 精确历史分析/报告/复盘"
            f"(含具体数字/日期/事件, 如投资复盘、持仓回顾) → 必须先主动检索"
            f"记忆宫殿(mempalace), 写报告/复盘前必查, 防止遗漏关键历史; "
            f"③ 领域知识/规则/框架(如\"什么是/规则/政策/理论\") → "
            f"search_knowledge 场景知识库。\n"
            f"  降级: memory_search 无结果时, 自动升级检索记忆宫殿; "
            f"分析/报告类任务优先记忆宫殿(宁可多调, 不可漏关键历史)。\n"
            f"- 需要用户决策(方案选择/确认/提问)时, 必须把选项与问题完整写入"
            f"你的可见回复, 禁止只写在推理过程(reasoning)中; "
            f"明确等待用户回答后再继续。{vision_note}"
        )
        base_prompt = f"{base_prompt}{runtime_guidelines}"
    except Exception:  # noqa: BLE001
        _logger.warning("runtime guidelines injection failed", exc_info=True)
    # 2026-12-13: 常驻注入「交付与安全规范」——来源 = skill_lessons 存量处置中
    # 判定"转常驻"的 18 条（spec §4.3 / §4.4）。这类规范十次有八次想不起要检索，
    # 靠 recall 必然失效，故常驻。内容在 config/prompt_segments/delivery_and_safety.md，
    # 改规则不必改代码；注入失败静默（绝不阻断会话）。
    try:
        from private_agent.core.prompt_segments import load_delivery_and_safety

        delivery_rules = load_delivery_and_safety()
        if delivery_rules:
            base_prompt = f"{base_prompt}\n\n---\n\n{delivery_rules}"
    except Exception:  # noqa: BLE001
        _logger.warning("delivery rules injection failed", exc_info=True)
    # 0.6.0 P1 会议室(W3): 注入「会议室约定」——共享目录分工(artifacts/ 放产物、
    # notes/ 记交接)与主持人/成员各自职责。触发条件 = room_meta 非空:
    #   · kind='room' → 主持人视角(统筹 / 委派角色 / 收口复用上游产物);
    #   · kind='sub'  → 成员视角(只讲"写哪里 / 读哪里", 与成员自身场景人格
    #     零冲突, 避免成员擅自发起委派)。
    # 非房间会话 room_meta 为 NULL → 完全零影响(零回归)。
    try:
        from private_agent.core import room as room_core

        room_meta = (
            room_core.parse_room_meta(sess_row["room_meta"])
            if sess_row is not None
            else {}
        )
        if room_meta:
            room_contract = room_core.build_room_contract(
                goal=str(room_meta.get("goal") or ""),
                host_role=str(room_meta.get("host_role") or ""),
                members=list(room_meta.get("members") or []),
                room_dir=str(
                    (sess_row["workspace"] if sess_row is not None else "") or ""
                ),
                self_role=str(locked_skill or ""),
                is_host=session_kind == room_core.ROOM_KIND,
            )
            if room_contract:
                base_prompt = f"{base_prompt}\n\n{room_contract}"
    except Exception:  # noqa: BLE001
        _logger.warning("room contract injection failed", exc_info=True)
    try:
        servers = cfg.get("tools", {}).get("mcp", {}).get("servers", [])
        guide = build_tools_guide(_get_mcp_manager(), servers)
        if guide:
            return f"{base_prompt}\n\n{guide}"
    except Exception:  # noqa: BLE001
        _logger.exception("mcp tools guide build failed")
    return base_prompt


@app.get("/")
async def root() -> dict[str, str]:
    """根路由(健康检查占位)。"""
    return {"status": "sidecar_running"}


#: 启动期收集的配置一致性告警(P4-3: 如多处 PA_MASTER_KEY 不一致)。
#: 经 /health 的 warnings 字段对外暴露; status 语义保持不变。
_STARTUP_WARNINGS: list[str] = []


@app.get("/health")
async def health() -> dict:
    """健康检查端点(蓝图 §9.4 M0 Done Criteria 1)。

    2026-09-29(P4-3): 附 `warnings` —— 启动期发现的配置一致性问题
    (如多处 PA_MASTER_KEY 不一致会导致 provider 静默 401)。无问题时不含
    该字段, 原有 `{"status": "ok"}` 语义不变。
    """
    payload: dict = {"status": "ok"}
    if _STARTUP_WARNINGS:
        payload["warnings"] = list(_STARTUP_WARNINGS)
    return payload


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    """WS 数据面端点(蓝图 §2.3)。

    支持消息类型:
    - ping: 心跳,返回 pong
    - replay: ws_offset 补发(蓝图 §2.3 line 449),从 react_events 查 turn > last_turn 的事件
    """
    await ws.accept()
    session_id = None
    # 0.5.0 P1: 采集器 ws_conns 计数(WS 连接数)
    collector = getattr(app.state, "metrics_collector", None)
    if collector is not None:
        collector.runtime_stats["ws_conns"] = (
            collector.runtime_stats.get("ws_conns", 0) + 1
        )
    try:
        while True:
            msg = await ws.receive_json()
            msg_type = msg.get("type")
            if msg_type == "ping":
                await ws.send_json({"type": "pong"})
            elif msg_type == "replay":
                # ws_offset 补发(蓝图 §2.3 line 449)
                # 0.5.1 A-1(C-4 事件级去重): 客户端可带 last_event_id(已收
                # 最大事件 id), 后端按 id 精确补发; 未提供则回退 turn 粒度。
                try:
                    session_id = int(msg["session_id"])
                    last_turn = int(msg.get("last_turn", 0))
                    full = bool(msg.get("full", False))
                    raw_event_id = msg.get("last_event_id")
                    last_event_id = int(raw_event_id) if raw_event_id is not None else None
                except (KeyError, ValueError, TypeError):
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid replay: session_id and last_turn must be int",
                    })
                    continue
                if session_id <= 0 or last_turn < 0:
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid replay: session_id>0 and last_turn>=0 required",
                    })
                    continue
                try:
                    conn = await db.connect()
                    try:
                        messages = await ws_offset.build_replay_messages(
                            conn, session_id=session_id, last_turn=last_turn,
                            full=full, last_event_id=last_event_id,
                        )
                    finally:
                        await conn.close()
                    for m in messages:
                        await ws.send_json(m)
                except Exception:
                    # DB 异常不冒泡到 WS 循环外,发 error 后继续处理下一条消息
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "replay_failed",
                    })
            elif msg_type == "ack":
                # AC-6: 客户端 ACK,回写 config_runtime ws_offset:{session_id}=turn
                try:
                    session_id = int(msg["session_id"])
                    turn = int(msg["turn"])
                except (KeyError, ValueError, TypeError):
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid ack: session_id and turn must be int",
                    })
                    continue
                if session_id <= 0 or turn < 0:
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid ack: session_id>0 and turn>=0 required",
                    })
                    continue
                try:
                    conn = await db.connect()
                    try:
                        await ws_offset.handle_ack(
                            conn, session_id=session_id, turn=turn,
                        )
                    finally:
                        await conn.close()
                    await ws.send_json({
                        "type": "ack_confirm",
                        "session_id": session_id,
                        "turn": turn,
                    })
                except Exception:
                    # DB 异常不冒泡,发 error 后继续处理下一条消息
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "ack_failed",
                    })
            elif msg_type == "user_message":
                # AC-1: 用户消息触发 ReAct 循环(蓝图 §2.4/§2.6)
                try:
                    session_id = int(msg["session_id"])
                    content = str(msg["content"])
                except (KeyError, ValueError, TypeError):
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid user_message: session_id (int) and content required",
                    })
                    continue
                if session_id <= 0:
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid user_message: session_id>0 required",
                    })
                    continue
                # V2 P1(B2 修复): create_task 异步执行 —— run_turn 阻塞期间
                # 主循环仍可接收 tool_confirmation 等消息(权限确认链路前置条件)
                # V1.3-7.2: 透传可选 auto_execute/max_rounds(会话级覆盖)
                # 2026-08-12 Phase 2: 透传 supplementary_skills(/召唤的附加技能)
                _auto = msg.get("auto_execute")
                _rounds = msg.get("max_rounds")
                _supp = msg.get("supplementary_skills")
                if _supp is not None and not isinstance(_supp, list):
                    _supp = None
                _spawn_user_message_task(
                    ws,
                    session_id,
                    content,
                    bool(_auto) if _auto is not None else None,
                    int(_rounds) if _rounds is not None else None,
                    supplementary_skills=(
                        [str(s) for s in _supp if str(s)] if _supp else None
                    ),
                )
            elif msg_type == "regenerate":
                # V1.1-3.3 消息重生成: 按 turn 重放该轮 user 消息
                # (前端事件按 turn 组织, 无 msg_id; 重放产生新 turn)
                try:
                    session_id = int(msg["session_id"])
                    turn = int(msg["turn"])
                except (KeyError, ValueError, TypeError):
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid regenerate: session_id (int) and turn (int) required",
                    })
                    continue
                try:
                    conn = await db.connect()
                    try:
                        content = await conn.fetchval(
                            """
                            SELECT content FROM messages
                            WHERE session_id = $1 AND turn = $2
                              AND role = 'user' AND compressed = FALSE
                            ORDER BY id ASC LIMIT 1
                            """,
                            session_id,
                            turn,
                        )
                    finally:
                        await conn.close()
                except Exception:
                    content = None
                if not content or not str(content).strip():
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "regenerate_failed: 未找到该轮可重放的 user 消息(可能已被删除/压缩)",
                    })
                    continue
                _spawn_user_message_task(ws, session_id, str(content))
            elif msg_type == "cancel":
                # 打断/停止: 取消当前会话所有运行中的 turn(生成中用户点"停止")
                try:
                    session_id = int(msg["session_id"])
                except (KeyError, ValueError, TypeError):
                    continue
                tasks = _session_tasks.get(session_id) or set()
                cancelled_any = False
                for task in list(tasks):
                    if not task.done():
                        task.cancel()
                        cancelled_any = True
                if cancelled_any:
                    await ws.send_json({
                        "type": "turn_cancelled",
                        "session_id": session_id,
                        "message": "已停止生成",
                    })
                else:
                    # 2026-08-18(停止无效反馈): 无运行中任务时也响应 ——
                    # 原实现静默无响应, 前端无任何反馈(用户"按停止键无效").
                    # 典型场景: 历史 interrupted 会话的中断轮(thinking 卡片
                    # 残留但无运行 task), 点停止应明确告知而非无声。
                    await ws.send_json({
                        "type": "turn_cancelled",
                        "session_id": session_id,
                        "message": "当前没有运行中的任务",
                    })
            elif msg_type == "mission_control":
                # 0.6.0 D-3(W10): mission 用户裁决通道(前端 MissionPanel 裁决按钮)
                # action: approve_fallback(预算+1 + 重新 spawn 续跑) / abort /
                # pause。语义与 mission_tools.mission_control 一致(直写 DB)。
                try:
                    session_id = int(msg["session_id"])
                    mission_id = int(msg["mission_id"])
                    action = str(msg["action"])
                except (KeyError, ValueError, TypeError):
                    await ws.send_json({
                        "type": "mission_control_result",
                        "ok": False,
                        "message": "mission_control: session_id/mission_id/action 必填",
                    })
                    continue
                try:
                    conn = await db.connect()
                    try:
                        import json as _json

                        now_entry = _json.dumps(
                            [{"kind": f"user_{action}", "ts": "", "detail": "用户裁决"}],
                            ensure_ascii=False,
                        )
                        affected = 0
                        if action == "approve_fallback":
                            row = await conn.fetchrow(
                                "SELECT budget FROM missions WHERE id=$1", mission_id
                            )
                            if row is not None:
                                budget = row["budget"] or {}
                                if isinstance(budget, str):
                                    budget = _json.loads(budget)
                                budget["max_fallbacks"] = int(
                                    budget.get("max_fallbacks", 2)
                                ) + 1
                                affected = _rowcount(await conn.execute(
                                    "UPDATE missions SET budget=$2, "
                                    "state='executing', journal = journal || $3::jsonb, "
                                    "updated_at=now() WHERE id=$1 AND state='escalated'",
                                    mission_id,
                                    _json.dumps(budget, ensure_ascii=False),
                                    now_entry,
                                ))
                        elif action == "abort":
                            affected = _rowcount(await conn.execute(
                                "UPDATE missions SET state='cancelled', "
                                "completed_at=now(), journal = journal || $2::jsonb, "
                                "updated_at=now() WHERE id=$1 AND state IN "
                                "('planning','executing','supervising','paused','escalated')",
                                mission_id, now_entry,
                            ))
                        elif action == "pause":
                            affected = _rowcount(await conn.execute(
                                "UPDATE missions SET state='paused', "
                                "journal = journal || $2::jsonb, updated_at=now() "
                                "WHERE id=$1 AND state IN ('executing','supervising')",
                                mission_id, now_entry,
                            ))
                        else:
                            await ws.send_json({
                                "type": "mission_control_result", "ok": False,
                                "message": f"未知 action={action}",
                            })
                            continue
                    finally:
                        await conn.close()
                    # approve 成功且无运行 runner(重启恢复场景) → 重新 spawn
                    if action == "approve_fallback" and affected > 0:
                        from private_agent.core.mission_runner import mission_tasks

                        if mission_id not in mission_tasks:
                            # 无内存 runner → 重新 spawn(经最近一次装配的 factory)
                            _spawn_fn = _mission_spawn_factories.get(session_id)
                            if _spawn_fn is not None:
                                await _spawn_fn(mission_id)
                    await ws.send_json({
                        "type": "mission_control_result",
                        "ok": affected > 0,
                        "action": action,
                        "mission_id": mission_id,
                        "message": (
                            f"已执行 {action}" if affected > 0
                            else f"{action} 未生效(状态不匹配或不存在)"
                        ),
                    })
                except Exception as e:  # noqa: BLE001
                    _logger.exception("mission_control failed")
                    await ws.send_json({
                        "type": "mission_control_result", "ok": False,
                        "message": f"mission_control 异常: {e}",
                    })
            elif msg_type == "resume":
                # V1.5 项-5/项-4: resume 双语义, 按会话状态区分 ——
                # 1) 会话运行中 paused=True → 流程级"继续"(解除挂起)
                # 2) 会话 interrupted → 断点恢复(从最新 checkpoint 原地续跑)
                try:
                    session_id = int(msg["session_id"])
                except (KeyError, ValueError, TypeError):
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid resume: session_id (int) required",
                    })
                    continue
                if session_id <= 0:
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid resume: session_id>0 required",
                    })
                    continue
                ctrl = _pause_controls.get(session_id)
                if ctrl is not None and ctrl.is_paused():
                    # 流程级继续: 解除挂起, ReactLoop 挂起点 wait() 返回
                    ctrl.resume()
                    try:
                        conn2 = await db.connect()
                        try:
                            await conn2.execute(
                                "UPDATE sessions SET paused=FALSE, "
                                "updated_at=now() WHERE id=$1",
                                session_id,
                            )
                        finally:
                            await conn2.close()
                    except Exception:
                        pass  # DB 更新失败不阻塞继续
                    await ws.send_json({
                        "type": "turn_resumed",
                        "session_id": session_id,
                        "message": "已继续生成",
                    })
                    continue
                _spawn_user_message_task(ws, session_id, "", resume=True)
            elif msg_type == "pause":
                # V1.5 项-5: 流程级暂停(生成中挂起, 区别于 cancel 终止)。
                # 生效时机: 当前迭代完成后、下一次迭代开始前(ReactLoop
                # 迭代开始检查 is_paused)。
                try:
                    session_id = int(msg["session_id"])
                except (KeyError, ValueError, TypeError):
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid pause: session_id (int) required",
                    })
                    continue
                if session_id <= 0:
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid pause: session_id>0 required",
                    })
                    continue
                ctrl = _get_pause_controller(session_id)
                ctrl.pause()
                try:
                    conn2 = await db.connect()
                    try:
                        await conn2.execute(
                            "UPDATE sessions SET paused=TRUE, "
                            "updated_at=now() WHERE id=$1",
                            session_id,
                        )
                    finally:
                        await conn2.close()
                except Exception:
                    pass
                await ws.send_json({
                    "type": "turn_paused",
                    "session_id": session_id,
                    "message": "已暂停(当前迭代完成后生效), 点击继续恢复",
                })
            elif msg_type == "continue_iteration":
                # 2026-08-16(阶段2 反馈): 迭代上限询问"继续" —— 用户确认后
                # 扩展上限并唤醒挂起的 ReactLoop(长任务不因 20 步上限中断)。
                try:
                    session_id = int(msg["session_id"])
                except (KeyError, ValueError, TypeError):
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid continue_iteration: session_id (int) required",
                    })
                    continue
                if session_id <= 0:
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid continue_iteration: session_id>0 required",
                    })
                    continue
                loop_ref = _session_loops.get(session_id)
                if loop_ref is None:
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "continue_iteration_failed: 无进行中的迭代上限询问",
                    })
                    continue
                loop_ref.continue_iterations()
                await ws.send_json({
                    "type": "iteration_continued",
                    "session_id": session_id,
                    "message": "已继续执行",
                })
            elif msg_type == "stop_iteration":
                # 2026-08-16(阶段2 反馈): 迭代上限询问"停止" —— 用户确认后
                # 结束挂起的循环(正常收尾, 不当作失败)。
                try:
                    session_id = int(msg["session_id"])
                except (KeyError, ValueError, TypeError):
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid stop_iteration: session_id (int) required",
                    })
                    continue
                if session_id <= 0:
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid stop_iteration: session_id>0 required",
                    })
                    continue
                loop_ref = _session_loops.get(session_id)
                if loop_ref is None:
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "stop_iteration_failed: 无进行中的迭代上限询问",
                    })
                    continue
                loop_ref.stop_iteration()
                await ws.send_json({
                    "type": "iteration_stopped",
                    "session_id": session_id,
                    "message": "已停止执行",
                })
            elif msg_type == "tool_confirmation":
                # V2 P1: 权限确认响应(蓝图 §5.12, 用户点击同意/拒绝)
                try:
                    session_id = int(msg["session_id"])
                    confirmation_id = str(msg["confirmation_id"])
                    approved = bool(msg.get("approved", False))
                except (KeyError, ValueError, TypeError):
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid tool_confirmation: session_id/confirmation_id required",
                    })
                    continue
                pm = _permission_managers.get(session_id)
                if pm is None:
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "no pending confirmation for session",
                    })
                    continue
                if not pm.resolve(confirmation_id, approved):
                    # 2026-08-18(请求卡片点不了): error 带 confirmation_id ——
                    # 前端据此标记对应卡片"已过期", 否则用户对失效卡片
                    # 重复点击无任何定位反馈
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "confirmation_id": confirmation_id,
                        "message": "unknown confirmation_id",
                    })
            elif msg_type == "approval_defer":
                # 阶段三批次4(B-14): 用户"稍后决定"挂起确认(60s 超时后
                # 继续等待 defer_timeout, 期间仍可 resolve)
                try:
                    session_id = int(msg["session_id"])
                    confirmation_id = str(msg["confirmation_id"])
                except (KeyError, ValueError, TypeError):
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "invalid approval_defer: session_id/confirmation_id required",
                    })
                    continue
                pm = _permission_managers.get(session_id)
                if pm is None or not pm.defer(confirmation_id):
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "confirmation_id": confirmation_id,
                        "message": "unknown confirmation_id for defer",
                    })
                    continue
                await ws.send_json({
                    "type": "approval_deferred",
                    "session_id": session_id,
                    "confirmation_id": confirmation_id,
                    "message": "已挂起, 可稍后决定(期间仍可同意/拒绝)",
                })
            else:
                # 2026-08-28: 未知消息类型不再静默丢弃(曾致审批注入消息
                # type="user" 被忽略、无涯收不到批准通知不自动执行), 记日志便于诊断。
                _logger.warning(
                    "ws: unknown message type=%r (session=%s), ignored",
                    msg_type, session_id,
                )
    except WebSocketDisconnect:
        # 0.5.0 P1: 释放 ws_conns 计数
        if collector is not None:
            collector.runtime_stats["ws_conns"] = max(
                0, collector.runtime_stats.get("ws_conns", 1) - 1
            )
        if session_id is not None:
            try:
                conn = await db.connect()
                try:
                    await CheckpointManager.mark_session_interrupted(
                        conn, session_id
                    )
                    # 2026-09-07(S4): 会话结束记忆提取接线(蓝图 §4.2 条件 2)。
                    # 此前 on_session_end 全仓零调用 —— 真实会话平均仅
                    # 1.6~3.7 轮, 间隔提取(每 8 轮)几乎不触发, 自动提取
                    # 管线全场景空转; 断连时补提取未达间隔的尾部轮次。
                    await _session_end_memory_extract(conn, session_id)
                finally:
                    await conn.close()
            except Exception:
                _logger.exception(
                    "Failed to mark session interrupted on disconnect"
                )


def _spawn_user_message_task(
    ws: WebSocket,
    session_id: int,
    content: str,
    auto_execute: bool | None = None,
    max_rounds: int | None = None,
    resume: bool = False,
    supplementary_skills: list[str] | None = None,
) -> asyncio.Task:
    """V1.1-3.3: 用户消息/重生成共用的任务注册(create_task + task 集合管理)。

    run_turn 阻塞期间 WS 主循环仍可接收 tool_confirmation 等消息(V2 P1 B2 修复);
    同会话并发任务并存, 各自可被 cancel 命中; done 后从集合移除(T-3)。
    V1.3-7.2: 透传 auto_execute/max_rounds(会话级自动连续执行覆盖)。
    V1.5 项-4: resume=True 时以断点恢复模式执行(查 checkpoint → 回滚残留 →
    原地续跑中断轮)。
    2026-08-12 Phase 2: supplementary_skills=/召唤的附加技能, 先挂载后执行。
    """
    task = asyncio.create_task(
        _handle_user_message(
            ws, session_id, content, auto_execute, max_rounds, resume,
            supplementary_skills,
        )
    )
    _session_tasks.setdefault(session_id, set()).add(task)

    def _on_task_done(t: asyncio.Task, sid: int = session_id) -> None:
        tasks = _session_tasks.get(sid)
        if tasks is not None:
            tasks.discard(t)
            if not tasks:
                _session_tasks.pop(sid, None)

    task.add_done_callback(_on_task_done)
    return task


async def _handle_user_message(
    ws: WebSocket,
    session_id: int,
    content: str,
    auto_execute: bool | None = None,
    max_rounds: int | None = None,
    resume: bool = False,
    supplementary_skills: list[str] | None = None,
) -> None:
    """AC-1: 用户消息触发 ReAct 循环(蓝图 §2.4/§2.6)。

    V2 P1(B2 修复): 由 ws_endpoint create_task 异步调用 —— run_turn 期间
    WS 主循环可继续接收 tool_confirmation 等消息。

    V1.5 项-4: resume=True 时执行断点恢复 —— 读最新 checkpoint → 清理中断
    轮残留(assistant/tool 消息 + react_events) → 会话置 active → 构造
    ReactLoop(resume_from_turn=checkpoint.turn+1) → run_turn(resume=True)
    原地续跑该轮。中断轮 user 消息保留(续跑沿用同一 turn 号)。

    - per-session 运行锁: 同会话并发 user_message 串行(防 turn 冲突)
    - set_sandbox_config 注入(B1 修复): code_execution 工具依赖模块级全局,
      此前从未在生产路径调用 → 现网必报 "Sandbox not configured"
    - permission_manager 传入 ReactLoop: 权限确认运行时链路(蓝图 §5.12)
    - V1.3-7.2: auto_execute/max_rounds 自动连续执行(WS 显式传参覆盖会话配置)
    """
    lock = _session_locks.setdefault(session_id, asyncio.Lock())
    conn = None
    # 2026-08-16(历史任务继续提问无响应诊断): 步骤日志定位卡点 ——
    # 重启后首次 user_message 无响应, 需确认卡在锁/配置/DB/工具装配/模型哪一步。
    _step = 0

    def _log_step(name: str) -> None:
        nonlocal _step
        _step += 1
        _logger.info(
            "user_message step=%d/%s session=%s", _step, name, session_id,
        )

    _log_step("enter")
    # 2026-08-18(全量回归误杀修复): 事件进展心跳 —— 所有事件推送
    # (主 loop + delegate_subtask 子代理)更新 last_progress; 外层 run_turn
    # 超时改 idle 语义(仅无进展才中断), 正常长任务不误杀。
    last_progress = time.monotonic()

    async def _ws_event_sink(ev: dict) -> None:
        nonlocal last_progress
        last_progress = time.monotonic()
        await ws.send_json(ev)

    # 2026-08-18(长工具误杀二修): 工具执行期间无事件输出(pytest_run
    # 全量回归等阻塞式长工具), 事件心跳不够 —— ReactLoop 工具执行期
    # 每 10s 调 progress_cb 续期 idle 超时。
    def _progress_tick() -> None:
        nonlocal last_progress
        last_progress = time.monotonic()

    async with lock:
        try:
            _log_step("lock_acquired")
            cfg = await _load_cfg_with_runtime()
            _log_step("cfg_loaded")
            # B1 修复: 注入沙箱配置(code_execution handler 依赖模块级全局)
            from private_agent.tools.builtins.code_execution import set_sandbox_config

            set_sandbox_config(cfg.get("sandbox"))
            _log_step("sandbox_set")
            # 阶段二批次 2: 注入安全配置(http_request SSRF 校验依赖模块级全局)
            from private_agent.tools.builtins.http_request import set_security_config

            set_security_config(cfg)
            _log_step("security_set")
            conn = await db.connect()
            _log_step("db_connected")
            # 会话懒创建(蓝图 §2.10):WS 收到首条 user_message 时,
            # sessions 无该行则插入,保证 ensure_initial 外键不失败
            # 懒创建: title 留空(NULL), list_sessions 用首条用户消息兜底生成可读标题
            exists = await conn.fetchval(
                "SELECT 1 FROM sessions WHERE id=$1", session_id
            )
            if exists is None:
                await conn.execute(
                    "INSERT INTO sessions (id) VALUES ($1)",
                    session_id,
                )
            _log_step("session_ready")
            # 2026-08-12 Phase 2: /召唤的附加技能 → 挂载到会话(幂等, 不改变
            # locked_skill_name)。挂载后 system_prompt/工具白名单自动合并。
            if supplementary_skills:
                for sname in supplementary_skills:
                    if not sname or sname == "null":
                        continue
                    try:
                        await conn.execute(
                            "INSERT INTO session_supplementary_skills "
                            "(session_id, skill_name, added_by) VALUES ($1, $2, 'slash') "
                            "ON CONFLICT (session_id, skill_name) DO NOTHING",
                            session_id, sname,
                        )
                    except Exception:  # noqa: BLE001
                        continue
            # 会话工作区(画地为牢): 用户选定目录 > 默认 workspace_root。
            # 2026-08-15 修复: 覆盖必须提前到 system_prompt 构建(下方
            # _get_system_prompt/ContextManager)之前 —— 原逻辑放在 ReactLoop
            # 构造前才覆盖, 导致 system prompt 的运行时约定告诉模型全局
            # workspace_root(backend), 而 file_read 校验用会话 workspace,
            # 两处不一致 → 模型把产物写到 backend/outputs(清和验收复现:
            # .eval_review_queue.json 落 qinghe 但产物落 backend)。
            # 2026-08-16(阶段1-a): session_kind 查询提前(workspace 兜底依赖)。
            session_kind = await conn.fetchval(
                "SELECT kind FROM sessions WHERE id = $1", session_id
            )
            session_workspace = await conn.fetchval(
                "SELECT workspace FROM sessions WHERE id = $1", session_id
            )
            if session_workspace:
                cfg = {**cfg, "system": {**cfg.get("system", {}),
                                          "workspace_root": session_workspace}}
            # 2026-08-16(阶段1-a, agent-upgrader 设计文档 §5.1): monitor 会话
            # (无涯)无自有 workspace 时兜底为 PA 源码根 —— 触发 ws_* 工作区
            # 文件工具族注册 + workspace_root 指向源码树(无涯要改 PA 代码)。
            # 仅 monitor 兜底; 场景会话无 workspace = 通用场景(零回归)。
            if not session_workspace and session_kind == "monitor":
                from pathlib import Path as _Path

                _pa_root = str(_Path(__file__).resolve().parents[2])
                cfg = {**cfg, "system": {**cfg.get("system", {}),
                                          "workspace_root": _pa_root}}
                session_workspace = _pa_root
            # V1.5 项-4: 断点恢复前置处理(必须在 reload_from_db 之前清理
            # 中断轮残留, 否则内存上下文会加载半轮消息)
            # 流程: 读最新 checkpoint → 回滚中断轮(清 assistant/tool 残留 +
            # react_events 半轮事件, 保留 user 消息) → 会话置 active →
            # ReactLoop 以 resume_from_turn=checkpoint.turn+1 原地续跑。
            resume_from_turn = None
            if resume:
                ckpt = await CheckpointManager.load_latest_checkpoint(
                    conn, session_id
                )
                if ckpt is None:
                    await ws.send_json({
                        "type": "error",
                        "session_id": session_id,
                        "message": "resume_failed: 该会话无 checkpoint, 无法断点恢复",
                    })
                    return
                ckpt_turn = int(ckpt["turn"])
                resume_from_turn = ckpt_turn + 1
                # 1) 回滚中断轮残留消息(保留 user, 清 assistant/tool ——
                #    工具执行中断可能留下无 assistant 配对的 tool 消息,
                #    不清理会导致下次模型调用 400 pairing 错误)
                await conn.execute(
                    """DELETE FROM messages
                       WHERE session_id = $1 AND turn > $2
                         AND role IN ('assistant', 'tool')""",
                    session_id, ckpt_turn,
                )
                # 2) 回滚中断轮 react_events(前端 replay 不拉到半轮事件)
                await conn.execute(
                    "DELETE FROM react_events WHERE session_id = $1 AND turn > $2",
                    session_id, ckpt_turn,
                )
                # 3) 中断轮 user 消息缺失(任务创建后立即被取消)时补恢复提示
                has_user = await conn.fetchval(
                    """SELECT 1 FROM messages
                       WHERE session_id=$1 AND turn=$2 AND role='user'
                       LIMIT 1""",
                    session_id, resume_from_turn,
                )
                if not has_user:
                    await conn.execute(
                        """INSERT INTO messages (session_id, turn, role, content)
                           VALUES ($1, $2, 'user', $3)""",
                        session_id, resume_from_turn,
                        "[resume] 请继续完成之前中断的任务(若已完成请简要说明)。",
                    )
                # 4) 会话状态回 active(解除 interrupted 标记)
                await conn.execute(
                    "UPDATE sessions SET status='active', paused=FALSE, "
                    "updated_at=now() WHERE id=$1",
                    session_id,
                )
                _logger.info(
                    "resume session=%s from checkpoint turn=%s (resume turn=%s)",
                    session_id, ckpt_turn, resume_from_turn,
                )
                # 2026-08-19(蒋先生反馈"断点恢复无反馈"): 断点恢复成功补发
                # turn_resumed(携带 checkpoint_turn) —— 前端明确提示
                # "已从第 N 轮继续", 与流程级"继续"(L973)区分开。
                # 前端据此确认 resume 真正生效, 并触发全量 replay 同步
                # 回滚后的 DB(消除本地旧事件叠加错乱)。
                try:
                    await ws.send_json({
                        "type": "turn_resumed",
                        "session_id": session_id,
                        "checkpoint_turn": ckpt_turn,
                        "message": f"已从第 {ckpt_turn} 轮断点继续",
                    })
                except Exception:  # noqa: BLE001
                    pass
            # frozen_tools: 内置白名单(与 activate 同源, hash 锁定)
            # tools: 全量(内置 + MCP, 供 ReactLoop 调用)
            frozen_tools = await _get_frozen_tools(cfg, session_id, conn)
            # 0.5.0 P3: monitor 会话(主智能体) → 追加监控工具白名单
            # (system_metrics_query/system_status/optim_plan/apply_optim)。
            # 仅 monitor 会话装配, 场景会话(子瞻/白圭/清和)不暴露系统级工具。
            # session_kind 已在会话工作区处理处提前查询(2026-08-16 阶段1-a)。
            # 2026-08-16(蒋先生反馈): MCP 装配按会话 kind 收敛 —— monitor
            # (无涯)走 config skill_binding.monitor(仅 mempalace/Searchpin),
            # 此前全量装配 ifind 金融系 32 工具导致对话启动 [TOOLS] 过大。
            # 场景会话沿用 _get_tools 的 skill_binding 过滤语义。
            if session_kind == "monitor":
                binding0 = (
                    cfg.get("tools", {}).get("mcp", {}).get("skill_binding", {}) or {}
                )
                server_ids = list(binding0.get("monitor") or []) or None
                tools = frozen_tools + await _get_mcp_manager().get_tools(
                    cfg, server_ids
                )
                # 2026-08-16(阶段1-a, agent-upgrader 设计文档 §2.1/§5.1):
                # monitor 场景级锚点覆盖 —— 动手工具(文件/执行/进化/工作区)
                # 无条件注入, 同时把全局 mcp__mempalace__* 36 锚点收敛为
                # 核心记忆操作(缓解 schema 拥挤, "看不见手"注入层根治)。
                # cfg 为本会话局部副本, 不影响其他会话(零回归)。
                _sel = dict(
                    (cfg.get("tools", {}).get("tool_selection", {}) or {})
                )
                _sel["always_include"] = [
                    "code_execution", "file_read", "file_write",
                    "optim_plan", "apply_optim",
                    "ws_read", "ws_write", "ws_list", "ws_rm",
                    "git_status", "git_diff", "git_commit", "pytest_run",
                    "project_scan",
                    "skill_list", "skill_create", "skill_update", "skill_delete",
                    "mcp_server_list", "mcp_server_add",
                    "mcp_browse",  # 2026-08-23: 按需全局工具(不受起始清单限制)
                    "eval_scenes", "eval_run", "eval_report",
                    "lessons_add", "search_lessons",
                    "mcp__mempalace__mempalace_search",
                    "mcp__mempalace__mempalace_kg_query",
                    "mcp__mempalace__mempalace_add_drawer",
                    "mcp__mempalace__mempalace_list_drawers",
                    "mcp__mempalace__mempalace_get_drawer",
                    "mcp__Searchpin__*",
                ]
                cfg = {
                    **cfg,
                    "tools": {
                        **cfg.get("tools", {}),
                        "tool_selection": _sel,
                    },
                }
            else:
                # 2026-11-01(P0 兜底): 场景会话补 mcp_browse —— 见
                # _ensure_scene_fallback_tools 的说明与评估文档。
                tools = _ensure_scene_fallback_tools(
                    frozen_tools + await _get_mcp_manager().get_tools(cfg)
                )
            # B-1(2026-08-15): compress_now 工具条件注册(config
            # context.compression.compress_now_tool, 默认 false = 不注册)。
            # 不进 frozen_tools → 不影响 frozen hash(工具演进不触发重建)。
            comp_cfg = cfg.get("context", {}).get("compression", {})
            if comp_cfg.get("compress_now_tool"):
                from private_agent.tools.builtins.compress_now import (
                    COMPRESS_NOW_TOOL,
                )

                if not any(t.name == "compress_now" for t in tools):
                    tools = [*tools, COMPRESS_NOW_TOOL]
            # C-1(2026-08-15): 工作区文件工具族 —— 仅会话有 workspace 时注册
            # (无 workspace = 通用场景, 不注册 = 零回归)。不进 frozen_tools
            # → 不影响 frozen hash; safety_level 由 ToolDef 声明(elevated/
            # high/safe), 权限确认走既有通道。
            # 2026-08-16(阶段1-a): 复用前面已解析(含 monitor 兜底)的
            # session_workspace, 避免重复查库且 monitor 兜底值生效。
            session_ws = session_workspace
            if session_ws:
                from private_agent.tools.builtins.workspace_tools import WS_TOOLS

                existing = {t.name for t in tools}
                for _wt in WS_TOOLS:
                    if _wt.name not in existing:
                        tools = [*tools, _wt]
            if session_kind == "monitor":
                from private_agent.tools.builtins import register_monitor_tools
                from private_agent.tools.registry import ToolRegistry

                _mreg = ToolRegistry()
                register_monitor_tools(_mreg)
                tools = tools + _mreg.list_tools()
                # 2026-08-16(阶段2, agent-upgrader 设计文档 §2.1): 无涯开发
                # 闭环工具 —— git 工具族(status/diff/commit) + pytest_run
                # (PA 自身测试运行器)。仅 monitor 会话装配(场景会话不可见);
                # 不进 frozen_tools → 不影响 frozen hash。
                from private_agent.tools.builtins.git_tools import GIT_TOOLS
                from private_agent.tools.builtins.pytest_run import PYTEST_RUN_TOOL
                # 2026-08-16(阶段3): 外部项目评估工具(能力域②核心)
                from private_agent.tools.builtins.project_scan import (
                    PROJECT_SCAN_TOOL,
                )
                # 2026-08-16(阶段4): 自我扩展工具(能力域⑥)
                from private_agent.tools.builtins.skill_manager import (
                    SKILL_MANAGER_TOOLS,
                )
                from private_agent.tools.builtins.mcp_config_manager import (
                    MCP_MANAGER_TOOLS,
                )
                from private_agent.tools.builtins.eval_runner import (
                    EVAL_MANAGER_TOOLS,
                )

                _existing_names = {t.name for t in tools}
                for _gt in [
                    *GIT_TOOLS, PYTEST_RUN_TOOL, PROJECT_SCAN_TOOL,
                    *SKILL_MANAGER_TOOLS, *MCP_MANAGER_TOOLS,
                    *EVAL_MANAGER_TOOLS,
                ]:
                    if _gt.name not in _existing_names:
                        tools = [*tools, _gt]
                        _existing_names.add(_gt.name)
            # V1.5 项-1(ADR-012 §3.5): 附加 delegate_subtask 工具。
            # - 闭包注入当轮上下文(conn/cfg/session_id/event_sink/tools),
            #   多会话并发无模块级全局串扰;
            # - 不进 frozen_tools → 不参与 frozen hash(工具演进不触发重建);
            # - 嵌套深度: 传入闭包的 tools=tools 在求值时仍是"附加前"的旧
            #   列表(不含 delegate) → 子代理继承的工具列表天然不含本工具,
            #   嵌套深度恒 1(< max_nesting_depth=2)。
            from private_agent.tools.builtins.delegate_subtask import (
                build_delegate_subtask_tool,
            )

            # 0.6.0 P1(会议室, 2026-09-11): 角色工具装配解析器。
            # 按房间角色解析该角色的工具白名单, 与场景会话**同源**
            # (同 SkillLoader → 同 manifest.dependencies.tools 算法 → 同 MCP
            # skill_binding), 保证角色子代理的工具集与"该角色独立场景会话"
            # 逐项一致 —— 这是设计文档 §4.4 首项风险「只换人格不换工具」的守门。
            # 注意: 刻意不改造 _get_frozen_tools 复用它 —— 该函数的返回值参与
            # 全量会话的 frozen_hash 计算, 任何细微差异都会触发冻结区重建。
            async def _resolve_role_tools(role: str) -> list:
                from private_agent.core.room import resolve_role_whitelist
                from private_agent.tools.builtins import register_all_builtins
                from private_agent.tools.registry import ToolRegistry

                whitelist = await resolve_role_whitelist(cfg, conn, role)
                whitelist |= _ALWAYS_AVAILABLE_TOOLS
                registry = ToolRegistry()
                register_all_builtins(registry)
                builtins_for_role = registry.list_tools_for_session(
                    sorted(whitelist)
                )
                # MCP 外轨: 按该角色的 skill_binding 装配(与 _get_tools 同语义)。
                # MCP 装配失败降级为"仅内置工具"而非让整个委派失败 ——
                # 角色专属工具之外的能力缺失比委派直接报错更可接受(有日志)。
                mcp_tools: list = []
                try:
                    binding = (
                        cfg.get("tools", {})
                        .get("mcp", {})
                        .get("skill_binding", {})
                        or {}
                    )
                    bound = binding.get(role)
                    server_ids = list(bound) if bound is not None else None
                    mcp_tools = await _get_mcp_manager().get_tools(cfg, server_ids)
                except Exception:  # noqa: BLE001
                    _logger.exception(
                        "room role MCP assembly failed: role=%s", role
                    )
                return [*builtins_for_role, *mcp_tools]

            tools = [
                *tools,
                build_delegate_subtask_tool(
                    conn=conn,
                    cfg=cfg,
                    session_id=session_id,
                    event_sink=_ws_event_sink,
                    tools=tools,
                    system_prompt_factory=(
                        lambda c, sid: _get_system_prompt(cfg, sid, c)
                    ),
                    adapter_factory=(
                        lambda m: _build_session_adapter(cfg, m)
                    ),
                    compress_adapter=_build_compress_adapter(cfg),
                    role_tools_resolver=_resolve_role_tools,
                ),
            ]
            # 0.6.0 D-1(W1/W2/W3): Mission 层工具装配 —— mission_create/status/control
            # + install_preflight 环境守卫。
            # - runner_factory 闭包: mission_create 后启动 MissionRunner 后台编排;
            # - 装配顺序在 delegate 之后: delegate 闭包捕获的 tools 为装配前列表
            #   → 子代理天然不含 mission 工具(白名单 MISSION_EXCLUDED_ALL 双保险);
            # - 不进 frozen hash(同 delegate)。
            from private_agent.tools.builtins.install_preflight import (
                build_install_preflight_tool,
            )
            from private_agent.tools.builtins.mission_tools import (
                build_mission_tools,
            )

            async def _mission_spawn(mission_id: int) -> None:
                from private_agent.core.mission_runner import MissionRunner

                spawned = await MissionRunner.spawn(
                    cfg=cfg,
                    mission_id=mission_id,
                    session_id=session_id,
                    event_sink=_ws_event_sink,
                    system_prompt_factory=(
                        lambda c, sid: _get_system_prompt(cfg, sid, c)
                    ),
                    adapter_factory=lambda m: _build_session_adapter(cfg, m),
                    compress_adapter=_build_compress_adapter(cfg),
                    tools=tools,
                    # 0.6.0 P3(W4 会议室): 里程碑 role → 角色工具白名单
                    # (复用 delegate 的解析闭包, 与该角色场景会话逐项一致)。
                    role_tools_resolver=_resolve_role_tools,
                )
                if not spawned:
                    # 并发满/状态不可运行: 事件已由 spawn 日志记录, mission 停留
                    # 原状态(mission_create 返回值已含提示语义, 不阻塞工具返回)
                    _logger.warning(
                        "mission #%s spawn rejected (registry full / state)", mission_id
                    )

            _mission_spawn_factories[session_id] = _mission_spawn
            tools = [
                *tools,
                *build_mission_tools(
                    conn=conn,
                    cfg=cfg,
                    session_id=session_id,
                    runner_factory=_mission_spawn,
                    # 0.6.0 P3(W4 会议室): role 仅会议室会话可用 —— 创建时
                    # 即拒绝, 不留半成品 mission 行。
                    room_scope=session_kind == "room",
                ),
                build_install_preflight_tool(cfg),
            ]
            # V1.1-3.5: 会话级记忆开关(关闭 → 不注入/不提取记忆, 传 None)
            memory_enabled = await conn.fetchval(
                "SELECT memory_enabled FROM sessions WHERE id = $1", session_id
            )
            # 0.5.0 M1: 会话场景(locked_skill_name → 记忆 scope)
            session_scene = await conn.fetchval(
                "SELECT locked_skill_name FROM sessions WHERE id = $1",
                session_id,
            )
            memory_mgr = None
            if memory_enabled is not False:
                # 构造 MemoryManager(蓝图 §4.2-§4.5; V1.1-3.5 记忆关闭时跳过)
                # 2026-09-07: 抽取为 _build_memory_manager 共享(会话结束
                # 提取路径复用同一构造)。
                memory_mgr = _build_memory_manager(conn, cfg)
            # 0.5.0 M2: 场景 KB 自动检索配置(从锁定 skill 的 knowledge_base 段读取)
            kb_auto_retrieve = False
            kb_scenario = None
            if session_scene:
                try:
                    from private_agent.skills.loader import SkillLoader

                    _sloader = SkillLoader.from_cfg(cfg)
                    _skill = await _sloader.load(session_scene, conn)
                    _kb = _skill.manifest.knowledge_base
                    if _kb.enabled and _kb.auto_retrieve:
                        kb_auto_retrieve = True
                        kb_scenario = _kb.scenario or session_scene
                except Exception:  # noqa: BLE001 - KB 配置读取失败不影响会话
                    pass
            # Phase 1-2(2026-08-11): 经验进化闭环 —— 经验注入 Stable Zone
            evolution_repo = EvolutionRepo(conn)
            cm = ContextManager(
                session_id=session_id,
                system_prompt=await _get_system_prompt(
                    cfg, session_id, conn
                ),
                tools=frozen_tools,
                memory_manager=memory_mgr,
                cfg=cfg,  # 方向三: KB/记忆注入精简配置
                # 0.5.0 M1: 会话场景(记忆注入按场景过滤/配额)
                scene=session_scene,
                # 0.5.0 M2: 场景 KB 自动检索(会话启动注入该场景知识库片段)
                kb_auto_retrieve=kb_auto_retrieve,
                kb_scenario=kb_scenario,
                # Phase 1-2: 经验注入(ensure_initial → _inject_lessons)
                evolution_repo=evolution_repo,
            )
            try:
                await cm.ensure_initial(conn)
            except FrozenHashMismatchError:
                # 工具/提示词演进导致 frozen_hash 变化(旧会话续聊):
                # 自动用当前 system_prompt + tools 重建 frozen zone 并
                # 更新 sessions.frozen_hash, 无需人工干预
                _logger.warning(
                    "frozen_hash mismatch → rebuild frozen zone "
                    "(工具/提示词演进, session=%s)", session_id,
                )
                await cm.replace_frozen_zone(
                    conn,
                    system_prompt=cm._system_prompt,
                    tools=cm._tools,
                )
            # 续聊: 完整重放历史消息到内存(ensure_initial 只加载
            # Frozen Zone, active 历史对话需 reload_from_db 重建,
            # 否则模型看不到历史上下文)
            await cm.reload_from_db(conn)
            # 会话级模型选择: auto(fallback 链) / 具体 provider(手动锁定)
            model_id = await conn.fetchval(
                "SELECT model_id FROM sessions WHERE id = $1", session_id
            )
            adapter, vision_adapter = _build_contextual_adapter(cfg, model_id)
            # per-provider 对话参数上限: 取 session.model_id 或 fallback 首选
            from private_agent.config.loader import resolve_provider_limits

            chain = cfg.get("models", {}).get("router", {}).get(
                "fallback_chain", []
            )
            provider_name = model_id or (chain[0] if chain else None)
            provider_limits = resolve_provider_limits(cfg, provider_name)
            # V1.1-3.6: skill model_params.max_tokens 覆盖(智能体级参数,
            # 参数跟随模型: 仅注入 provider 已支持的 max_tokens 维度)
            try:
                locked_skill = await conn.fetchval(
                    "SELECT locked_skill_name FROM sessions WHERE id = $1", session_id
                )
                if locked_skill:
                    from private_agent.skills.loader import SkillLoader

                    skill_loader = SkillLoader.from_cfg(cfg)
                    skill = await skill_loader.load(locked_skill, conn)
                    mp_max = (skill.manifest.model_params or {}).get("max_tokens")
                    if isinstance(mp_max, (int, float)) and int(mp_max) > 0:
                        provider_limits = {
                            **provider_limits,
                            "max_output_tokens": int(mp_max),
                        }
            except Exception:  # noqa: BLE001
                pass  # skill 参数注入失败不影响主流程
            # Phase 1/3(2026-08-11): 反思引擎 + 失败案例采集器装配
            # 反思引擎: config evolution.reflection.enabled 门控(默认开)
            # 失败采集器: ReviewQueueRepo(JSON 文件) + OnlineFailureCollector
            reflection_engine = None
            if cfg.get("evolution", {}).get("reflection", {}).get("enabled", True):
                reflection_engine = ReflectionEngine(adapter)
            _queue_file = os.path.join(
                cfg.get("system", {}).get("workspace_root", "."),
                ".eval_review_queue.json",
            )
            failure_collector = OnlineFailureCollector(
                ReviewQueueRepo(queue_file=_queue_file)
            )
            # 2026-12-23 对话形态闸门(P0): 构造 ReactLoop 前判定本轮形态
            # (docs/next-phase-plan-2026-12-23-turn-mode.md §3)。
            # 判定失败/开关关闭 → None = 旧行为(零回归)。
            turn_mode_decision = None
            try:
                from private_agent.core import turn_mode as _tm_mod

                if _tm_mod.turn_mode_enabled(cfg):
                    _room_meta_raw = await conn.fetchval(
                        "SELECT room_meta FROM sessions WHERE id = $1",
                        session_id,
                    )
                    _has_room_meta = False
                    if _room_meta_raw:
                        try:
                            from private_agent.core import room as _room_core

                            _has_room_meta = bool(
                                _room_core.parse_room_meta(_room_meta_raw)
                            )
                        except Exception:  # noqa: BLE001
                            _has_room_meta = True
                    _prev_mode, _prev_art, _prev_found = (
                        await _tm_mod.load_prev_turn_mode(
                            conn,
                            session_id,
                            resume_turn=resume_from_turn if resume else None,
                        )
                    )
                    turn_mode_decision = _tm_mod.decide_turn_mode(
                        content,
                        session_kind=session_kind,
                        has_room_meta=_has_room_meta,
                        prev_mode=_prev_mode,
                        prev_artifact_allowed=_prev_art,
                        resume=resume,
                        resume_record_found=_prev_found,
                    )
            except Exception:  # noqa: BLE001
                _logger.warning(
                    "turn_mode decide failed (legacy behavior)", exc_info=True
                )
                turn_mode_decision = None
            _log_step("turn_mode_resolved")
            loop = ReactLoop(
                session_id=session_id,
                context_manager=cm,
                adapter=adapter,
                vision_adapter=vision_adapter,
                tools=tools,
                conn=conn,
                cfg=cfg,
                provider_limits=provider_limits,
                # 实时推送: 事件边产生边发给 WS(流式逐块, 而非结束后批量)
                event_sink=_ws_event_sink,
                # 2026-08-18(长工具误杀二修): 工具执行期间心跳续期 idle 超时
                progress_cb=_progress_tick,
                # V2 P1: 权限确认管理器(仅 elevated 工具生效, 如 code_execution)
                permission_manager=_get_permission_manager(session_id),
                # V2 上下文工程: 压缩适配器(按 compress_model 构建,
                # 未配置时 None → 压缩降级为纯滑动窗口)
                compress_adapter=_build_compress_adapter(cfg),
                # 阶段三批次2(B-1): Hooks 调度器(config hooks 为空 → None 零回归)
                hook_runner=_build_hook_runner(cfg),
                # V1.5 项-4: 断点恢复起始轮(checkpoint.turn+1, resume 模式用)
                resume_from_turn=resume_from_turn,
                # V1.5 项-5: 流程级暂停控制器(迭代开始检查, 挂起等待)
                pause_controller=_get_pause_controller(session_id),
                # Phase 1/3: 反思 + 经验进化 + 失败采集(None 时零回归)
                reflection_engine=reflection_engine,
                evolution_repo=evolution_repo,
                failure_collector=failure_collector,
                # A-1(2026-08-15 Agent Harness): 场景级工具描述覆盖
                # (skill.yaml harness / agent-profile.json monitor 通道)
                tool_descriptions=await _resolve_harness_tool_descriptions(
                    cfg, session_id, conn
                ),
                # 2026-12-23 对话形态闸门(P0)
                turn_mode=turn_mode_decision,
            )
            # 阶段三批次1(T1.2/T3.1): 同步会话级权限模式 + Skill 权限规则
            await _sync_permission_manager(
                _get_permission_manager(session_id), conn, session_id, cfg
            )
            # 2026-08-16(阶段2 反馈): 注册会话级 loop 引用 —— WS
            # continue_iteration/stop_iteration 消息定位挂起中的循环
            # (迭代上限询问)。单轮任务完成即注销(见 finally)。
            _session_loops[session_id] = loop
            _log_step("loop_ready")
            # V1.3-7.2 工作流自动化: 自动连续执行。
            # 优先级: WS user_message 显式传参 > 会话级配置(auto_execute/max_rounds)。
            # 每轮独立 run_turn + turn_end(前端按 turn 分组), 后续轮用
            # "[auto-execute]" 前缀输入提示模型继续完成剩余任务。
            rounds = 0
            run_content = content
            if auto_execute is None:
                auto_execute = await conn.fetchval(
                    "SELECT auto_execute FROM sessions WHERE id = $1",
                    session_id,
                )
            if max_rounds is None:
                max_rounds = await conn.fetchval(
                    "SELECT max_rounds FROM sessions WHERE id = $1",
                    session_id,
                )
            max_rounds = int(max_rounds or 0)
            while True:
                rounds += 1
                _log_step(f"run_turn_start_r{rounds}")
                # 2026-08-18(故障修复→误杀修复): run_turn 超时 —— 最初 wall-clock
                # 240s 防卡死占锁(09:49 故障), 但全量 pytest 回归等正常长任务被
                # 误杀(21:25 反馈)。改为 **idle 超时**: create_task 跑 run_turn,
                # 每秒检查距上次事件推送的时间; 仅当 idle > 阈值(默认 180s,
                # 事件 sink 每轮至少推送 thinking/delta/tool 等)才 cancel 中断。
                # 正常长任务(持续事件输出)永不误杀; 真卡死(无任何事件)照旧
                # 中断并释放会话锁(async with 退出), 会话可恢复。
                last_progress = time.monotonic()
                # 2026-08-19(A 方案): 本轮耗时计时起点(服务端权威)。
                # turn_end 携带 duration_ms 下发给前端 —— 与 turn 号/前端
                # 时钟/窗口切换完全解耦(修复: 跨窗口 turn 号撞车 + prev.has
                # 短路导致前端 Date.now() 差值虚高 20 分钟)。
                _turn_started = time.monotonic()
                _turn_task = asyncio.create_task(
                    loop.run_turn(resume=True)
                    if resume
                    else loop.run_turn(run_content)
                )
                while not _turn_task.done():
                    await asyncio.sleep(1)
                    if (
                        time.monotonic() - last_progress
                        > _RUN_TURN_IDLE_TIMEOUT
                    ):
                        _log_step(f"run_turn_idle_timeout_r{rounds}")
                        _turn_task.cancel()
                        break
                try:
                    await _turn_task
                except asyncio.CancelledError:
                    pass
                if _turn_task.cancelled():
                    # idle 超时中断: 推送 error + break(锁随函数退出释放)
                    try:
                        await ws.send_json({
                            "type": "react_event",
                            "event_type": "error",
                            "session_id": session_id,
                            "turn": getattr(loop, "_turn", 0) or 0,
                            "payload": {
                                "message": (
                                    f"【程序异常】本轮长时间无进展"
                                    f"(>{_RUN_TURN_IDLE_TIMEOUT:.0f}s 无事件输出)，"
                                    "已中断释放会话。请重新发送消息重试。"
                                )
                            },
                        })
                    except Exception:
                        pass
                    break
                _log_step(f"run_turn_done_r{rounds}")
                # 事件已通过 event_sink 实时推送, 无需再排空 event_queue
                await ws.send_json({
                    "type": "turn_end",
                    "session_id": session_id,
                    "turn": loop._turn,
                    # 2026-08-19(A 方案): 服务端权威耗时(monotonic, 毫秒)。
                    # 前端优先用此值显示"总耗时", 废弃 Date.now() 差值
                    # (跨窗口 turn 号撞车/prev.has 短路会污染前端 start)。
                    "duration_ms": int((time.monotonic() - _turn_started) * 1000),
                })
                # 每轮结束后触发记忆提取(蓝图 §4.2; V1.1-3.5: 记忆关闭时跳过)
                if memory_mgr is not None:
                    try:
                        await memory_mgr.maybe_extract(
                            session_id=session_id, current_turn=loop._turn,
                            scope=session_scene,
                        )
                    except Exception:  # noqa: BLE001
                        # 2026-08-19(蒋先生反馈"任务完成后仍弹 user_message_failed"):
                        # 记忆提取是 turn_end 之后的收尾副作用, 失败不应冒泡到
                        # 外层 except → 误报 user_message_failed(任务已成功完成,
                        # turn_end 已推送)。记日志降级, 不打断流程。
                        _logger.exception(
                            "memory extract failed after turn_end "
                            "(task already completed, session=%s)",
                            session_id,
                        )
                # 断点恢复只续跑中断轮, 不触发 auto_execute 多轮
                if resume:
                    break
                # 自动执行: 已到上限或未开启则停止
                if not auto_execute or rounds >= max_rounds:
                    break
                run_content = (
                    "[auto-execute] 前一轮已完成, 请继续完成该任务"
                    "的剩余部分(若已全部完成, 简要说明即可)。"
                )
        except asyncio.CancelledError:
            # 打断/停止: 用户点"停止" → cancel → 标记会话中断, 不报错
            try:
                if conn is not None:
                    await CheckpointManager.mark_session_interrupted(
                        conn, session_id
                    )
            except Exception:  # noqa: BLE001
                pass
            try:
                await ws.send_json({
                    "type": "turn_cancelled",
                    "session_id": session_id,
                    "message": "已停止生成",
                })
            except Exception:  # noqa: BLE001
                pass
            raise  # 保持 CancelledError 语义(task 被正确取消)
        except Exception:
            _logger.exception("user_message handling failed")
            try:
                if conn is not None:
                    await CheckpointManager.mark_session_interrupted(
                        conn, session_id
                    )
            except Exception:
                pass
            try:
                await ws.send_json({
                    "type": "error",
                    "session_id": session_id,
                    "message": "user_message_failed",
                })
            except Exception:
                pass
        finally:
            if conn is not None:
                await conn.close()
            # 2026-08-16(阶段2 反馈): 注销会话级 loop 引用(任务完成/异常均清理)
            if _session_loops.get(session_id) is loop:
                _session_loops.pop(session_id, None)


def _migrate_user_data_from_workspace() -> None:
    """2026-08-08: 打包版用户数据重定向(userData)后的首次启动迁移。

    历史打包版 WORKSPACE=安装目录 resources/backend, 技能/壁纸(outputs)/
    上传(uploads) 落在安装目录, 更新覆盖会丢。用户数据根改为 PA_USER_DATA
    (%APPDATA%/Private Agent)后, 首次启动把旧位置已有目录复制到 userData;
    dev 模式或同目录时跳过(零回归)。
    """
    import shutil as _shutil
    from pathlib import Path as _P

    ud = os.environ.get("PA_USER_DATA", "").strip()
    ws = os.environ.get("WORKSPACE", "").strip()
    if not ud or not ws or os.path.normpath(ud) == os.path.normpath(ws):
        return
    for sub in ("outputs", "skills", "uploads"):
        src, dst = _P(ws) / sub, _P(ud) / sub
        if src.is_dir() and not dst.exists():
            try:
                _shutil.copytree(src, dst)
                _logger.info("user data migrated: %s -> %s", src, dst)
            except Exception as e:  # noqa: BLE001
                _logger.warning("user data migrate failed for %s: %s", sub, e)


@app.on_event("startup")
async def _on_startup() -> None:
    """启动钩子(蓝图 §2.10 + §9.4 AC-5 + §9.13)。

    - db.create_pool 创建连接池(失败时 log warning,不阻止启动)
    - 注册 APScheduler TTL 清理任务(cron `0 3 * * *`)
    - scheduler.start()
    - B1 P1-2: 读 cfg.observability.logging.file_path 配置 FileHandler
    """
    global _scheduler, _logger
    cfg = loader.load_config()
    # B1 P1-2: 配置 file_path(展开环境变量)
    _configure_logger(cfg)
    # 2026-08-08: 打包版用户数据重定向后, 首次启动把旧位置(安装目录)用户数据
    # 迁移到 userData, 避免升级后技能/壁纸丢失(dev/同目录自动跳过)
    _migrate_user_data_from_workspace()
    try:
        db._pool = await db.create_pool(cfg)
    except Exception as e:
        _logger.warning(f"DB pool creation failed at startup: {e}")
    # 启动自动迁移(migrate_all 幂等:全新库建表,已有库跑增量补丁)
    if db._pool is not None:
        from private_agent.storage import migrations

        try:
            async with db._pool.acquire() as conn:
                await migrations.migrate_all(conn)
            _logger.info("DB schema migrated (idempotent)")
            # 0.5.1: KB embedding 启动自检(防混存脏库/模型切换未重灌)。
            # 默认 KB 模块 fail-fast(应用其余功能正常, KB 端点/检索返回明确错误);
            # PA_KB_STRICT=1 时阻断进程启动。
            try:
                from private_agent.knowledge.factory import (
                    KBEmbeddingInconsistencyError,
                    set_kb_failfast,
                    verify_embedding_consistency,
                )

                async with db._pool.acquire() as conn:
                    await verify_embedding_consistency(conn, cfg)
                _logger.info("KB embedding consistency verified")
            except KBEmbeddingInconsistencyError as e:
                set_kb_failfast(str(e))
                if os.environ.get("PA_KB_STRICT") == "1":
                    _logger.error("PA_KB_STRICT=1, aborting startup: %s", e)
                    raise
            except Exception:
                _logger.exception("KB embedding consistency check failed")
            # 从 config_runtime 恢复 AES 加密的 API key → 环境变量(设置页录入后重启仍生效)
            await _restore_keys_from_runtime()
            # 2026-09-29(P1-2 链一致性自愈): 校验三条模型链(text_chain /
            # vision_chain / fallback_chain)的引用有效性, 剔除指向"不存在 /
            # 已删除 / 已禁用" provider 的悬空项并写回 runtime。
            # 背景: 09-17/09-23/09-29 发图轮抛 "all 0 providers failed: []"
            # (静默 3 周), 根因是 vision_chain 指向已禁用 provider 且无任何
            # 入口可清理 —— 此处的启动自愈是该类缺陷的**制度性闭环**:
            # 即使将来遗漏清理, 重启即自动修复并告警。
            try:
                from private_agent.config.loader import load_config_with_overrides
                from private_agent.models.chain_guard import audit_chains

                async with db._pool.acquire() as conn:
                    runtime_cfg = await load_config_with_overrides(conn)
                    chain_report = await audit_chains(conn, runtime_cfg)
                if chain_report["dropped"]:
                    _logger.warning(
                        "model chain self-heal: dropped=%s emptied=%s",
                        chain_report["dropped"], chain_report["emptied"],
                    )
                    if chain_report["emptied"]:
                        _logger.error(
                            "model chain emptied — 相关能力(如发图)将降级: %s",
                            chain_report["emptied"],
                        )
                else:
                    _logger.info(
                        "model chains consistent (checked=%s, unconfigured=%s)",
                        chain_report["checked"], chain_report["unconfigured"],
                    )
            except Exception:
                _logger.exception("model chain consistency check failed")
            # 2026-08-06: 启动即确保 AES 主密钥持久化到用户配置
            # (%APPDATA%/Private Agent/backend.env, 打包版与 dev 统一)——
            # 不依赖任何用户操作; 升级/重装(Electron userData 不随安装覆盖)
            # 后密钥不漂移 → provider API key 始终可解密(不再"每版重配")。
            try:
                from private_agent.api import admin as _admin

                _admin._ensure_master_key()
            except Exception:  # noqa: BLE001
                _logger.warning("master key ensure failed at startup")
            # 2026-09-29(P4-3 双钥匙显式告警): 多处 PA_MASTER_KEY 不一致时,
            # 用其中一把加密的 provider key 无法用另一把解密 → 该 provider
            # **静默 401**(历史已踩过, 排查成本极高)。此处显式 ERROR 并写入
            # _STARTUP_WARNINGS, 经 /health 的 warnings 暴露, 不再静默。
            try:
                from private_agent.api import admin as _admin_mk

                _mk = _admin_mk.check_master_key_consistency()
                if not _mk["consistent"]:
                    _STARTUP_WARNINGS.append(
                        "PA_MASTER_KEY 多处不一致("
                        + _mk["detail"]
                        + ") —— 用其中一把加密的 provider key 将无法解密, "
                        "表现为该 provider 静默 401; 请统一为同一把 key。"
                    )
                    _logger.error(
                        "PA_MASTER_KEY sources inconsistent: %s", _mk["detail"]
                    )
                else:
                    _logger.info(
                        "master key sources consistent: %s", _mk["sources"]
                    )
            except Exception:  # noqa: BLE001
                _logger.exception("master key consistency check failed")
            # V1.5 项-1(ADR-012 §3.3e): 进程重启后清理 running 且心跳过期的
            # 僵尸子代理(统一置 failed(heartbeat_timeout_after_restart), 幂等)
            try:
                from private_agent.core.subagent import cleanup_zombies_on_startup

                async with db._pool.acquire() as conn:
                    n = await cleanup_zombies_on_startup(conn, cfg)
                if n:
                    _logger.warning(
                        "startup: cleaned %d zombie subagent(s) "
                        "(heartbeat_timeout_after_restart)", n,
                    )
            except Exception:
                _logger.exception("subagent zombie cleanup failed at startup")
            # 0.6.0 D-1(T3/§5.2): mission 重启恢复 —— 运行中 mission 统一置
            # escalated(等用户裁决; 已完成里程碑按 plan.status 续跑跳过)。
            try:
                from private_agent.core.mission_runner import (
                    cleanup_missions_on_startup,
                )

                # 2026-08-31: 原实现直接复用上方 `async with` 块遗留的 conn ——
                # 该块结束时连接已归还池, 再 execute 必抛 asyncpg InterfaceError
                # "connection has been released back to the pool", 每次启动必报,
                # mission 重启恢复实际静默失效。此处自行 acquire, 与同函数内
                # 其余 DB 操作(KM 自检/僵尸子代理清理)写法保持一致。
                async with db._pool.acquire() as conn:
                    _n_missions = await cleanup_missions_on_startup(conn, cfg)
                if _n_missions > 0:
                    _logger.info(
                        "startup: %d interrupted mission(s) -> escalated",
                        _n_missions,
                    )
            except Exception:  # noqa: BLE001
                _logger.exception("mission cleanup failed at startup")
        except Exception as e:
            _logger.warning(f"DB schema migration failed at startup: {e}")
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from private_agent.storage.ttl_cleanup import schedule_ttl_cleanup
    _scheduler = AsyncIOScheduler()
    schedule_ttl_cleanup(_scheduler, cfg)
    # 0.5.0 P1: 主智能体监控 —— 周期指标采集(60s 默认, config 可覆盖)
    try:
        from private_agent.core.metrics_collector import MetricsCollector

        interval = float(
            (cfg.get("system") or {}).get("metrics", {}).get(
                "interval_sec", 60.0
            )
        )
        collector = MetricsCollector(db=db, interval_sec=interval)
        # 2026-12-01: 双通道注入。app.state 是旧路径(WS 端点 + monitor 提示词
        # 摘要读取), 保留不动; 模块级单例供工具 handler / ReactLoop 取用,
        # 不依赖 app 对象身份。
        from private_agent.core.metrics_collector import set_collector

        set_collector(collector)
        app.state.metrics_collector = collector

        async def _collect_metrics_job() -> None:
            if db._pool is None:
                return
            try:
                async with db._pool.acquire() as conn:
                    await collector.collect_once(conn)
            except Exception:  # noqa: BLE001 - 采集失败不阻塞主流程
                _logger.warning("metrics collect job failed", exc_info=True)

        # 启动后 15s 首采(等 DB 池就绪), 之后按间隔
        _scheduler.add_job(
            _collect_metrics_job, "interval",
            seconds=interval,
            next_run_time=datetime.now() + timedelta(seconds=15),
            id="system_metrics_collector",
            max_instances=1,
            coalesce=True,
        )
    except Exception:  # noqa: BLE001
        _logger.warning("metrics collector init failed", exc_info=True)
    _scheduler.start()
    # 2026-12-15: 后台预热 embedding —— search_lessons 首次调用冷启动（加载 bge 模型）
    # 实测超 30s tool timeout。走 search_lessons 同一模块单例 `_EMB_SVC`（warm 的就是
    # 它调用的那个实例）；不阻塞启动、失败仅告警（检索有降级路径）。
    async def _warm_embedding() -> None:
        try:
            from private_agent.tools.builtins import search_lessons as _sl

            svc = _sl._get_embedding_svc()
            await svc.embed_single("warmup")
            _logger.info("embedding warm-up done (search_lessons ready)")
        except Exception as e:  # noqa: BLE001 - 预热失败不影响启动
            _logger.warning("embedding warm-up failed: %s", e)

    try:
        app.state._warm_embedding_task = asyncio.create_task(_warm_embedding())
    except Exception:  # noqa: BLE001
        _logger.warning("embedding warm-up task spawn failed", exc_info=True)


async def _load_cfg_with_runtime() -> dict:
    """加载 config.yaml 并合并 config_runtime 运行时覆盖(蓝图 §2.12, runtime > yaml)。

    设置页对 provider/MCP 的修改写入 config_runtime 后, 后续对话即用合并后的配置。
    """
    conn = await db.connect()
    try:
        return await loader.load_config_with_overrides(conn)
    finally:
        await conn.close()


async def _restore_keys_from_runtime() -> None:
    """从 config_runtime 读取 models.providers.*.api_key_encrypted, 解密后设置环境变量。

    设置页录入的 API key 重启后依赖此恢复(否则 env 丢失 → 模型 401)。
    """
    import os

    from private_agent.config import secrets

    master_hex = os.environ.get("PA_MASTER_KEY", "")
    if not master_hex:
        return  # 无 master key 则跳过(从未在设置页录入过 key)
    try:
        master = bytes.fromhex(master_hex)
    except ValueError:
        return
    async with db._pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT key, value FROM config_runtime WHERE key LIKE 'models.providers.%.api_key_encrypted'"
        )
    for row in rows:
        key_path = row["key"]  # models.providers.deepseek.api_key_encrypted
        # 0.5.1 修复(2026-08-10 蒋先生反馈"kimi key 重打包后丢失"): 原实现
        # parts[2] 只取第 3 段 —— 含点的 provider 名(kimi-k2.6)被截成
        # kimi-k2 → 环境变量名错位 → key 读不到。改为取"providers." 后
        # 最后一个点分割(与 loader._get_runtime_overrides 语义一致)。
        prefix = "models.providers."
        if not key_path.startswith(prefix):
            continue
        rest = key_path[len(prefix):]
        prov_name, field = rest.rsplit(".", 1)
        if field != "api_key_encrypted":
            continue
        try:
            # asyncpg JSONB 返回 JSON 字符串, 需先解析为 dict(decrypt 期望 dict)
            import json as _json

            encrypted = (
                _json.loads(row["value"])
                if isinstance(row["value"], str)
                else row["value"]
            )
            plain = secrets.decrypt_api_key(encrypted, master)
        except Exception:  # noqa: BLE001
            continue
        os.environ[f"PA_{prov_name.upper()}_API_KEY"] = plain


def _configure_logger(cfg: dict) -> None:
    """B1 P1-2: 从 cfg 读 file_path 并配置 logger(FileHandler 失败时降级仅 stdout)。"""
    global _logger
    obs_cfg = cfg.get("observability", {}).get("logging", {})
    file_path = obs_cfg.get("file_path")
    level = obs_cfg.get("level", "INFO").upper()
    level_int = getattr(logging, level, logging.INFO)
    expanded_path = os.path.expandvars(file_path) if file_path else None
    try:
        _logger = setup_logger(
            "private_agent.main", level=level_int, file_path=expanded_path
        )
    except (OSError, PermissionError) as e:
        # FileHandler 创建失败(路径不可写/权限不足)时降级仅 StreamHandler
        _logger = setup_logger("private_agent.main", level=level_int)
        _logger.warning(f"FileHandler setup failed, fallback to stdout only: {e}")


def _inject_rag_paths(cfg: dict) -> None:
    """2026-08-12 方案1: 从合并配置读取 extra_python_path 并注入 sys.path。

    打包版 venv 不含 torch/FlagEmbedding 等重型 ML 依赖。用户在设置页
    填入本地 ML 依赖目录后, 启动时通过此函数注入 sys.path, 后续
    _embed_worker_fn / _rerank_worker_fn 的 `from FlagEmbedding import ...`
    即可命中。

    必须在 uvicorn.run 之前调用 —— ProcessPoolExecutor spawn 模式会
    继承主进程 sys.path, 主进程注入后 worker 自然能命中。

    Args:
        cfg: 合并后的配置 dict(含 config_runtime 覆盖)。
    """
    emb_cfg = (cfg.get("kb") or {}).get("embedding") or {}
    extra_path = emb_cfg.get("extra_python_path", "")
    if extra_path:
        from private_agent.knowledge.embedding_service import apply_extra_python_path

        apply_extra_python_path(extra_path)
        if _logger:
            _logger.info(f"RAG extra_python_path applied: {extra_path}")


@app.on_event("shutdown")
async def _on_shutdown() -> None:
    """关闭钩子:停止 scheduler + 关闭 MCP 客户端 + 关闭连接池。

    2026-09-11(session-85 断连诊断): 补优雅退出日志。
    此前退出路径无任何日志 —— agent.log 中"用户手动重启 PA"与"进程崩溃
    后被 Electron SidecarManager 自动拉起"留下的痕迹完全相同(都只有一行
    "Sidecar started"), 无法区分。补日志后判定规则:
      - 有 "Sidecar shutdown: begin" 记录 → 优雅退出(用户重启 / SIGTERM)
      - 只有 "Sidecar started" 而无 shutdown 记录 → 崩溃或强杀(OOM 等),
        需另查 stderr / Windows 事件日志
    """
    global _scheduler
    uptime = time.monotonic() - _STARTED_MONO if _STARTED_MONO else None
    _logger.info(
        "Sidecar shutdown: begin graceful exit (uptime=%s)",
        f"{uptime:.1f}s" if uptime is not None else "unknown",
    )
    scheduler_stopped = False
    if _scheduler is not None and _scheduler.running:
        _scheduler.shutdown(wait=False)
        scheduler_stopped = True
    # 断开 MCP 客户端(进程级单例, 装配用)
    mcp_ok = True
    try:
        await _mcp_manager.close_all()
    except Exception:  # noqa: BLE001
        mcp_ok = False
    await db.close_pool()
    _logger.info(
        "Sidecar shutdown: done (scheduler=%s mcp=%s db=closed)",
        "stopped" if scheduler_stopped else "idle",
        "ok" if mcp_ok else "error",
    )


def _git_revision() -> tuple[str, int] | None:
    """读取当前代码版本: (short HEAD, 未提交文件数)。

    2026-12-03: 后端 `uvicorn.run(app)` 是 reload=False, 修改源文件**不会**
    影响已在运行的进程。判断"某个 commit 是否生效"原本只能手工比对进程
    启动时间与提交时间 —— 当天就因为差 6 分钟误判过一次。启动日志带上
    版本号后, 一眼对得上。

    打包版(PyInstaller)没有 .git 或没有 git 命令 → 返回 None, 日志记
    unknown, 不影响启动。
    """
    import subprocess
    from pathlib import Path

    try:
        root = Path(__file__).resolve().parent
        while root != root.parent and not (root / ".git").exists():
            root = root.parent
        if not (root / ".git").exists():
            return None
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        if head.returncode != 0 or not head.stdout.strip():
            return None
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True, text=True, timeout=5,
        )
        dirty = (
            len([ln for ln in status.stdout.splitlines() if ln.strip()])
            if status.returncode == 0
            else 0
        )
        return head.stdout.strip(), dirty
    except Exception:  # noqa: BLE001 - 版本信息取不到不能影响启动
        return None


def run_sidecar() -> None:
    """启动 Sidecar:从 config.yaml 读取端口,uvicorn 监听(蓝图 §2.2 + §9.13)."""
    import uvicorn

    global _logger
    cfg = loader.load_config()
    # B1 P1-2: 配置 file_path(展开环境变量)
    _configure_logger(cfg)
    # 阶段二批次 1: 确保 admin token 可用(缺失时生成并持久化到 backend/.env)
    try:
        ensure_admin_token()
    except Exception:  # noqa: BLE001
        _logger.warning("admin token ensure failed (fallback to env)", exc_info=True)
    # 2026-08-12 方案1: 注入用户配置的 RAG ML 依赖路径(打包版 venv 缺 torch 等)
    # 必须在 uvicorn.run 之前 —— ProcessPoolExecutor spawn 继承主进程 sys.path
    try:
        import asyncio

        from private_agent.storage import db

        async def _load_merged_cfg() -> dict:
            conn = await db.connect()
            try:
                return await loader.load_config_with_overrides(conn)
            finally:
                await conn.close()

        merged_cfg = asyncio.run(_load_merged_cfg())
        _inject_rag_paths(merged_cfg)
    except Exception:  # noqa: BLE001
        _logger.warning("RAG extra_python_path inject failed (fallback to yaml-only)", exc_info=True)
        _inject_rag_paths(cfg)
    host = cfg["server"]["http"]["host"]
    http_port = cfg["server"]["http"]["port"]
    # 2026-09-11(session-85 断连诊断): 记录启动时刻, 供 shutdown 日志报告 uptime
    global _STARTED_MONO
    _STARTED_MONO = time.monotonic()
    # 2026-12-03: 启动日志带上代码版本 —— 后端没有热重载(uvicorn reload=False),
    # 改文件不影响运行中的进程, 判断"某个 commit 是否已生效"原本只能手工比对
    # 进程启动时间与提交时间, 极易出错(当天就误判过一次)。
    _rev = _git_revision()
    _logger.info(
        "Sidecar started: host=%s http_port=%s git=%s dirty=%s",
        host,
        http_port,
        _rev[0] if _rev else "unknown",
        _rev[1] if _rev else "unknown",
    )
    uvicorn.run(app, host=host, port=http_port)


if __name__ == "__main__":
    run_sidecar()