"""TaskSignature：任务签名（spec §1）。

回答"什么算同一类任务"，是新颖性门（§2.3）与三分类（§2.4）的判据基础。

依据 `docs/spec-2026-12-13-task-signature-and-gates.md` §1.1–§1.5。

## 结构（§1.1）

    TaskSignature(family, scene, input_kind, output_kind,
                  tool_fingerprint, vec, vec_model)

- `scene` 与 DB 列 `scope` 同义（不新增 scene 列）。
- `canonical_text = f"{family} | {output_kind} | {task_summary}"`，`vec = embed(canonical_text)`。
- `vec_model` 必须与 `vec` 同时存；跨模型向量不可比。

## 两个生成时机（§1.5，必须分开）

| 时机 | 产物 | 用途 |
|---|---|---|
| 任务开始（收到用户消息） | `vec_coarse = embed(user_message)` | 召回：宽匹配，宁多勿漏 |
| 任务结束（写入前） | 完整 TaskSignature | 合并/去重/偏差：严匹配 |

两者**不共用同一个键**：召回要宽，合并要严。

## 字段来源纪律

- `input_kind` / `output_kind`：**代码推导**（`infer_io_kind`），不由模型填写（§1.3）。
- `family`：**LLM 判定受控枚举**（`classify_family`），不允许自由生成（§1.2）。
- `tool_fingerprint`：**代码计算**（`compute_fingerprint`）——排除只读侦查类，
  MCP 一律归一为 `tool:mcp:*`（§1.4，见 capability_ref）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from private_agent.core.capability_ref import CapabilityRef, CapabilityRefError, parse_ref

logger = logging.getLogger(__name__)

__all__ = [
    "FAMILIES",
    "SCENES",
    "INPUT_KINDS",
    "OUTPUT_KINDS",
    "TaskSignature",
    "canonical_text",
    "compute_fingerprint",
    "infer_io_kind",
    "classify_family",
    "build_signature",
    "make_default_llm_call",
    "coarse_vec",
]

# ── 受控枚举（§1.2 / §1.3）────────────────────────────────────────────────

# 12 族（spec §1.2）。新增族需人工批准；`other` 为兜底。
FAMILIES: tuple[str, ...] = (
    "info_collect", "doc_edit", "data_derive", "academic_coach",
    "memory_ops", "visual_output", "env_ops", "code_debug",
    "orchestrate", "doc_translate", "code_modify", "other",
)

# scene 与 DB 列 scope 同义（§1.1 命名映射）
SCENES: tuple[str, ...] = (
    "monitor", "office", "data_analysis", "frontend_design", "global",
)

INPUT_KINDS: tuple[str, ...] = (
    "text", "docx", "xlsx", "pdf", "image", "url", "code", "data", "mixed",
)

OUTPUT_KINDS: tuple[str, ...] = (
    "docx", "xlsx", "pptx", "code", "report_text", "answer", "none",
)

# 只读侦查类：只影响"怎么找"，不影响"怎么做"，不进指纹（§1.4）
FP_EXCLUDE: frozenset[str] = frozenset({
    "web_search", "memory_search", "search_lessons", "system_capabilities",
})


# ── 签名结构（§1.1）──────────────────────────────────────────────────────

@dataclass(frozen=True)
class TaskSignature:
    """任务签名。不可变，可作 dict key。

    Attributes:
        family: 任务族（`FAMILIES` 之一）。
        scene: 场景（`SCENES` 之一；落库列名 `scope`）。
        input_kind: 输入模态（`infer_io_kind` 推导）。
        output_kind: 产物类型（`infer_io_kind` 推导）。
        tool_fingerprint: 8 位 hex；无核心工具时为 `None`。
        vec: embedding（1024 维，bge-small-zh 512 + padding）。
        vec_model: 模型标识（如 `BAAI/bge-small-zh-v1.5`）。
    """

    family: str
    scene: str
    input_kind: str
    output_kind: str
    tool_fingerprint: str | None
    vec: tuple[float, ...] = field(default_factory=tuple)
    vec_model: str = ""


def canonical_text(family: str, output_kind: str, task_summary: str) -> str:
    """签名向量化的规范文本（§1.1）。

    注意：**与 2026-12-13 存量回填不一致** —— 回填时用的是两段
    `f"{family} | {task_summary}"`（未含 output_kind），存量 151 条向量
    需在存量迁移时按本函数重算（见 docs 计划）。
    """
    return f"{family} | {output_kind} | {task_summary}"


# ── 工具指纹（§1.4）──────────────────────────────────────────────────────

def _as_ref_text(item: Any) -> str:
    """把各种形态的工具引用统一成 ref 文本。

    兼容：`tool:builtin:x` 原样；裸内置名补前缀；`mcp__srv__tool` → mcp ref。
    """
    if isinstance(item, CapabilityRef):
        return item.raw
    s = str(item or "").strip()
    if not s:
        return ""
    if s.startswith("tool:") or s.startswith("skill:") or s.startswith("lesson:"):
        return s
    if s.startswith("mcp__"):
        parts = s.split("__")
        if len(parts) >= 3:
            return f"tool:mcp:{parts[1]}/{parts[2]}"
        return ""
    # 裸名 → 内置工具 ref
    return f"tool:builtin:{s}"


def compute_fingerprint(refs: Any) -> str | None:
    """核心工具集指纹：`sha1(sorted(normalize_for_fingerprint(refs)))[:8]`（§1.4）。

    - 只读侦查类（`FP_EXCLUDE`）排除；无法解析的 ref 忽略（不中断）。
    - MCP 一律归一为 `tool:mcp:*`（server 改名/增删不改变"是什么任务"）。
    - 无序（`set` + `sorted`），确定性。
    - 无有效 ref → `None`（不返回空串：`NULL` 语义更明确）。

    Args:
        refs: 可迭代的工具引用（ref 文本 / `CapabilityRef` / `mcp__s__t` / 裸内置名）。
    """
    parts: set[str] = set()
    for item in refs or []:
        text = _as_ref_text(item)
        if not text:
            continue
        try:
            ref = parse_ref(text)
        except CapabilityRefError as e:
            logger.debug("compute_fingerprint: skip illegal ref %r (%s)", text, e.code)
            continue
        if ref.kind == "builtin" and ref.name in FP_EXCLUDE:
            continue
        parts.add(ref.normalize_for_fingerprint())
    if not parts:
        return None
    return hashlib.sha1("|".join(sorted(parts)).encode("utf-8")).hexdigest()[:8]


# ── 输入/输出模态推导（§1.3，纯代码）────────────────────────────────────

_INPUT_EXT = {
    ".pdf": "pdf",
    ".docx": "docx", ".doc": "docx",
    ".xlsx": "xlsx", ".xls": "xlsx", ".csv": "data",
    ".pptx": "docx", ".ppt": "docx",
    ".png": "image", ".jpg": "image", ".jpeg": "image",
    ".webp": "image", ".gif": "image", ".bmp": "image",
    ".py": "code", ".js": "code", ".ts": "code", ".tsx": "code",
    ".go": "code", ".java": "code", ".ps1": "code", ".bat": "code",
    ".sh": "code", ".json": "data", ".xml": "data", ".yaml": "data",
    ".yml": "data", ".md": "text", ".txt": "text",
}
_OUTPUT_EXT = {
    ".docx": "docx", ".doc": "docx",
    ".xlsx": "xlsx", ".xls": "xlsx", ".csv": "xlsx",
    ".pptx": "pptx", ".ppt": "pptx",
    ".md": "report_text", ".txt": "report_text", ".html": "report_text",
    ".py": "code", ".js": "code", ".ts": "code", ".go": "code",
    ".ps1": "code", ".sh": "code", ".json": "code",
}
# 输出多类型时的优先级（§1.3 无 mixed 枚举，取最"重"的产物）
_OUTPUT_PRIORITY = ("docx", "xlsx", "pptx", "report_text", "code", "answer", "none")
_PATH_RE = re.compile(r"([A-Za-z]:[\\/][^\s\"'<>|；;，,]+|\S+\.(?:pdf|docx?|xlsx?|csv|pptx?|md|txt|html|py|js|ts|go|ps1|json|png|jpe?g|webp))",
                      re.IGNORECASE)


def _ext_of(path: str) -> str:
    p = (path or "").strip().strip('"').strip("'")
    if not p:
        return ""
    p = p.replace("\\", "/")
    base = p.rsplit("/", 1)[-1]
    if "." not in base:
        return ""
    return "." + base.rsplit(".", 1)[-1].lower()


def _collect_args(call: dict) -> str:
    """把一次工具调用的参数压成一段可搜索文本（取 path/file_path/output 等）。"""
    args = call.get("args") or call.get("arguments") or call.get("parameters") or ""
    if isinstance(args, str):
        return args
    try:
        return json.dumps(args, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return str(args)


def _paths_in(text: str) -> list[str]:
    return _PATH_RE.findall(text or "")


def infer_io_kind(tool_calls: Any) -> tuple[str, str]:
    """由本轮工具调用推导 (input_kind, output_kind) —— **代码推导，不由模型填**（§1.3）。

    判据：
    - `file_read` / `http_request`：读入的文件扩展名 / URL → input。
    - `file_write` / `render_preview` / `code_execution`（写文件）：产出扩展名 → output。
    - 无文件参与 → `text` / `answer`；多类输入 → `mixed`。
    - 输出无 `mixed` 枚举（§1.3），多类型时按 `_OUTPUT_PRIORITY` 取最重者。

    Args:
        tool_calls: 列表，每项 dict 含 `name`（可带 `mcp__` 前缀）与 `args`/`arguments`/`parameters`。

    Returns:
        `(input_kind, output_kind)`
    """
    inputs: set[str] = set()
    outputs: set[str] = set()

    for call in tool_calls or []:
        if not isinstance(call, dict):
            continue
        name = str(call.get("name") or "").replace("mcp__", "").split("__")[-1]
        name = name.lstrip("_")
        blob = _collect_args(call)
        paths = _paths_in(blob)

        if name in ("file_read", "read_artifact"):
            for p in paths:
                k = _INPUT_EXT.get(_ext_of(p))
                if k:
                    inputs.add(k)
            if not paths and blob:
                inputs.add("text")
            continue

        if name in ("http_request", "web_search", "web_fetch") or "url" in name.lower():
            if "http://" in blob or "https://" in blob or name in ("http_request", "web_search"):
                inputs.add("url")
            continue

        if name in ("file_write", "render_preview"):
            # render_preview 的参数可能是 html/路径
            for p in paths:
                k = _OUTPUT_EXT.get(_ext_of(p))
                if k:
                    outputs.add(k)
            if name == "render_preview" and not paths and blob:
                outputs.add("report_text")
            continue

        if name == "code_execution":
            # 沙箱内读写文件：文本里出现输出扩展名路径即计入
            for p in paths:
                k = _OUTPUT_EXT.get(_ext_of(p))
                if k:
                    outputs.add(k)
            continue

    if not inputs:
        input_kind = "text"
    elif len(inputs) == 1:
        input_kind = next(iter(inputs))
    else:
        input_kind = "mixed"

    if not outputs:
        output_kind = "answer"
    else:
        for k in _OUTPUT_PRIORITY:
            if k in outputs:
                output_kind = k
                break
        else:
            output_kind = "answer"

    return input_kind, output_kind


# ── family 判定（LLM 受控枚举，§1.2）────────────────────────────────────

_FAMILY_SKELETONS = {
    "doc_edit": "读→改→校验→定稿",
    "data_derive": "取数→算→结论",
    "info_collect": (
        "采集→结构化→归档（**读文件/摘录后直接回答也归此族**：读文件取前几行、"
        "摘录要点直接回复、查资料后如实转述 —— 不要求有落库归档动作）"
    ),
    "academic_coach": "讲解/辅导→结构化输出（六段式、四步讲解、文献解读、选题匹配）",
    "memory_ops": "写入→读回验证→建关系",
    "visual_output": "设计→渲染→验证",
    "env_ops": "配置/安装/排障→验证",
    "code_debug": "定位→修复→验证",
    "orchestrate": "委派→汇总",
    "doc_translate": "读→译→合并→核验",
    "code_modify": "改→测试",
    "other": "以上都不是（闲聊/陪伴/风格类不要硬归，一律 other 或由门二拒收）",
}

_FAMILY_PROMPT = (
    "把下面这条任务记录归入一个任务族。判据是**这件事的做法骨架**，不是主题词。\n\n"
    "族与骨架：\n"
    + "\n".join(f"{k}={v}" for k, v in _FAMILY_SKELETONS.items())
    + "\n\n只输出 JSON：{{\"family\": \"<族名>\"}}，族名必须是上述之一。\n\n"
    "记录：\n摘要: {summary}\n正文: {content}\n"
)

_FAMILY_CACHE: dict[str, str] = {}
_FAMILY_CACHE_CAP = 512


def _cache_key(summary: str, content: str) -> str:
    h = hashlib.sha1(f"{summary}\x00{content}".encode("utf-8", "ignore")).hexdigest()
    return h


def clear_family_cache() -> None:
    _FAMILY_CACHE.clear()


def make_default_llm_call(cfg: dict):
    """构造默认 LLM 调用（走 `build_fallback_chain(cfg, "text_chain")`）。

    Returns:
        `async (prompt: str) -> str`
    """
    async def _call(prompt: str) -> str:
        from private_agent.models.registry import build_fallback_chain

        chain = build_fallback_chain(cfg, "text_chain")
        # 2026-12-15 实测: deepseek-flash 带 reasoning_content，
        # max_tokens=512 会被推理过程耗尽（finish_reason=length → content 空串）。
        # 判定/生成类调用给 1500 留足余量。
        res = await chain.chat(
            [{"role": "user", "content": prompt}],
            max_tokens=1500,
        )
        return getattr(res, "content", "") or ""

    return _call


def _parse_family_json(text: str) -> str | None:
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    m = re.search(r"\{.*?\}", t, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except Exception:  # noqa: BLE001
        return None
    fam = str(obj.get("family") or "").strip()
    return fam if fam in FAMILIES else None


async def classify_family(
    task_summary: str,
    lesson_content: str = "",
    *,
    llm_call: Callable[[str], Awaitable[str]] | None = None,
    cfg: dict | None = None,
    cache: bool = True,
) -> str:
    """LLM 判定任务族（受控枚举，§1.2）。

    规则：
    - 输出必须落在 `FAMILIES` 内，否则回落 `other`（**不允许自由生成**）；
    - 判定结果按 (summary, content) 哈希缓存（LRU 上限 512）；
    - LLM 调用失败 → `other`（不抛异常：签名构建失败不应阻断主流程）。

    Args:
        task_summary: 任务摘要。
        lesson_content: 经验正文（辅助判定，可空）。
        llm_call: 注入的 LLM 调用（测试用）；None 时需传 `cfg` 走默认链。
        cfg: 配置（构造默认 LLM 调用用）。
        cache: 是否用模块级缓存。
    """
    summary = (task_summary or "").strip()
    content = (lesson_content or "").strip()
    if not summary and not content:
        return "other"
    key = _cache_key(summary, content)
    if cache and key in _FAMILY_CACHE:
        return _FAMILY_CACHE[key]

    if llm_call is None:
        if cfg is None:
            logger.warning("classify_family: 无 llm_call 也无 cfg，回落 other")
            return "other"
        llm_call = make_default_llm_call(cfg)

    prompt = _FAMILY_PROMPT.format(summary=summary[:200], content=content[:400])
    try:
        raw = await llm_call(prompt)
        family = _parse_family_json(raw) or "other"
    except Exception as e:  # noqa: BLE001 - 判定失败不阻断
        logger.warning("classify_family failed: %s", e)
        family = "other"

    if cache:
        if len(_FAMILY_CACHE) >= _FAMILY_CACHE_CAP:
            # 简单清空（LRU 语义在少量调用下足够）
            _FAMILY_CACHE.clear()
        _FAMILY_CACHE[key] = family
    return family


# ── 组装完整签名 ─────────────────────────────────────────────────────────

async def coarse_vec(
    user_message: str,
    embed_fn: Callable[[str], Awaitable[list[float]]],
) -> list[float]:
    """任务开始时的宽召回向量：`embed(user_message)`（§1.5）。

    与写入前的 `embed(canonical_text)` **不共用键**：召回要宽、合并要严。
    """
    return list(await embed_fn(user_message or ""))


async def build_signature(
    *,
    family: str,
    scene: str,
    task_summary: str,
    lesson_content: str = "",
    tool_refs: Any = (),
    tool_calls: Any = (),
    embed_fn: Callable[[str], Awaitable[list[float]]] | None = None,
    vec_model: str = "",
    llm_call: Callable[[str], Awaitable[str]] | None = None,
    cfg: dict | None = None,
    family_already: bool = False,
) -> TaskSignature:
    """组装完整 TaskSignature（任务结束时，§1.5）。

    `family` / `scene` 由调用方给（scene 来自会话；family 已判定则可传
    `family_already=True` 免去再次 LLM）；`input_kind` / `output_kind` 代码推导；
    `tool_fingerprint` 代码计算；`vec` 由 `embed_fn(canonical_text)` 得到。
    """
    if scene not in SCENES:
        raise ValueError(f"非法 scene: {scene!r}")
    fam = family
    if not family_already:
        fam = await classify_family(
            task_summary, lesson_content, llm_call=llm_call, cfg=cfg)
    if fam not in FAMILIES:
        fam = "other"

    input_kind, output_kind = infer_io_kind(tool_calls)
    fp = compute_fingerprint(tool_refs)

    vec: tuple[float, ...] = ()
    if embed_fn is not None:
        vec = tuple(await embed_fn(canonical_text(fam, output_kind, task_summary)))

    return TaskSignature(
        family=fam,
        scene=scene,
        input_kind=input_kind,
        output_kind=output_kind,
        tool_fingerprint=fp,
        vec=vec,
        vec_model=vec_model,
    )
