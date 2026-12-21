"""能力引用解析注册表（capability_registry）。

依据 `docs/spec-2026-12-13-task-signature-and-gates.md` §1.6.3 / §2.2。

## 两级解析：写入宽松，使用严格

| 时点 | 要求 |
|---|---|
| 写入（门二） | `tool:builtin:*` **必须**存在于本地工具注册表；`tool:mcp:*` 允许未装配（只校验语法） |
| 使用（召回/调用前） | 动态解析；失败 → 该步骤标「当前不可用」+ 原因，**经验不整体作废** |

原因：iFinD 曾全 `enabled=False`；若写入要求"必须已装配"，金融取数类经验一条都写不进。
反过来，使用时不严格就是静默给出过时方法。

## 本地工具名单（动态收集，勿硬编码）

`collect_local_tool_names()`：
1. 扫描 `private_agent.tools.builtins` 包内所有模块的模块级 `ToolDef` 与 `list[ToolDef]`；
2. 补上**函数内动态构造**因而扫描不到的 4 个：`delegate_subtask`、`mission_create`、
   `mission_status`、`mission_control`（见各模块 `build_*` 函数）。

## MCP server 名单（必须动态读配置）

实测 `config.yaml` 的 `tools.mcp.servers` 为 `[]`，真实列表在 `config_runtime`
（经 `loader.load_config_with_overrides(conn)` 合并）。server id 形如
`hexin-ifind-ds-stock-mcp`（带 `-mcp` 后缀），**不得硬编码**。

实时工具名来源：`live_tools_provider(server_id) -> list[str] | None`。
默认实现读 `MCPToolManager._tools_cache`（不主动连接）；缓存缺失返回 None（→ `mcp_unverified`）。
"""
from __future__ import annotations

import logging
import pkgutil
import time
from dataclasses import dataclass
from typing import Any, Callable

from private_agent.core.capability_ref import CapabilityRef

logger = logging.getLogger(__name__)

__all__ = [
    "CapabilityRegistry",
    "Resolution",
    "collect_local_tool_names",
]

# 函数内动态构造、模块级扫描不到的本地工具（行号见注释，改代码时同步）
_DYNAMIC_LOCAL_TOOLS = frozenset({
    "delegate_subtask",   # tools/builtins/delegate_subtask.py::build_delegate_subtask_tool
    "mission_create",     # tools/builtins/mission_tools.py::build_mission_tools (~403)
    "mission_status",     # 同上 (~486)
    "mission_control",    # 同上 (~504)
})

_LOCAL_NAMES: set[str] | None = None


def collect_local_tool_names(refresh: bool = False) -> set[str]:
    """收集全部本地（非 MCP）工具名。动态扫描 + 4 个动态构造补齐。"""
    global _LOCAL_NAMES
    if _LOCAL_NAMES is not None and not refresh:
        return set(_LOCAL_NAMES)

    import importlib

    from private_agent.tools.defs import ToolDef

    names: set[str] = set()
    try:
        import private_agent.tools.builtins as _builtins_pkg

        for mod_info in pkgutil.iter_modules(_builtins_pkg.__path__):
            try:
                mod = importlib.import_module(
                    f"private_agent.tools.builtins.{mod_info.name}"
                )
            except Exception as e:  # noqa: BLE001 - 单个模块导入失败不拖垮名单
                logger.warning(
                    "capability_registry: builtins 模块导入失败 %s: %s",
                    mod_info.name, e,
                )
                continue
            for v in vars(mod).values():
                if isinstance(v, ToolDef):
                    names.add(v.name)
                elif isinstance(v, (list, tuple)):
                    for x in v:
                        if isinstance(x, ToolDef):
                            names.add(x.name)
    except Exception as e:  # noqa: BLE001
        logger.warning("capability_registry: 扫描 builtins 包失败: %s", e)

    names |= set(_DYNAMIC_LOCAL_TOOLS)
    _LOCAL_NAMES = names
    return set(names)


@dataclass(frozen=True)
class Resolution:
    """一条 ref 的解析结果。

    Attributes:
        ref: 被解析的引用。
        ok: 是否**当前可用**（使用侧严格语义）。
        code: 结果码（见下）。
        detail: 人可读原因（写日志/展示用）。
    """

    ref: CapabilityRef
    ok: bool
    code: str
    detail: str = ""

    @property
    def write_allowed(self) -> bool:
        """写入侧（门二）是否放行（§1.6.3 宽松）。

        - `tool:builtin:*`：必须存在于本地注册表（拦幻觉内置名 —— A3）
        - `tool:mcp:*` / `skill:*` / `lesson:*`：语法合法即放行（MCP 可能只是未装配）
        """
        if self.ref.kind == "builtin":
            return self.ok
        return True

    @property
    def unavailable_text(self) -> str:
        """使用侧标注（A8：不得静默降级）。"""
        if self.ok:
            return ""
        return f"当前不可用（{self.code}）: {self.ref.raw}"


class CapabilityRegistry:
    """ref → 可用性判定（配置驱动，不硬编码 server 名单）。

    Args:
        cfg: 合并 runtime 覆盖后的配置 dict（`loader.load_config_with_overrides`）。
        local_tool_names: 覆盖本地工具名单（测试用；None = `collect_local_tool_names()`）。
        live_tools_provider: `callable(server_id) -> list[str] | None`；
            None = 默认读 `MCPToolManager._tools_cache`。
        ttl: live 工具名缓存秒数（默认 60）。
    """

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        local_tool_names: set[str] | None = None,
        live_tools_provider: Callable[[str], list[str] | None] | None = None,
        ttl: float = 60.0,
    ) -> None:
        self._cfg = cfg or {}
        self._local = (
            set(local_tool_names) if local_tool_names is not None
            else collect_local_tool_names()
        )
        self._ttl = max(0.0, float(ttl))
        self._live_provider = live_tools_provider or _default_live_provider
        self._live_cache: dict[str, tuple[float, list[str] | None]] = {}
        self._servers: dict[str, dict[str, Any]] = self._read_servers(self._cfg)

    # ── 配置读取（动态）──────────────────────────────────────────────────
    @staticmethod
    def _read_servers(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
        mcp = ((cfg.get("tools") or {}).get("mcp") or {})
        raw = mcp.get("servers") or []
        out: dict[str, dict[str, Any]] = {}
        if isinstance(raw, list):
            for s in raw:
                if isinstance(s, dict) and s.get("id"):
                    out[str(s["id"])] = s
        return out

    def server_ids(self) -> list[str]:
        return list(self._servers.keys())

    @property
    def local_tool_names(self) -> set[str]:
        """本地（非 MCP）工具名集合副本（门一锚点检测用）。"""
        return set(self._local)

    def server_config(self, server_id: str) -> dict[str, Any] | None:
        return self._servers.get(server_id)

    def is_enabled(self, server_id: str) -> bool:
        s = self._servers.get(server_id)
        if s is None:
            return False
        # 缺省视为启用（配置里通常显式写 enabled）
        return bool(s.get("enabled", True))

    # ── live 工具名 ──────────────────────────────────────────────────────
    def live_tools(self, server_id: str) -> list[str] | None:
        """该 server 的实时工具名（缓存 ttl）；拿不到返回 None。"""
        now = time.monotonic()
        hit = self._live_cache.get(server_id)
        if hit is not None and (now - hit[0]) < self._ttl:
            return hit[1]
        try:
            names = self._live_provider(server_id)
        except Exception as e:  # noqa: BLE001 - provider 异常视为不可校验
            logger.warning(
                "capability_registry: live provider failed server=%s err=%s",
                server_id, e,
            )
            names = None
        if names is not None:
            names = [str(n) for n in names]
        self._live_cache[server_id] = (now, names)
        return names

    # ── 解析 ──────────────────────────────────────────────────────────────
    def resolve(self, ref: CapabilityRef) -> Resolution:
        """解析一条 ref 的当前可用性。"""
        if ref.kind == "builtin":
            if ref.name in self._local:
                return Resolution(ref, True, "resolved")
            return Resolution(
                ref, False, "builtin_unknown",
                f"本地工具注册表无此工具: {ref.name}",
            )

        if ref.kind == "mcp":
            srv = self._servers.get(ref.server)
            if srv is None:
                return Resolution(
                    ref, False, "mcp_unconfigured",
                    f"配置中无 server: {ref.server}",
                )
            if not self.is_enabled(ref.server):
                return Resolution(
                    ref, False, "mcp_disabled",
                    f"server {ref.server} 当前 enabled=false",
                )
            names = self.live_tools(ref.server)
            if names is None:
                # 未装配/拿不到实时名单：按 §1.6.3 使用侧无法确认 → 标不可用
                return Resolution(
                    ref, False, "mcp_unverified",
                    f"server {ref.server} 无实时工具清单（未连接或未缓存）",
                )
            if ref.tool not in names:
                return Resolution(
                    ref, False, "mcp_tool_unknown",
                    f"server {ref.server} 无工具: {ref.tool}",
                )
            return Resolution(ref, True, "resolved")

        if ref.kind == "skill":
            # M1 不接 skill loader；保留语义占位（M2 可注入 skill 名单）
            return Resolution(
                ref, False, "skill_unresolved",
                "skill 解析未接入（M1 仅实现 tool:* 两轨）",
            )

        if ref.kind == "lesson":
            return Resolution(
                ref, False, "lesson_unresolved",
                "lesson 解析未接入（M1 仅实现 tool:* 两轨）",
            )

        return Resolution(ref, False, "bad_kind", f"未知 kind: {ref.kind!r}")


def _default_live_provider(server_id: str) -> list[str] | None:
    """默认 live 工具名来源：读 MCPToolManager 缓存（不主动连接）。

    缓存结构 `_tools_cache[sid] = list[ToolDef]`（ToolDef.name 为 `mcp__sid__tool`）。
    """
    try:
        from private_agent.tools.mcp_tools import get_mcp_manager

        mgr = get_mcp_manager()
        defs = getattr(mgr, "_tools_cache", {}).get(server_id)
        if not defs:
            return None
        out: list[str] = []
        prefix = f"mcp__{server_id}__"
        for d in defs:
            n = getattr(d, "name", "")
            if n.startswith(prefix):
                out.append(n[len(prefix):])
        return out or None
    except Exception:  # noqa: BLE001 - 管理器未初始化等
        return None
