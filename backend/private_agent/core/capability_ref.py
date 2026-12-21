"""能力引用层（capability-ref）—— 经验与能力之间的寻址契约。

依据 `docs/spec-2026-12-13-task-signature-and-gates.md` §1.6。

PA 的能力分三条轨（内置工具 / MCP 工具 / 技能与经验），注册、装配、生命周期
各不相同；本模块只提供**引用规范化**，不建新表、不改装配逻辑、不引入第四套存储。

## 命名空间（§1.6.2）

```
tool:builtin:<name>              # 例：tool:builtin:code_execution
tool:mcp:<server_id>/<tool>      # 例：tool:mcp:mempalace/mempalace_search
                                 #     server_id 可含横线，用 / 分隔以消歧
skill:<skill_name>               # 例：skill:docx
lesson:<id>                      # 例：lesson:317
```

## 约束（§1.6.2）

- `procedure[].tool` **一律存 capability-ref**，不再存裸工具名。
- `*` 通配符**不允许**写入 ref —— ref 必须指向确定目标；通配只存在于
  `skill_binding` 这类装配声明里。
- `server_id` 取 `config.tools.mcp.servers[].id` 原文（实测含 `-mcp` 后缀，
  如 `hexin-ifind-ds-stock-mcp`），不得假设短名。

## 指纹归一（§1.4）

`normalize_for_fingerprint()`：`tool:mcp:*` 抹掉 server 与工具名（server 改名、
增删、换 token 都不改变"这是什么任务"）；内置/技能/经验保持原样。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "CapabilityRef",
    "CapabilityRefError",
    "WILDCARD_FORBIDDEN",
    "normalize_for_fingerprint",
    "parse_ref",
]

WILDCARD_FORBIDDEN = "*"

# 标识符：字母开头，只含字母数字下划线（内置工具 / skill 名实测均符合）
_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
# server_id：实测有 hexin-ifind-ds-stock-mcp / Searchpin / mempalace / qcc（允许大写、横线）
_SERVER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]+$")   # ≥2 字符
# MCP 工具原名：实测 mempalace_add_drawer / get_stock_financials / web_search
# （允许字母数字下划线；API 侧有个别带点/横线的，放宽到 . -）
_TOOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]+$")     # ≥2 字符
_LESSON_RE = re.compile(r"^[1-9][0-9]*$")


class CapabilityRefError(ValueError):
    """ref 语法非法。`code` 便于上层做结构化判断。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CapabilityRef:
    """一条能力引用（不可变、可哈希、可作 dict key）。

    Attributes:
        kind: `builtin` / `mcp` / `skill` / `lesson`。
        name: builtin / skill 的名字；lesson 的数字 id（字符串形式）。
        server: mcp 的 server_id（仅 kind=mcp）。
        tool: mcp 的工具原名（仅 kind=mcp）。
    """

    kind: str
    name: str = ""
    server: str = ""
    tool: str = ""

    # ── 序列化 ────────────────────────────────────────────────────────────
    @property
    def raw(self) -> str:
        """规范文本形式（写入数据库 / 日志的形态）。"""
        if self.kind == "builtin":
            return f"tool:builtin:{self.name}"
        if self.kind == "mcp":
            return f"tool:mcp:{self.server}/{self.tool}"
        if self.kind == "skill":
            return f"skill:{self.name}"
        if self.kind == "lesson":
            return f"lesson:{self.name}"
        raise CapabilityRefError("bad_kind", f"未知 kind: {self.kind!r}")

    def normalize_for_fingerprint(self) -> str:
        """指纹用归一形式（spec §1.4）：MCP 一律 `tool:mcp:*`，其余保持。"""
        if self.kind == "mcp":
            return "tool:mcp:*"
        return self.raw

    def __str__(self) -> str:  # pragma: no cover - 便捷
        return self.raw

    # ── 构造 ──────────────────────────────────────────────────────────────
    @classmethod
    def builtin(cls, name: str) -> "CapabilityRef":
        return parse_ref(f"tool:builtin:{name}")

    @classmethod
    def mcp(cls, server: str, tool: str) -> "CapabilityRef":
        return parse_ref(f"tool:mcp:{server}/{tool}")

    @classmethod
    def skill(cls, name: str) -> "CapabilityRef":
        return parse_ref(f"skill:{name}")

    @classmethod
    def lesson(cls, lesson_id: int) -> "CapabilityRef":
        return parse_ref(f"lesson:{lesson_id}")


def _fail(code: str, message: str) -> CapabilityRefError:
    return CapabilityRefError(code, message)


def parse_ref(text: str) -> CapabilityRef:
    """把文本解析为 `CapabilityRef`。

    合法形态（§1.6.2）::

        tool:builtin:<name>
        tool:mcp:<server_id>/<tool>
        skill:<name>
        lesson:<id>

    Args:
        text: 待解析文本（两侧空白会被去掉）。

    Returns:
        CapabilityRef 实例。

    Raises:
        CapabilityRefError: 语法非法。`code` 取值见下（供上层分类统计）：
            - `empty` — 空文本
            - `wildcard_forbidden` — 含 `*`（ref 必须指向确定目标）
            - `bare_name` — 裸工具名（无命名空间前缀）
            - `unknown_namespace` — 前缀不在四种之内
            - `bad_builtin_name` / `bad_skill_name` / `bad_server_id` /
              `bad_mcp_tool` / `bad_lesson_id`
    """
    if text is None:
        raise _fail("empty", "ref 为空")
    s = str(text).strip()
    if not s:
        raise _fail("empty", "ref 为空")
    if WILDCARD_FORBIDDEN in s:
        raise _fail("wildcard_forbidden", f"ref 不得含通配符 '*': {s}")

    if s.startswith("tool:builtin:"):
        name = s[len("tool:builtin:"):]
        if not _NAME_RE.match(name):
            raise _fail("bad_builtin_name", f"内置工具名非法: {name!r}")
        return CapabilityRef(kind="builtin", name=name)

    if s.startswith("tool:mcp:"):
        rest = s[len("tool:mcp:"):]
        if "/" not in rest:
            raise _fail("bad_mcp_ref", f"MCP ref 缺 <server>/<tool> 分隔: {s}")
        server, tool = rest.split("/", 1)
        if "/" in tool:
            raise _fail("bad_mcp_ref", f"MCP tool 名不得再含 '/': {s}")
        if not _SERVER_RE.match(server):
            raise _fail("bad_server_id", f"server_id 非法: {server!r}")
        if not _TOOL_RE.match(tool):
            raise _fail("bad_mcp_tool", f"MCP 工具名非法: {tool!r}")
        return CapabilityRef(kind="mcp", server=server, tool=tool)

    if s.startswith("skill:"):
        name = s[len("skill:"):]
        if not _NAME_RE.match(name):
            raise _fail("bad_skill_name", f"技能名非法: {name!r}")
        return CapabilityRef(kind="skill", name=name)

    if s.startswith("lesson:"):
        lid = s[len("lesson:"):]
        if not _LESSON_RE.match(lid):
            raise _fail("bad_lesson_id", f"lesson id 非法: {lid!r}")
        return CapabilityRef(kind="lesson", name=lid)

    if ":" not in s:
        raise _fail("bare_name", f"裸工具名（缺少命名空间前缀）: {s}")
    raise _fail("unknown_namespace", f"未知命名空间前缀: {s}")


def normalize_for_fingerprint(ref: str | CapabilityRef) -> str:
    """便捷函数：文本或 ref → 指纹归一形式。

    Raises:
        CapabilityRefError: 文本非法。
    """
    r = ref if isinstance(ref, CapabilityRef) else parse_ref(ref)
    return r.normalize_for_fingerprint()
