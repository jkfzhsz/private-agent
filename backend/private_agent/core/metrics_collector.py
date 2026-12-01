"""0.5.0 P1: 系统指标采集器(主智能体监控数据源)。

职责:
1. 周期性采集系统级指标(CPU/内存/进程) —— psutil
2. 采集服务级指标(WS 连接数/活跃 turn 数) —— 由 main.py 注入计数器
3. 聚合 react_events(会话 token 用量/工具失败率) —— 落库 system_metrics

设计(见 docs/next-phase-plan-2026-08-08-four-windows.md §4.1):
- 默认 60s 间隔, apscheduler 后台任务驱动(轻量, 不阻塞请求)
- 指标以 (kind, name, ts) 维度存储, 消费方按 name 过滤 + ts 范围聚合
- 采集失败不抛出(静默降级, 记录 meta.error), 保证监控链路不影响主流程
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

# 采集间隔(秒), config 可覆盖: config.system.metrics.interval_sec
DEFAULT_INTERVAL_SEC = 60.0
# 指标保留窗口: 仅保留最近 N 小时(防无限膨胀)
METRICS_RETENTION_HOURS = 72
# 每轮采集批量写入上限(防慢连接拖垮采集)
BATCH_INSERT_LIMIT = 200
# 采集单实例锁 key(advisory lock 固定值, 全库唯一即可)
_ADVISORY_LOCK_KEY = 0x50415F4D  # "PA_M"

# ── 模块级单例(2026-12-01) ────────────────────────────────────────────────
# 原通道是 app.state.metrics_collector。实测该通道是有效的(ws_conns 恒为 1
# 证明 ws_endpoint 里的 collector 非 None), 但工具 handler 里靠
# `from private_agent.main import app` 取实例, 隐含依赖"handler 必在主进程"
# 这一前提 —— 子代理/子进程场景会拿到一个未跑 lifespan 的空 app。模块级
# 访问器与进程共存亡, 不依赖任何 app 对象身份, 供工具 handler 与 ReactLoop
# 共用。
_INSTANCE: "MetricsCollector | None" = None


def set_collector(collector: "MetricsCollector | None") -> None:
    """注册采集器单例(main.py lifespan 启动时调用)。"""
    global _INSTANCE
    _INSTANCE = collector


def get_collector() -> "MetricsCollector | None":
    """取采集器单例; 未初始化返回 None(调用方需自行降级)。"""
    return _INSTANCE


class MetricsCollector:
    """周期采集系统/服务/会话指标并落库 system_metrics。

    Args:
        db: asyncpg 连接池工厂(可调用返回连接)。
        interval_sec: 采集间隔(秒)。
    """

    def __init__(
        self,
        db: Any,
        interval_sec: float = DEFAULT_INTERVAL_SEC,
    ) -> None:
        self._db = db
        self._interval_sec = interval_sec
        # 外部注入的运行时计数器(由 main.py 每轮更新):
        # ws_conns / active_turns / provider_ok / provider_fail
        self.runtime_stats: dict[str, float] = {}
        self._last_run: datetime | None = None

    async def collect_once(self, conn: asyncpg.Connection) -> dict[str, float]:
        """采集一次并落库(单实例守卫), 返回本次指标 dict。

        2026-12-01: 观测到同一分钟出现 32 行(其余 16 行)的并发写窗口 —— 多个
        进程/lifespan 重入都会跑调度任务, 同 (ts,name) 被重复写入。用 PG advisory
        lock 保证任一时点只有一个实例写库; 拿不到锁直接跳过本轮(下周期再采),
        不排队不阻塞。锁不可用时降级放行, 不因监控自身故障影响主流程。
        """
        try:
            got = await conn.fetchval(
                "SELECT pg_try_advisory_lock($1)", _ADVISORY_LOCK_KEY
            )
        except Exception as e:  # noqa: BLE001 - 锁机制不可用则降级放行
            logger.debug("metrics: advisory lock 不可用, 降级放行: %s", e)
            got = True
        if not got:
            logger.debug("metrics: 另一实例正在采集, 跳过本轮")
            return {}
        try:
            return await self._collect_once_impl(conn)
        finally:
            try:
                await conn.execute(
                    "SELECT pg_advisory_unlock($1)", _ADVISORY_LOCK_KEY
                )
            except Exception:  # noqa: BLE001 - 连接已断则由 PG 自动回收
                pass

    async def _collect_once_impl(self, conn: asyncpg.Connection) -> dict[str, float]:
        """采集一次并落库, 返回本次指标 dict(供测试断言/即时 system_status)。"""
        now = datetime.now(timezone.utc)
        rows: list[tuple[str, str, float, dict]] = []

        # ── 系统级(psutil, 不可用时跳过) ─────────────────────────────────
        try:
            import psutil

            vm = psutil.virtual_memory()
            # 2026-12-01: 0.2s 窗口只取瞬时切片 —— 无涯自身跑一次诊断(sandbox-center
            # 57% + python 25%)即可把读数顶到 100% 并落库, 而 8 核空闲实为 712%。
            # 采集周期 60s, 改用 1s 区间均值, 多花的 0.8s 可忽略。
            rows.append(("system", "cpu_percent", psutil.cpu_percent(interval=1.0), {}))
            rows.append(("system", "ram_used_mb", round(vm.used / 1024 / 1024, 1), {}))
            rows.append(("system", "ram_percent", vm.percent, {}))
            rows.append(("system", "process_count", float(len(psutil.pids())), {}))
        except ImportError:
            pass
        except Exception as e:  # noqa: BLE001
            logger.warning("metrics: psutil 采集失败: %s", e)

        # ── 服务级 ───────────────────────────────────────────────────────
        # ws_conns 用运行时计数器(WS 连接增减只在内存里有意义)。
        # active_turns / provider_ok / provider_fail 2026-12-01 起改从
        # react_events 聚合 —— 原实现只声明了这三个 key, 全仓无任何写入点,
        # 自 0.5.0 上线起恒为 0(假数据)。改 DB 聚合的附带好处: 重启不清零,
        # 且与 tool_calls 共用窗口, 指标之间可比。
        rows.append(
            ("system", "ws_conns", float(self.runtime_stats.get("ws_conns", 0.0)), {})
        )
        try:
            for name, value in (await self._aggregate_service_metrics(conn, now)).items():
                rows.append(("system", name, value, {}))
        except Exception as e:  # noqa: BLE001 - 聚合失败降级, 不中断采集
            logger.warning("metrics: 服务级聚合失败, 回退运行时计数器: %s", e)
            for name in ("active_turns", "provider_ok", "provider_fail"):
                rows.append(
                    ("system", name, float(self.runtime_stats.get(name, 0.0)), {})
                )

        # ── 会话级(react_events 聚合: 最近 30 分钟) ─────────────────────
        try:
            agg = await self._aggregate_session_metrics(conn, now)
            for session_id, metrics in agg.items():
                for name, value in metrics.items():
                    rows.append(("session", name, value, {"session_id": session_id}))
        except Exception as e:  # noqa: BLE001
            logger.warning("metrics: react_events 聚合失败: %s", e)

        # ── 落库(批量, 限流) ────────────────────────────────────────────
        if rows:
            await conn.executemany(
                """
                INSERT INTO system_metrics (ts, kind, session_id, name, value, meta)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                [
                    (now, kind, meta.get("session_id"), name, value,
                     json.dumps(meta, ensure_ascii=False))
                    for kind, name, value, meta in rows
                ],
            )
        # 清理过期指标(每次采集顺带, 低频)
        try:
            await conn.execute(
                "DELETE FROM system_metrics WHERE ts < $1",
                now - timedelta(hours=METRICS_RETENTION_HOURS),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("metrics: 清理过期指标失败: %s", e)
        self._last_run = now
        return {name: value for _, name, value, _ in rows}

    async def _aggregate_session_metrics(
        self,
        conn: asyncpg.Connection,
        now: datetime,
    ) -> dict[int, dict[str, float]]:
        """聚合 react_events 最近 30 分钟, 按会话统计 token 用量/工具失败率。

        Returns:
            {session_id: {turn_count, tool_calls, tool_failures, total_tokens}}
        """
        cutoff = now - timedelta(minutes=30)
        rows = await conn.fetch(
            """
            SELECT session_id,
                   event_type,
                   COUNT(*) AS cnt
            FROM react_events
            WHERE created_at >= $1
            GROUP BY session_id, event_type
            """,
            cutoff,
        )
        agg: dict[int, dict[str, float]] = {}
        for r in rows:
            sid = r["session_id"]
            if sid is None:
                continue
            d = agg.setdefault(sid, {
                "turn_count": 0.0, "tool_calls": 0.0,
                "tool_failures": 0.0, "total_tokens": 0.0,
                "input_tokens": 0.0, "output_tokens": 0.0,
                "cached_tokens": 0.0, "cache_hit_rate": 0.0,
            })
            et = r["event_type"]
            if et == "final":
                d["turn_count"] += r["cnt"]
            elif et == "tool_call":
                d["tool_calls"] += r["cnt"]
            elif et == "tool_error":
                d["tool_failures"] += r["cnt"]
        # token 精确聚合(2026-08-18: 替代 delta/thinking 条数粗估 ——
        # 消费 token_usage 事件的真实用量, 含 cached_tokens/命中率)
        usage_rows = await conn.fetch(
            """
            SELECT session_id, payload FROM react_events
            WHERE event_type = 'token_usage' AND created_at >= $1
            """,
            cutoff,
        )
        for r in usage_rows:
            sid = r["session_id"]
            if sid is None:
                continue
            p = r["payload"]
            if isinstance(p, str):
                try:
                    p = json.loads(p)
                except Exception:  # noqa: BLE001
                    p = {}
            p = p or {}
            d = agg.setdefault(sid, {
                "turn_count": 0.0, "tool_calls": 0.0,
                "tool_failures": 0.0, "total_tokens": 0.0,
                "input_tokens": 0.0, "output_tokens": 0.0,
                "cached_tokens": 0.0, "cache_hit_rate": 0.0,
            })
            d["total_tokens"] += float(p.get("total_tokens") or 0)
            d["input_tokens"] += float(p.get("input_tokens") or 0)
            d["output_tokens"] += float(p.get("output_tokens") or 0)
            d["cached_tokens"] += float(p.get("cached_tokens") or 0)
        for d in agg.values():
            inp = d["input_tokens"]
            d["cache_hit_rate"] = round(d["cached_tokens"] / inp, 4) if inp > 0 else 0.0
        return agg

    async def _aggregate_service_metrics(
        self,
        conn: asyncpg.Connection,
        now: datetime,
    ) -> dict[str, float]:
        """聚合全局服务级指标(不按会话拆分)。

        2026-12-01: 取代从未被写入的 runtime_stats 三项。三项语义:

        - active_turns: 最近 5 分钟仍有活动事件的会话数(近似"在跑的轮次")。
          窗口取 5 分钟而非 1 分钟 —— 单次长模型调用可能 2~3 分钟不产事件,
          窗口太窄会把正在跑的轮次误判为 0。
        - provider_ok: 最近 30 分钟 token_usage 事件数(每次成功调用落一条),
          窗口与 tool_calls / tool_failures 对齐, 便于横向比较。
        - provider_fail: 同窗口 error 事件中 stage=resilience 的条数 ——
          即"模型链全灭"(判据见 10-27 vision 空链诊断)。

        Returns:
            {active_turns, provider_ok, provider_fail}
        """
        active = await conn.fetchval(
            """
            SELECT COUNT(DISTINCT session_id)
            FROM react_events
            WHERE created_at >= $1
              AND session_id IS NOT NULL
              AND event_type IN ('thinking', 'delta', 'tool_call', 'tool_result')
            """,
            now - timedelta(minutes=5),
        )
        row = await conn.fetchrow(
            """
            SELECT
              COUNT(*) FILTER (WHERE event_type = 'token_usage') AS ok,
              COUNT(*) FILTER (
                WHERE event_type = 'error'
                  AND (payload::jsonb ->> 'stage') = 'resilience'
              ) AS fail
            FROM react_events
            WHERE created_at >= $1
            """,
            now - timedelta(minutes=30),
        )
        return {
            "active_turns": float(active or 0),
            "provider_ok": float(row["ok"] or 0) if row is not None else 0.0,
            "provider_fail": float(row["fail"] or 0) if row is not None else 0.0,
        }

    async def query(
        self,
        conn: asyncpg.Connection,
        *,
        names: list[str] | None = None,
        since_hours: float = 24.0,
        session_id: int | None = None,
        limit: int = 500,
    ) -> list[dict]:
        """查询历史指标(供 system_metrics_query 工具)。

        Args:
            names: 指标名过滤(空=全部)。
            since_hours: 最近 N 小时。
            session_id: 会话过滤(可选)。
            limit: 返回条数上限。

        Returns:
            [{ts, kind, session_id, name, value, meta}]
        """
        where = ["ts >= $1"]
        params: list[Any] = [
            datetime.now(timezone.utc) - timedelta(hours=since_hours),
        ]
        if names:
            where.append(f"name = ANY(${len(params) + 1})")
            params.append(list(names))
        if session_id is not None:
            where.append(f"session_id = ${len(params) + 1}")
            params.append(session_id)
        sql = (
            "SELECT ts, kind, session_id, name, value, meta "
            "FROM system_metrics WHERE "
            + " AND ".join(where)
            + f" ORDER BY ts DESC LIMIT {int(limit)}"
        )
        rows = await conn.fetch(sql, *params)
        return [dict(r) for r in rows]

    async def latest_summary(
        self,
        conn: asyncpg.Connection,
        *,
        since_hours: float = 1.0,
    ) -> str:
        """生成最近指标摘要文本(主智能体注入用, ≤400 token)。

        Returns:
            形如 "[System Metrics] 最近1小时: cpu 38% · ram 62% · ws 4/4 · ..."
            无数据时返回空字符串。
        """
        rows = await self.query(
            conn, since_hours=since_hours, limit=300
        )
        if not rows:
            return ""
        # 按 name 聚合最近值 —— query() 是 ORDER BY ts DESC, 首条即最新,
        # 因此只收首次出现的值。
        # 2026-12-01 修复: 原实现 `latest[name] = value` 无条件覆盖, 循环结束后
        # 留下的是窗口内**最旧**一条。开机瞬间 cpu 99% 的冷启动峰值因此长期
        # 冒充"当前值"(实测注入 99.2%, 而 psutil 现采 33.6%), 且数值看着像
        # 正常峰值, 不报错、不异常, 极难察觉 —— 直到它与实采对比。
        latest: dict[str, float] = {}
        by_name: dict[str, list[float]] = {}
        for r in rows:
            if r["name"] not in latest:
                latest[r["name"]] = r["value"]
            by_name.setdefault(r["name"], []).append(float(r["value"]))
        # 2026-12-01(指标可信化): 单点值仍会被瞬时尖峰污染 —— 无涯自身跑一次诊断
        # 就能把 cpu_percent 顶到 100% 并写库, 而 8 核实际空闲 712%。比率类(cpu/ram)
        # 改报窗口 P50 中位数 + 峰值, 反映稳态; 状态量(ws_conns/active_turns)与计数类
        # (tool_failures/total_tokens)仍用最新值, 中位数对它们无意义。
        def _p50(vals: list[float]) -> float:
            s = sorted(vals)
            m = len(s) // 2
            return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2.0

        parts: list[str] = []
        for name, value in latest.items():
            if name == "cpu_percent":
                # 只取最近 15 个样本(约 15 分钟): 窗口取满 1 小时会把一小时前的
                # 满载拖进中位数, 反映不了当下; 15 条足以平滑单次尖峰。
                vals = (by_name.get(name) or [value])[:15]
                parts.append(
                    f"cpu 中位 {_p50(vals):.0f}% (峰值 {max(vals):.0f}%)"
                )
            elif name == "ram_percent":
                parts.append(
                    f"ram 中位 {_p50((by_name.get(name) or [value])[:15]):.0f}%"
                )
            elif name == "ws_conns":
                parts.append(f"ws {value:.0f} 连接")
            elif name == "active_turns":
                parts.append(f"活跃轮次 {value:.0f}")
            elif name == "tool_failures":
                parts.append(f"工具失败 {value:.0f} 次")
            elif name == "total_tokens":
                parts.append(f"近30min tokens≈{value:.0f}")
        if not parts:
            return ""
        return "[System Metrics] 最近" + (f"{since_hours:g}小时" if since_hours >= 1 else f"{since_hours*60:.0f}分钟") + ": " + " · ".join(parts)
