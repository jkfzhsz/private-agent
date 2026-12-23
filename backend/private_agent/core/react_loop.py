"""蓝图 §2.4/§2.6 - ReAct 循环状态机 + asyncio 流式事件产出。

Source: spec/m1-react-loop AC-1 + Solution `core/react_loop.py`
- ReactLoopState: IDLE/THINKING/ACTING/OBSERVING/ERROR 五态(蓝图 §2.4)
- ReactLoop: 状态机 + asyncio.Queue 产出 react_event + max_iterations=10
- run_turn: 完整 ReAct 循环(IDLE→THINKING→[ACTING→OBSERVING→THINKING...]→final→IDLE)
- 每步 react_events 入库,turn 递增
- spec AC-1: thinking→tool_call→tool_result→final 四类 event 顺序正确
- spec Edge cases: max_iterations 防死循环(默认 10)
- spec Failure modes: 模型全 fail / 未知工具 → 产出 error event,state=ERROR
- M2 P2 fix: tool_def.handler(args) 包 try/except,产出标准化 error event

Event 格式(推送到 event_queue):
    {
        "type": "react_event",
        "event_type": "thinking" | "tool_call" | "tool_result" | "final" | "error",
        "session_id": int,
        "turn": int,
        "payload": {...},
    }
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import re
import time
from enum import Enum
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from private_agent.core.billing import BillingRecorder
from private_agent.core.checkpoint import CheckpointManager
from private_agent.core.compressor import Compressor
from private_agent.core.injection_guard import InjectionGuard
from private_agent.core.stream_coalesce import (
    DEFAULT_DELTA,
    DEFAULT_THINKING,
    StreamCoalescer,
)
from private_agent.core.token_estimator import TokenEstimator
from private_agent.core.turn_mode import (
    ARTIFACT_TOOLS,
    gate_rejection_message,
    render_mode_block,
    resolve_budget,
)
from private_agent.eval.online_failure_collector import FailureType
from private_agent.models.base import AllProvidersFailedError, ChatResult, ModelAdapter
from private_agent.observability.logging import setup_logger
from private_agent.storage.react_events import insert_react_event
from private_agent.tools.defs import ToolDef, ToolResult

if TYPE_CHECKING:
    import asyncpg

    from private_agent.core.context_manager import ContextManager

__all__ = ["ReactLoopState", "ReactLoop"]


# 图片文件扩展名(检测文本引用中的图片)
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg")
# 单张图片注入上限(8MB, 防 base64 撑爆上下文)
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
# 2026-08-16(阶段2 反馈): 迭代上限询问"继续"时每次扩展的步数
_ITERATION_CONTINUE_STEP = 10
# 2026-08-18(长工具 idle 误杀): 工具执行期间进展心跳间隔 —— 阻塞式
# 长工具(pytest_run/code_execution/delegate)执行无事件输出, 靠此心跳
# 让 main 侧 run_turn idle 超时续期(不误杀长任务)。
_TOOL_PROGRESS_HEARTBEAT_SEC = 10.0


def _parse_assembly_marker(output: str) -> dict | None:
    """解析 mcp_browse 的装配标记(__mcp_assembly JSON)。

    2026-08-23(skill_binding 语义重构 §2.2-B): mcp_browse assemble/remove
    handler 返回带 __mcp_assembly 标记的 ToolResult, react_loop 识别后
    elevated 确认并并入/移除会话工具池。
    """
    if not output:
        return None
    try:
        data = json.loads(output)
    except Exception:  # noqa: BLE001
        return None
    # 2026-08-31(session-76 整轮崩溃修复): json.loads 只保证"是合法 JSON",
    # 不保证"是 dict"。mcp_browse action=exec 的 output 由被调用的 MCP
    # server 决定(mempalace 3.8.0 的 event_list/find_tunnels/search 等常
    # 返回数组) → 解析出 list/str/int/float/bool/null 时, 下一行 .get()
    # 抛 AttributeError; 且该行原在 try 块之外 except 兜不住, 异常沿
    # asyncio.gather 冒泡炸掉整轮, 用户侧表现为"连催两次零输出"。
    # list=纯文本索引(loads 失败)、assemble/remove=dict 均安全, 唯 exec 不可控。
    if not isinstance(data, dict):
        return None
    marker = data.get("__mcp_assembly")
    return marker if isinstance(marker, dict) else None


_RENDER_REF_RE = re.compile(r"\[渲染预览: (.*?) 路径: ([^\]]+)\]")


def _inject_render_preview(
    messages: list[dict], state: dict, workspace: str = ""
) -> tuple[list[dict], bool]:
    # 把最近一次 render_preview 产物注入为视觉输入(工具产物图片通道)。
    #
    # 2026-09-30(optim #10, 蒋先生反馈): "子瞻无法用视觉模型看自己截的图" 的
    # 机制根因 —— _inject_image_urls 只处理 role=user 的图片引用, 工具自己产出
    # 的 PNG 永远进不了模型视觉上下文。
    #
    # 设计要点(避免重蹈 2026-08-10 已修复的坑):
    # - 只取最后一条 tool 消息里的最后一个渲染标记 -> 天然"最近 1 张";
    # - 同一路径只注入一次(state["injected"] 去重);
    # - 上一轮注入的图片消息本轮回收(content 降级为纯文本), 否则历史图片常驻
    #   -> 后续纯文本轮次 require_vision=True, 被误切 vision 链。
    injected: set = state.setdefault("injected", set())

    # 1) 回收上一轮注入的视觉输入(防历史图片常驻)
    prev = state.get("last_msg")
    if prev is not None:
        for m in messages:
            if m is prev:
                m["content"] = state.get("last_note", "[预览图已核验, 视觉输入已回收]")
                break
        state["last_msg"] = None

    # 2) 只扫最后一条 tool 消息(即本轮刚产生的工具结果)
    ref = None
    for msg in reversed(messages):
        if msg.get("role") != "tool":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            found = _RENDER_REF_RE.findall(content)
            if found:
                ref = found[-1]
        break
    if not ref:
        return messages, False

    name = ref[0].strip()
    path = ref[1].strip()
    if not os.path.isabs(path) and workspace:
        path = os.path.join(workspace, path)
    if path in injected or not os.path.exists(path):
        return messages, False
    try:
        data = open(path, "rb").read()
    except OSError:
        return messages, False
    if len(data) > _MAX_IMAGE_BYTES:
        return messages, False

    import base64

    ext = os.path.splitext(path)[1].lstrip(".").lower() or "png"
    mime = {"jpg": "jpeg"}.get(ext, ext)
    b64 = base64.b64encode(data).decode("ascii")
    note = (
        "【文档渲染预览】" + name + ": 这是你刚渲染出的文档实际排版效果。"
        "请核验: 字号/行距是否统一、标题层级是否清晰、表格是否溢出页边、"
        "图片是否变形、留白是否合理。注意: 你的编辑对象是源文档"
        "(.docx/.xlsx/.pptx), 预览图只是它的镜像 —— 不要修改图片本身, "
        "发现问题请下一轮回到源文档修改。"
    )
    new_msg = {
        "role": "user",
        "content": [
            {"type": "text", "text": note},
            {
                "type": "image_url",
                "image_url": {"url": "data:image/" + mime + ";base64," + b64},
            },
        ],
    }
    messages = list(messages) + [new_msg]
    injected.add(path)
    state["last_msg"] = new_msg
    state["last_note"] = (
        "[渲染预览 " + name + " 已核验, 视觉输入已回收(避免历史图片常驻)]"
    )
    return messages, True


def _messages_contain_image(messages: list[dict]) -> bool:
    """检测消息列表是否包含图片内容, 用于触发多模态模型降级跳转。

    两类信号:
    1. OpenAI 原生格式: content 为 list, 含 {"type": "image_url", ...}
       —— 全量扫描(历史已注入的图片仍在上下文, 需保持 vision 模型)
    2. 文本引用模式: "[用户粘贴图片:" / "[已上传文件: *.jpg]" —— 仅检查
       最后一条 user 消息(本轮新输入)。2026-08-10 修复: 原实现扫全部历史,
       上一轮图片引用残留在上下文 → 后续纯文本轮次误判 require_vision →
       纯文本链上误触发"不支持图片识别"提示。
    """
    last_user_content: object = None
    for msg in messages:
        content = msg.get("content")
        # OpenAI 多模态格式: content 是 list[dict]
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
        elif msg.get("role") == "user":
            last_user_content = content
    if isinstance(last_user_content, str):
        if "[用户粘贴图片:" in last_user_content:
            return True
        if "[已上传文件:" in last_user_content:
            lower = last_user_content.lower()
            if any(ext in lower for ext in _IMAGE_EXTS):
                return True
    return False


def _inject_image_urls(
    messages: list[dict],
    workspace: str = "",
) -> tuple[list[dict], list[str]]:
    """把消息中的图片文本引用转换为 OpenAI image_url(data URL)。

    2026-08-09 修复(蒋先生反馈): 此前仅 _messages_contain_image 检测图片,
    图片从未真正传给多模态模型(模型只看到"路径文本"→ 纠结/尝试 OCR)。
    此函数在 require_vision 时调用: 读取图片 → base64 data URL → content
    转为 OpenAI 多模态 list 格式(text + image_url)。

    格式: "[用户粘贴图片: name 路径: D:\\...\\x.jpg]" 或
          "[已上传文件: name 路径: D:\\...\\x.png]"

    2026-08-16(问题1-B, 蒋先生反馈): 路径解析增强 —— ① strip 引号/首尾
    空白; ② 相对路径按会话工作区解析; ③ 原路径不存在时 fallback 扫描
    工作区 .sandbox 沙箱目录(按文件名 basename 匹配, 解决沙箱产物路径
    与消息引用不一致导致的"图片读取失败")。

    Returns:
        (转换后的 messages, 未注入的图片名列表)。0.5.1(2026-08-10)起返回
        skipped 列表供"错误零静默"暴露(图片超限/读取失败不再静默跳过)。
    """
    import base64
    import os
    import re

    img_ref_re = re.compile(r"\[(用户粘贴图片|已上传文件): (.*?) 路径: ([^\]]+)\]")
    mime_map = {
        "jpg": "jpeg", "jpeg": "jpeg", "png": "png", "gif": "gif",
        "webp": "webp", "bmp": "bmp", "svg": "svg+xml",
    }

    def _resolve_path(raw_path: str) -> str | None:
        """解析图片路径: strip 引号 → 绝对/相对(按 workspace) → 沙箱扫描。"""
        path = raw_path.strip().strip("\"'“”‘’")
        if not path:
            return None
        if not os.path.isabs(path) and workspace:
            cand = os.path.join(workspace, path)
            if os.path.exists(cand):
                return cand
        if os.path.exists(path):
            return path
        # fallback: 工作区 .sandbox 沙箱目录按文件名扫描(产物路径不一致时)
        if workspace:
            base = os.path.basename(path)
            for root_dir in (os.path.join(workspace, ".sandbox"),):
                if not os.path.isdir(root_dir):
                    continue
                for dirpath, _dirs, files in os.walk(root_dir):
                    for fn in files:
                        if fn.lower() == base.lower():
                            found = os.path.join(dirpath, fn)
                            return found
        return None

    result: list[dict] = []
    skipped: list[str] = []
    # 2026-09-29 修复(image_inject 误报): 仅扫描 role=user 消息 + 过滤占位符。
    # 历史 tool/assistant 消息(如分析代码时带出的源码文档示例 "[已上传文件: name 路径: ...]")
    # 曾被当成真实图片引用, name 捕获字面 "name" → 误报 "name(文件不存在)"。
    for msg in messages:
        # 只处理本轮/历史 user 消息; tool/assistant/system 的路径文本不触发注入
        if msg.get("role") != "user":
            result.append(msg)
            continue
        content = msg.get("content")
        if not isinstance(content, str) or "路径:" not in content:
            result.append(msg)
            continue
        image_parts: list[dict] = []
        found = False
        for m in img_ref_re.finditer(content):
            _kind, name, raw_path = m.group(1), m.group(2), m.group(3).strip()
            # 过滤占位符: name 为字面 "name"/空 时判定为非真实图片引用(反例防御)
            if not name or name.strip().lower() in ("name", "<name>"):
                continue
            if not raw_path.lower().endswith(_IMAGE_EXTS):
                continue
            found = True
            path = _resolve_path(raw_path)
            try:
                if path is None or not os.path.exists(path):
                    skipped.append(f"{name}(文件不存在)")
                    continue
                data = open(path, "rb").read()
                if len(data) > _MAX_IMAGE_BYTES:
                    skipped.append(
                        f"{name}({len(data) / 1024 / 1024:.1f}MB, 超上限 8MB)"
                    )
                    continue
                ext = os.path.splitext(path)[1].lstrip(".").lower()
                mime = mime_map.get(ext, ext)
                b64 = base64.b64encode(data).decode("ascii")
                image_parts.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/{mime};base64,{b64}"},
                })
            except OSError:
                skipped.append(f"{name}(读取失败)")
                continue
        if found and image_parts:
            text = img_ref_re.sub("", content).strip()
            if not text:
                text = f"用户上传了图片(共 {len(image_parts)} 张), 请识别图片内容。"
            result.append({**msg, "content": [{"type": "text", "text": text}, *image_parts]})
        else:
            result.append(msg)
    return result, skipped


class ReactLoopState(Enum):
    IDLE = "idle"
    THINKING = "thinking"
    ACTING = "acting"
    OBSERVING = "observing"
    ERROR = "error"


class ReactLoop:
    """ReAct 循环状态机(蓝图 §2.4/§2.6)。

    管理单轮对话的思考-行动-观察循环,产出结构化事件流。
    """

    def __init__(
        self,
        session_id: int,
        context_manager: ContextManager,
        adapter: ModelAdapter,
        tools: list[ToolDef],
        conn: asyncpg.Connection,
        max_iterations: int = 10,
        event_sink: Callable[[dict], Awaitable[None]] | None = None,
        # 2026-08-18(长工具 idle 误杀): 进展心跳回调 —— 工具执行期间
        # 每 10s 调用一次, main 侧据此续期 run_turn idle 超时。长工具
        # (pytest_run 全量回归/大 code_execution)执行期间无事件输出,
        # 无心跳会被 idle 超时误杀。
        progress_cb: Callable[[], None] | None = None,
        cfg: dict | None = None,
        provider_limits: dict | None = None,
        permission_manager: Any | None = None,
        compress_adapter: Any | None = None,
        hook_runner: Any | None = None,
        resume_from_turn: int | None = None,
        pause_controller: Any | None = None,
        vision_adapter: ModelAdapter | None = None,
        reflection_engine: Any | None = None,
        evolution_repo: Any | None = None,
        failure_collector: Any | None = None,
        tool_descriptions: dict | None = None,
        # 2026-08-16(阶段2 反馈): 迭代上限询问确认超时(默认 30s, 测试传小值)
        limit_confirm_timeout: float = 30.0,
        # 2026-12-23 对话形态闸门(docs/next-phase-plan-2026-12-23-turn-mode.md):
        # TurnModeDecision 实例; None = 未启用(旧行为零回归)。
        turn_mode: Any | None = None,
    ) -> None:
        self._session_id = session_id
        # 0.5.1(2026-08-10 双链架构): vision_adapter 为多模态链, 发图语境
        # 自动切换; None 时保持旧行为(adapter 单链 + 全链兜底)。
        self._vision_adapter = vision_adapter
        # 2026-09-30(optim #10): 渲染预览注入状态
        # (injected=已注入路径去重集合, last_msg=上一轮注入消息引用用于回收)
        self._render_state: dict = {}
        self._context_manager = context_manager
        self._adapter = adapter
        self._tools = tools
        # A-1(2026-08-15 Agent Harness): 场景级工具描述覆盖。
        # 仅影响暴露给模型的 schema description(不改 handler/权限),
        # 命中 harness.tool_descriptions 的工具用覆盖描述替换默认描述。
        # None/空 = 零回归(描述与现状完全一致)。
        self._tool_desc_overrides = dict(tool_descriptions or {})
        # adapter.chat 期望 OpenAI tools schema dict(非 ToolDef 对象)
        # 流畅度优化(方向一): 全量 schema 作兜底; 每轮由 ToolSelector 挑选
        # top-N 注入(_round_tool_schemas), 执行侧 _find_tool 仍遍历全池
        self._tool_schemas = [self._to_schema(t) for t in tools]
        self._round_tool_schemas: list[dict] | None = None
        # 工具选择器: 每轮 turn 开始时对 user_message 求值一次(迭代间固定)
        # 2026-11-01(锚点瘦身评估第二版 缺陷B): 传 session_id —— ReactLoop 每条
        # 用户消息新建, 使用计数若绑在实例上则打分时永远是空 Counter
        # (select 在轮次开始、record_usage 在执行期), usage_score 恒 0。
        # 传 session_id 后计数按会话共享, 跨轮累积才真正生效。
        from private_agent.tools.selector import ToolSelector

        self._tool_selector = ToolSelector(cfg or {}, session_id=session_id)
        # 保险箱: 工具配对 400 回退计数(单轮内最多 2 次)
        self._pairing_rollbacks = 0
        self._conn = conn
        # V2 P1: 工具权限确认管理器(蓝图 §5.12), None 时跳过确认(测试/兼容)
        self._permission_manager = permission_manager
        # 阶段三批次2(B-1): Hooks 生命周期调度器, None 时跳过(默认零回归)
        self._hook_runner = hook_runner
        # 对话参数上限: 优先 provider 级(per-model, 设置页按模型配置),
        # 回退全局 models.limits
        limits = provider_limits
        if not limits:
            limits = (cfg or {}).get("models", {}).get("limits", {}) if cfg else {}
        self._max_iterations = int(
            limits.get("max_turns") or max_iterations
        )
        # 2026-12-23 对话形态闸门: 服务商/全局硬上限留底, 每轮按形态收紧。
        self._base_max_iterations = self._max_iterations
        self._turn_mode = turn_mode
        # 无决策(None)= 不拦产物(旧行为); 有决策按 artifact_allowed 判定。
        self._turn_artifact_allowed = (
            bool(getattr(turn_mode, "artifact_allowed", False))
            if turn_mode is not None
            else True
        )
        self._max_output_tokens = limits.get("max_output_tokens")
        # 方向二: provider 级 context_window(模型能力) → 压缩触发线
        # min(模型能力, 配置) × 0.8; 未配置时回退 context.compression
        self._context_window = limits.get("context_window")
        self._turn = 0
        self._turn_initialized = False  # run_turn 首次调用时从历史最大 turn 续号
        self._state = ReactLoopState.IDLE
        self._iteration = 0
        self.event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._event_sink = event_sink
        self._progress_cb = progress_cb
        self._logger = setup_logger("private_agent.react_loop")
        self._cfg = cfg or {}
        # 2026-08-23(skill_binding 语义重构): 会话级按需装配的 MCP server 集合
        # (mcp_browse assemble 结果; 会话级作用域, 新会话干净 —— Docker 语义)。
        self._attached_servers: set[str] = set()
        # 项目优化(opencode 借鉴): 运行时环境注入(工作目录/平台),
        # 状态栏渲染时传给模型, 帮助理解项目上下文(工作目录在哪/Git 相关操作等)
        workspace_root = str(
            self._cfg.get("system", {}).get("workspace_root", "")
        )
        self._workspace_label = os.path.expandvars(workspace_root) if workspace_root else ""
        self._platform_label = platform.system()
        self._injection_guard = InjectionGuard()
        self._compressor = Compressor()
        self._token_estimator = TokenEstimator()  # V2 修复: _maybe_compress 曾引用未初始化
        self._billing = BillingRecorder()
        # 项目优化(opencode 借鉴): Doom Loop 检测 - 跟踪工具调用序列,
        # 识别"同一工具/同参数反复调用"的死循环, 提示模型收敛, 超限强制终止
        # (区别于 max_iterations 的硬上限: 循环可能在 2-3 次迭代就反复)
        self._tool_call_trace: list[str] = []   # 本轮迭代内的 "name:argshash"
        # 2026-10-27(A1): 工具结果指纹 —— trace_key → 最近几次的执行结果哈希。
        # same_args 判定加"结果维度": 参数相同但结果确有差异说明在推进(如实时
        # 数据每次不同), 只有"参数同且效果同"才算真死循环。这次修复的直接动因:
        # 10-27 会话 56160 里 6 次 code_execution 参数完全不同(换 URL 换正则),
        # 但共享同样板前缀, 旧实现只取前 200 字符 → 全判成同参 → 误杀。
        self._recent_results: dict[str, list[str]] = {}
        self._loop_warnings = 0                  # 已注入的循环提示次数
        # 2026-10-27(A3): force_stop 前是否已给过"必须换工具"的最后机会
        self._loop_switch_warned = False
        self._loop_enabled = bool(
            self._cfg.get("context", {}).get("loop", {}).get("enabled", True)
        )
        self._loop_max_warnings = int(
            self._cfg.get("context", {}).get("loop", {}).get(
                "max_warnings", 2
            )
        )
        self._loop_same_args_threshold = int(
            self._cfg.get("context", {}).get("loop", {}).get(
                "same_args_threshold", 3
            )
        )
        self._loop_same_tool_threshold = int(
            self._cfg.get("context", {}).get("loop", {}).get(
                "same_tool_threshold", 5
            )
        )
        # V2 上下文工程 - Agent 状态栏(AI-Agents-in-Depth §2.6):
        # 纯代码维护的动态元信息(工具计数/时间戳/状态), 注入上下文末尾
        from private_agent.core.status_bar import AgentStatusBar

        self._status_bar = AgentStatusBar()
        status_cfg = self._cfg.get("context", {}).get("status_bar", {})
        self._status_bar_enabled = bool(status_cfg.get("enabled", True))
        self._status_bar_per_turn = bool(
            status_cfg.get("inject_per_turn", True)
        )
        # 方向三: 状态栏注入频率(迭代粒度)。默认 1 = 每迭代注入(原行为);
        # 配 3 = 每 3 次迭代注入 1 次(减少冗余 token, 模型感知略降)
        self._status_bar_inject_every = max(
            1, int(status_cfg.get("inject_every_iterations", 1))
        )
        # 2026-09-30(A-1 事件风暴治理): 流式增量合流阈值。逐 token 的
        # reasoning / 正文 delta 先按"时间 or 长度"合并成块, 再落库 + 推送,
        # 避免单轮数万条事件打满前端渲染线程(详见 core/stream_coalesce.py 头注
        # 与 docs/diagnosis-2026-09-30-thinking-event-storm.md)。
        # enabled=false → 回退逐 chunk 旧行为(排障/对照实验用)。
        _sc_cfg = (self._cfg.get("context", {}) or {}).get(
            "stream_coalesce", {}
        ) or {}
        self._coalesce_enabled = bool(_sc_cfg.get("enabled", True))
        self._coalesce_thinking: dict[str, float] = {
            "interval_ms": float(
                _sc_cfg.get("thinking_interval_ms", DEFAULT_THINKING["interval_ms"])
            ),
            "min_chars": int(
                _sc_cfg.get("thinking_min_chars", DEFAULT_THINKING["min_chars"])
            ),
        }
        self._coalesce_delta: dict[str, float] = {
            "interval_ms": float(
                _sc_cfg.get("delta_interval_ms", DEFAULT_DELTA["interval_ms"])
            ),
            "min_chars": int(
                _sc_cfg.get("delta_min_chars", DEFAULT_DELTA["min_chars"])
            ),
        }
        # V2 上下文工程 - 上下文压缩(AI-Agents-in-Depth §2.7.4 / 蓝图 §3.9):
        # compress_adapter 按 compress_model 构建(main.py 传入), None 时
        # 压缩降级为纯滑动窗口(不摘要)。熔断器: 连续失败 3 次禁用本会话压缩。
        self._compress_adapter = compress_adapter
        self._compress_failures = 0
        self._compress_disabled = False
        # B-1(2026-08-15 compress_now 工具): 本轮模型是否请求自主压缩。
        # 工具调用时置 True, 本轮结束 _maybe_compress 以 model_suggested
        # 信号触发; 新一轮开始时复位。
        self._compress_now_requested = False
        # V1.5 项-4 断点恢复: 非 None 时 run_turn(resume=True) 从该 turn 原地续跑
        # (不递增 turn、不重复 append user 消息 —— 中断轮的 user 消息已持久化)
        self._resume_from_turn = (
            int(resume_from_turn) if resume_from_turn is not None else None
        )
        # V1.5 项-5 流程级暂停: per-session 暂停控制器(含 is_paused()/wait()/resume()).
        # 每次迭代开始前检查, 暂停则产出 turn_paused 并挂起等待; 区别于
        # cancel(终止)。None 时零回归(测试/兼容)。
        self._pause_controller = pause_controller
        # 2026-08-16(阶段2 反馈): 迭代上限询问继续 —— 达到 max_iterations
        # 不再直接失败, 而是 emit iteration_limit_reached + 挂起等待用户
        # 决定(continue_iterations 扩展上限继续 / stop_iteration 结束)。
        # asyncio.Event 初始置位(wait 立即返回, 未触发上限时零回归)。
        self._limit_event = asyncio.Event()
        self._limit_event.set()
        self._limit_pending = False
        self._limit_stop = False
        self._limit_confirm_timeout = float(limit_confirm_timeout)
        # Phase 1(2026-08-11): 任务完成后反思(ReflectionEngine + EvolutionRepo),
        # None 时零回归(未配置反思的会话不执行)。_turn_events 收集本轮
        # react_event 供反思生成轨迹摘要。
        self._reflection_engine = reflection_engine
        self._evolution_repo = evolution_repo
        self._turn_events: list[dict[str, Any]] = []
        # Phase 3(2026-08-11): 在线失败案例采集器(OnlineFailureCollector),
        # None 时零回归(未配置采集的会话不执行)。失败时由 _collect_failure
        # 调用, 将工具失败/迭代用尽/模型全失败写入 M4 审核队列。
        self._failure_collector = failure_collector

    # ──────────────────────────────────────────────────────────────────────────
    # State machine
    # ──────────────────────────────────────────────────────────────────────────

    async def _emit_error_msg(self, category: str, text: str) -> None:
        """错误零静默(2026-08-10 蒋先生要求): 分类自然语言暴露错误。

        Args:
            category: 设定问题 / 程序异常 / 能力边界。
            text: 具体说明(自然语言, 含操作建议)。
        """
        await self._emit_event(
            "error",
            payload={
                "message": f"【{category}】{text}",
                "category": category,
                "stage": "resilience",
            },
        )

    async def _emit_event(
        self,
        event_type: str,
        *,
        payload: dict | None = None,
        persist: bool = True,
    ) -> None:
        """构造并写入 react_event(可选入库 + 异步推送)。

        Args:
            event_type: 事件类型(thinking/tool_call/tool_result/error/final)。
            payload: 事件负载(可选)。
            persist: 是否持久化到 DB。False 用于高频流式事件
                (如 sandbox_output), 避免事件风暴, 仅 WS 推送 + 队列。
        """
        # 0.5.1 A-1(2026-08-15, C-4 事件级去重): event_id = DB 自增 id。
        # 落库后回填推送事件 → 实时推送与 replay 重放共享同一 id, 前端
        # 按 event_id 去重(修复: turn N 中途断线重连, 该轮事件全量重放
        # 导致 delta 重复累积 / 事件重复渲染)。
        # persist=False 的高频事件(sandbox_output/turn_paused 等)不入库,
        # 无 event_id —— 它们不参与 replay, 去重无意义(丢失可接受)。
        event: dict[str, Any] = {
            "type": "react_event",
            "event_type": event_type,
            "session_id": self._session_id,
            "turn": self._turn,
            "payload": payload or {},
        }

        # 持久化到 DB(高频流式事件跳过)
        # 2026-09-30(D-1): 落库失败**不再熔断整轮** —— 审计写入降级为
        # "仅 WS 推送 + WARNING 日志"。事件流是观测通道, 不应因单条写入
        # 异常(如历史 NUL 字符)让整轮对话失败(实测 09-30 11:09 一次:
        # tool_result 携带 \u0000 → UntranslatableCharacterError → run_turn 崩)。
        # 例外: ValueError(event_type 不合法) 属编程错误, 必须上抛 —— 保持
        # "错误零静默"约定。
        if persist:
            try:
                event_id = await insert_react_event(
                    self._conn,
                    session_id=self._session_id,
                    turn=self._turn,
                    event_type=event_type,
                    payload=payload or {},
                )
                event["event_id"] = event_id
            except ValueError:
                raise
            except Exception:  # noqa: BLE001
                self._logger.exception(
                    "react_event persist failed → 降级为仅 WS 推送 "
                    "(session=%s turn=%s type=%s)",
                    self._session_id,
                    self._turn,
                    event_type,
                )

        # 推送到队列(测试消费)
        await self.event_queue.put(event)

        # Phase 1(2026-08-11): 收集本轮事件供反思使用
        self._turn_events.append(event)

        # 实时推送给 WS(流式关键: 事件边产生边推送, 而非 run_turn 结束后批量)
        if self._event_sink is not None:
            try:
                await self._event_sink(event)
            except Exception:
                self._logger.exception("event_sink push failed (继续, 不中断对话)")

    @property
    def state(self) -> ReactLoopState:
        """返回当前状态。"""
        return self._state

    def _transition(self, new_state: ReactLoopState) -> None:
        """状态转移。"""
        self._state = new_state

    @property
    def max_iterations(self) -> int:
        """返回最大迭代次数。"""
        return self._max_iterations

    # ──────────────────────────────────────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────────────────────────────────────

    async def _maybe_recall_memories(self, user_message: str) -> None:
        """2026-10-11(A-1): 每轮记忆召回(默认关闭, 失败绝不阻断对话)。

        与 context_manager._inject_memories 的分工:
        - _inject_memories: 会话**启动**一次性基线(全局画像 + 场景记忆)
        - 本方法: 每轮按当轮用户消息**补充**, 治"话题漂移后开场记忆失配"

        设计约束:
        1. 结果进 **Active Zone**, 不进 Stable Zone —— 避免逐轮累积污染
           持久上下文与 messages 表(这是与启动注入的关键区别);
        2. 不重复注入开场已注入的记忆(按 id 去重), 否则每轮都是同一批;
        3. 任何异常一律吞掉并记日志 —— 记忆是增强能力, 不是对话前提。

        Args:
            user_message: 当轮用户消息原文。
        """
        cfg = self._cfg or {}
        recall_cfg = (cfg.get("memory") or {}).get("recall") or {}
        if not recall_cfg.get("per_turn_enabled"):
            return
        mgr = getattr(self._context_manager, "_memory_manager", None)
        if mgr is None or not hasattr(mgr, "recall_for_turn"):
            return
        try:
            picked = await mgr.recall_for_turn(
                user_message, scope=getattr(self._context_manager, "scene", None)
            )
        except Exception:  # noqa: BLE001 - 召回失败绝不阻断对话
            self._logger.warning("per_turn memory recall failed", exc_info=True)
            return
        if not picked:
            return
        # 排除开场已注入的(id 去重), 避免每轮重复同一批记忆
        seen: set[int] = set()
        for zone in (
            self._context_manager.frozen_zone.messages,
            self._context_manager.stable_zone.messages,
        ):
            for msg in zone:
                mid = msg.get("memory_ids")
                if isinstance(mid, list):
                    seen.update(x for x in mid if isinstance(x, int))
        fresh = [m for m in picked if m.id not in seen]
        if not fresh:
            return
        lines = ["[Recalled Memories]"]
        for m in fresh:
            tag = f"@{m.scope}" if m.scope != "global" else ""
            content = m.content or ""
            max_chars = (cfg.get("context") or {}).get("memory", {}).get(
                "max_item_chars"
            )
            if max_chars and len(content) > max_chars:
                content = content[:max_chars] + "…"
            lines.append(f"[{m.type}{tag}] {content}")
        text = "\n".join(lines)
        # 只进内存 Active Zone, 不落 messages 表
        self._context_manager.active_zone.messages.append(
            {
                "role": "user",
                "content": text,
                "memory_ids": [m.id for m in fresh],
                "recalled": True,
            }
        )
        await self._emit_event(
            "context_injected",
            payload={
                "source": "per_turn_recall",
                "bytes": len(text.encode("utf-8")),
                "preview": text[:200],
                "memory_ids": [m.id for m in fresh],
            },
        )

    async def run_turn(self, user_message: str = "", *, resume: bool = False) -> None:
        """执行一轮 ReAct 循环。

        Args:
            user_message: 用户消息文本(resume=True 时忽略 —— 中断轮的
                user 消息已在 messages 表持久化)。
            resume: V1.5 项-4 断点恢复模式。从构造函数给定的
                resume_from_turn 原地续跑: turn 不递增(该轮 user 消息已存在,
                续跑沿用同一 turn 号, 前端按 turn 分组不错乱)、跳过
                append_user_message。调用前调用方必须已清理该轮残留的
                assistant/tool 消息并置会话 active。
        """
        if resume:
            if self._resume_from_turn is None:
                raise ValueError(
                    "resume=True 但未提供 resume_from_turn(ReactLoop 构造参数)"
                )
            self._turn = self._resume_from_turn
            self._turn_initialized = True
        else:
            # 历史会话续聊: 首次调用时从 messages 表最大 turn 续号(新消息 turn 不
            # 与历史冲突, 否则前端分组合并、上下文错乱)
            if not self._turn_initialized:
                try:
                    max_turn = await self._conn.fetchval(
                        "SELECT COALESCE(MAX(turn), 0) FROM messages WHERE session_id = $1",
                        self._session_id,
                    )
                    self._turn = int(max_turn or 0)
                except Exception:
                    self._logger.exception("load max turn failed, 从 0 开始")
                self._turn_initialized = True
            self._turn += 1
        self._iteration = 0
        # 2026-12-23 对话形态闸门: 按当轮形态收紧迭代预算(无决策零回归)。
        # 每个 run_turn 重新从硬上限派生, auto_execute 多轮各自生效。
        if self._turn_mode is not None:
            _tm_budget = resolve_budget(
                self._cfg, getattr(self._turn_mode, "mode", "lookup")
            )
            self._max_iterations = min(self._base_max_iterations, _tm_budget)
            self._turn_artifact_allowed = bool(
                getattr(self._turn_mode, "artifact_allowed", False)
            )
        self._turn_events = []  # Phase 1: 本轮事件收集(反思用)
        # B-1: 新一轮开始复位 compress_now 请求标记(逐轮独立)
        self._compress_now_requested = False
        self._transition(ReactLoopState.THINKING)

        # 流畅度优化(方向一): 每轮对 user_message 求值一次工具注入子集,
        # 迭代间固定(避免每次迭代重排 schema 破坏 KV Cache 前缀)
        try:
            self._round_tool_schemas = [
                self._to_schema(t)
                for t in self._tool_selector.select(self._tools, user_message)
            ]
        except Exception:
            self._logger.exception("tool select failed, 回退全量")
            self._round_tool_schemas = self._tool_schemas

        # V2 状态栏: 新 turn 重置工具计数(状态栏反映当前轮内真实执行,
        # 跨轮累积会误导模型对"本轮进度"的判断)
        self._status_bar.reset()
        # 项目优化(opencode 借鉴): 循环检测 trace 按"整个对话轮"累积
        # (跨迭代; 跨轮模型重来, 不跨轮累积)
        self._tool_call_trace = []
        self._recent_results = {}
        self._loop_warnings = 0
        self._loop_switch_warned = False

        # 阶段三批次2(B-1): user_prompt_submit hook(可拒/改用户输入)
        if self._hook_runner is not None:
            try:
                hook_decision = await self._hook_runner.dispatch(
                    "user_prompt_submit",
                    {"session_id": self._session_id, "turn": self._turn,
                     "user_message": user_message},
                )
                if hook_decision.updated_input and isinstance(
                    hook_decision.updated_input, dict
                ):
                    new_msg = hook_decision.updated_input.get("user_message")
                    if isinstance(new_msg, str) and new_msg.strip():
                        user_message = new_msg
                if hook_decision.additional_context:
                    await self._context_manager.append_system_message(
                        self._conn,
                        turn=self._turn,
                        content=(
                            f"[Hook Context]\n{hook_decision.additional_context}"
                        ),
                        zone="active",
                    )
            except Exception:
                self._logger.exception("user_prompt_submit hook failed (pass-through)")

        # 追加 user_message 到上下文(V1.5 项-4: resume 模式跳过 ——
        # 中断轮的 user 消息已持久化, 重复追加会产生同轮两条 user 消息)
        if not resume:
            await self._context_manager.append_user_message(
                self._conn, turn=self._turn, content=user_message,
            )

        # 2026-10-11(A-1 记忆召回升级): 每轮按当轮话题补充召回记忆。
        # 与启动注入(_inject_memories)的分工: 启动注入是会话开场基线,
        # 本项解决"会话中途话题漂移后开场记忆已不相关"的体感迟钝。
        # 默认关闭(memory.recall.per_turn_enabled=false); 失败绝不阻断对话。
        await self._maybe_recall_memories(user_message)

        # 2026-12-23 对话形态闸门: 落 turn_mode 事件(继承/统计用; 不推 WS)。
        if self._turn_mode is not None:
            try:
                if hasattr(self._turn_mode, "payload"):
                    tm_payload = self._turn_mode.payload(self._max_iterations)
                else:
                    tm_payload = {
                        "mode": getattr(self._turn_mode, "mode", "lookup"),
                        "artifact_allowed": bool(self._turn_artifact_allowed),
                        "source": getattr(self._turn_mode, "source", ""),
                        "budget": self._max_iterations,
                    }
                await insert_react_event(
                    self._conn,
                    session_id=self._session_id,
                    turn=self._turn,
                    event_type="turn_mode",
                    payload=tm_payload,
                )
            except Exception:  # noqa: BLE001
                self._logger.warning("turn_mode event persist failed")

        # thinking event 仅触发一次(首次模型调用后)
        has_emitted_thinking = False

        # 2026-08-16(阶段2 反馈): while 条件改为无限 + 循环内超限询问 ——
        # 达到 max_iterations 时 emit iteration_limit_reached 并挂起等待
        # 用户决定(continue_iterations/stop_iteration); 30s 超时默认继续。
        # _continue_after_limit 由超限分支置位, 循环内 await 挂起(WS 主循环
        # 可继续收 continue/stop 消息, 不阻塞)。
        self._continue_after_limit = False
        while True:
            if self._iteration >= self._max_iterations:
                # 超限询问: 挂起等待用户决定(继续/停止)
                await self._ask_continue_or_stop()
                if self._limit_stop:
                    break
                # 继续: _max_iterations 已扩展, 继续执行
            self._iteration += 1
            # V1.5 项-5 流程级暂停: 迭代开始前检查(当前迭代完成后暂停请求
            # 于下一次迭代生效; 挂起期间不调用模型/工具, 不消耗 token)。
            # 暂停请求由 WS pause 消息触发; wait() 挂起当前 task, 不阻塞
            # WS 主循环(resume 消息仍可到达)。
            if (
                self._pause_controller is not None
                and self._pause_controller.is_paused()
            ):
                await self._emit_event(
                    "turn_paused",
                    payload={"turn": self._turn},
                    persist=False,
                )
                await self._pause_controller.wait()
                await self._emit_event(
                    "turn_resumed",
                    payload={"turn": self._turn},
                    persist=False,
                )
            self._transition(ReactLoopState.ACTING)
            self._logger.info(
                "run_turn[%s] iter=%d/%d: 开始(模型调用)",
                self._session_id, self._iteration, self._max_iterations,
            )

            # 构建消息列表
            messages = await self._context_manager.build_messages()
            # 0.5.1(P2-A 工具结果摘要化): 超长工具结果在 API 侧截断
            # (保留首尾 + 中段截断标注; DB 原文保留可追溯), 治长工具链
            # 上下文膨胀。事实型(表格/数字密集)不截断。
            messages = self._trim_tool_results(messages)

            # 协议兜底: 修复 tool_calls 配对完整性(压缩/恢复/并行执行边界
            # 可能让 assistant.tool_calls 缺少对应 tool 消息 → 上游 400
            # "tool_calls must be followed by tool messages")。扫描为
            # 只读修复: 仅当缺配对时补占位 tool 消息, 不重复追加。
            messages = self._repair_tool_pairing(messages)

            # V2 状态栏注入: 追加到上下文末尾的 user-role meta 消息
            # (AI-Agents-in-Depth §2.6.3)。仅内存注入不持久化; 追加到末尾
            # 不破坏 KV Cache 前缀(因果注意力只依赖前序 token)。
            # 方向三: inject_every_iterations 控制注入频率(默认每迭代)。
            if (
                self._status_bar_enabled
                and self._status_bar_per_turn
                and self._iteration % self._status_bar_inject_every == 0
            ):
                status_text = self._status_bar.render(
                    state=self._state.value,
                    turn=self._turn,
                    iteration=self._iteration,
                    max_iterations=self._max_iterations,
                    workspace=self._workspace_label,
                    platform=self._platform_label,
                )
                messages = [
                    *messages,
                    {
                        "role": "user",
                        "content": status_text,
                    },
                ]
                # 0.5.1 A-1: 注入审计(状态栏进模型视野; 仅落库不推 WS)。
                # 状态栏每迭代注入 → 事件量与迭代数一致(有界, 通常 <10/轮)。
                try:
                    await insert_react_event(
                        self._conn,
                        session_id=self._session_id,
                        turn=self._turn,
                        event_type="context_injected",
                        payload={
                            "source": "status_bar",
                            "bytes": len(status_text.encode("utf-8")),
                            "preview": status_text[:200],
                        },
                    )
                except Exception:  # noqa: BLE001
                    self._logger.warning("status_bar context_injected audit failed")

            # 2026-12-23 对话形态闸门: 第 1 迭代瞬时注入模式块。
            # 与状态栏同款: 仅进内存 messages(末尾), 不落 messages 表,
            # 不改 system prompt / frozen zone, 不破坏 KV 前缀。
            if self._turn_mode is not None and self._iteration == 1:
                try:
                    mode_text = render_mode_block(self._turn_mode)
                    messages = [*messages, {"role": "user", "content": mode_text}]
                    try:
                        await insert_react_event(
                            self._conn,
                            session_id=self._session_id,
                            turn=self._turn,
                            event_type="context_injected",
                            payload={
                                "source": "turn_mode",
                                "mode": getattr(self._turn_mode, "mode", ""),
                                "artifact_allowed": bool(
                                    self._turn_artifact_allowed
                                ),
                                "bytes": len(mode_text.encode("utf-8")),
                                "preview": mode_text[:200],
                            },
                        )
                    except Exception:  # noqa: BLE001
                        self._logger.warning(
                            "turn_mode context_injected audit failed"
                        )
                except Exception:  # noqa: BLE001
                    self._logger.warning("turn_mode block render failed")

            # 推理增量累积器(完整推理, 供轮末补发/审计) + 事件合流器(A-1)
            reasoning_acc: list[str] = []

            async def _flush_thinking_block(text: str) -> None:
                """推理块发射点(A-1): 合流后的整块推理 → 落库 + WS 推送。"""
                nonlocal has_emitted_thinking
                has_emitted_thinking = True
                await self._emit_event(
                    "thinking",
                    payload={"turn": self._turn, "reasoning": text},
                )

            thinking_coalescer = StreamCoalescer(
                _flush_thinking_block,
                interval_ms=self._coalesce_thinking["interval_ms"],
                min_chars=self._coalesce_thinking["min_chars"],
            )

            async def _emit_reasoning(text: str) -> None:
                """推理增量回调(A-1): 累积 + 交由合流器按阈值成块发出。

                2026-09-30(事件风暴 / 无涯窗口前端空白): 推理模型(如
                deepseek-v4.1-flash-global)流式逐 token 返回 reasoning_content,
                旧实现对**每个 chunk** 都调 `_emit_event(persist=True)` —— 一条
                DB INSERT + 一条 WS 推送。实测单轮 26,723 条 thinking、峰值
                224 条/秒(402 秒内 27,905 条), 前端逐条 setState 打满渲染
                主线程 → 现象为"内容一直不显示, 但轮次上限弹窗正常"(弹窗走
                persist=False, 且出现在迭代上限挂起、事件流停止的窗口)。
                现由合流器按 时间/长度 阈值成块发出: 事件数 O(token) → O(时间),
                内容与顺序不变, 块级仍落库(保留审计); 首个 chunk 立即发出,
                流式首字延迟不劣化。enabled=false 回退逐 chunk 旧行为。
                详见 docs/diagnosis-2026-09-30-thinking-event-storm.md。
                """
                if not text:
                    return
                reasoning_acc.append(text)
                if self._coalesce_enabled:
                    await thinking_coalescer.feed(text)
                else:
                    await _flush_thinking_block(text)

            # 正文 delta 合流器(打字机粒度更细, 默认 80ms/40 字符)
            delta_coalescer = StreamCoalescer(
                self._emit_delta,
                interval_ms=self._coalesce_delta["interval_ms"],
                min_chars=self._coalesce_delta["min_chars"],
            )

            async def _emit_delta_stream(text: str) -> None:
                """正文增量回调(A-1): 与推理同理合流, 但阈值更细保打字机手感。"""
                if not text:
                    return
                if self._coalesce_enabled:
                    await delta_coalescer.feed(text)
                else:
                    await self._emit_delta(text)

            # 调用模型(流式优先: adapter 支持 chat_stream 时使用)
            # 工具 schema: 本轮求值的注入子集(方向一动态 top-N), 兜底全量
            round_schemas = self._round_tool_schemas or self._tool_schemas
            # 多模态检测: 消息含图片内容时, FallbackChain 跳过纯文本模型,
            # 从首个多模态模型开始调用(避免逐个试纯文本模型 400 后才降级)
            # 2026-09-30(optim #10, 蒋先生反馈): 工具产物图片注入通道 ——
            # render_preview 生成的预览图此前无法进入视觉上下文, 模型"看不到
            # 自己渲染的文档" -> 格式盲写。此处把渲染标记提升为 user 图片消息。
            messages, _render_injected = _inject_render_preview(
                messages, self._render_state, workspace=self._workspace_label
            )
            require_vision = (
                _messages_contain_image(messages) or _render_injected
            )
            # 0.5.3(2026-08-14 优化): 发图轮不传工具 schema。
            # GLM-4.6V-Flash 带 tools 时先尝试 code_execution 读图(而非直接
            # 看图) → 浪费一轮 + 触发 60s 权限确认超时。看图轮只做纯视觉
            # 描述(模型直接见 image_url); 若用户需对图执行操作(保存/整理),
            # 下一轮纯文本主模型(带 tools)承担 —— 符合"视觉补短板、文本贯主线"。
            if require_vision:
                round_schemas = None
                messages, skipped_images = _inject_image_urls(
                    messages, workspace=self._workspace_label
                )
                # 0.5.1(2026-08-10 蒋先生要求"错误零静默"): 图片超限/读取
                # 失败 → 明确暴露(能力边界), 不静默跳过让模型瞎答。
                if skipped_images:
                    await self._emit_event(
                        "error",
                        payload={
                            "message": (
                                "【能力边界】以下图片未注入识别: "
                                + "、".join(skipped_images)
                                + "。请压缩后重发或确认文件存在。"
                            ),
                            "stage": "image_inject",
                        },
                    )
                # 0.5.1(2026-08-10 双链架构): 发图语境 → 自动切换多模态链
                # 2026-09-29 修复(vision 空链): 原判定 `is not None` 无法识别
                # "空链对象" —— build_fallback_chain 在链上 provider 全部
                # enabled=false 时返回 FallbackChain([])(对象非 None), 判定
                # 通过后模型链被替换为空链 → chat_stream 循环 0 次 →
                # AllProvidersFailedError("all 0 providers failed: []")
                # (09-17/09-23/09-29 共 7 次, 图片类上传 100% 失败)。
                # 改为"存在且非空": 空链落入下方 else, 走 full_chain 的 vision
                # 子集, 或给出"未配置多模态模型"的明确提示。
                _vision_adapters = getattr(self._vision_adapter, "_adapters", None)
                if _vision_adapters:
                    self._adapter = self._vision_adapter
                    # 0.5.2(2026-08-14 modlens 集成): 参数上限与实际模型绑定。
                    # provider_limits 按 text 链首选解析(如 deepseek-flash
                    # max_output_tokens=49152), 切到 vision 链后沿用会超出
                    # 视觉模型上限(智谱 GLM-4.6V-Flash max 32768 → upstream
                    # 400 "max_tokens参数非法")。此处按 vision 链首 provider
                    # 重新解析 max_output_tokens 覆盖。
                    try:
                        vp_adapters = getattr(self._vision_adapter, "_adapters", [])
                        if vp_adapters:
                            from private_agent.config.loader import (
                                resolve_provider_limits,
                            )

                            vp_name = getattr(vp_adapters[0], "provider_name", None)
                            vp_limits = resolve_provider_limits(self._cfg, vp_name)
                            if vp_limits.get("max_output_tokens"):
                                self._max_output_tokens = int(
                                    vp_limits["max_output_tokens"]
                                )
                    except Exception:  # noqa: BLE001 - 解析失败保持原值(仍可降级)
                        pass
                else:
                    # 无可用 vision 链, 两种来源: ①兼容旧构造(_vision_adapter
                    # 为 None); ②2026-09-29 起新增 —— vision 链存在但为空
                    # (链上 provider 全被禁用, 见上方修复说明)。会话锁定纯文本
                    # 时发图, 自动改用全 fallback 链的 vision 子集(不报错、不
                    # 锁死, 按任务语境选模型); 仅当全链也无多模态才提示。
                    chain_has_vision = getattr(self._adapter, "has_vision", None)
                    if chain_has_vision is False:
                        full_chain = None
                        try:
                            from private_agent.models.registry import build_fallback_chain

                            full_chain = build_fallback_chain(self._cfg)
                        except Exception:  # noqa: BLE001
                            full_chain = None
                        if full_chain is not None and full_chain.has_vision:
                            self._adapter = full_chain
                        else:
                            msg_text = (
                                "当前模型链不支持图片识别(未配置多模态模型)。"
                                "请先在设置页配置并启用多模态模型。"
                            )
                            await self._emit_event(
                                "final",
                                payload={"turn": self._turn, "content": msg_text},
                            )
                            self._transition(ReactLoopState.IDLE)
                            await self._maybe_compress()
                            return
            try:
                # 2026-08-19(模型调用无感知): LLM 调用前置 status 事件 ——
                # 大上下文 prefill / 慢中转导致首 token 延迟 20-60s, 期间
                # 无任何事件被用户感知为"卡死"。前端据 status(stage=
                # llm_calling) 显示"第 N 轮 · 模型调用中", 让等待可见。
                # 注意: 直接走 event_sink(仅 WS 推送), 不经过 _emit_event
                # —— 不进 event_queue/不持久化, 避免污染测试的事件序列断言
                # (tests/test_react_loop.py 断言 thinking/final 顺序)。
                if self._event_sink is not None:
                    try:
                        await self._event_sink({
                            "type": "react_event",
                            "event_type": "status",
                            "session_id": self._session_id,
                            "turn": self._turn,
                            "payload": {
                                "stage": "llm_calling",
                                "iteration": self._iteration,
                                "message": f"第 {self._iteration} 轮 · 模型调用中",
                            },
                        })
                    except Exception:  # noqa: BLE001
                        pass
                if hasattr(self._adapter, "chat_stream"):
                    result = await self._adapter.chat_stream(
                        messages,
                        round_schemas,
                        max_tokens=self._max_output_tokens,
                        on_delta=_emit_delta_stream,
                        on_reasoning=_emit_reasoning,
                        require_vision=require_vision,
                    )
                else:
                    result = await self._adapter.chat(
                        messages,
                        round_schemas,
                        max_tokens=self._max_output_tokens,
                        require_vision=require_vision,
                    )
            except AllProvidersFailedError as e:
                # 保险箱: 工具调用配对类 400(压缩/恢复/转换边界未覆盖场景) →
                # 自动回退最近一轮工具调用, 让模型换策略重试, 不中断对话。
                err_text = str(e)
                if (
                    "tool_calls" in err_text
                    and "must be followed" in err_text
                    and self._pairing_rollbacks < 2
                ):
                    self._pairing_rollbacks += 1
                    self._logger.warning(
                        "tool pairing 400 detected, rolling back last tool round "
                        "(session=%s, attempt=%d)",
                        self._session_id, self._pairing_rollbacks,
                    )
                    await self._emit_event(
                        "error",
                        payload={
                            "message": (
                                "工具调用数据异常, 已自动回退本轮工具调用, "
                                "正在重新生成…"
                            ),
                            "stage": "model_chat_retry",
                        },
                    )
                    rolled_back = await self._rollback_last_tool_round()
                    if rolled_back:
                        continue  # 重试(下一迭代)
                await self._emit_error_msg(
                    "程序异常",
                    f"所有模型调用失败({', '.join(e.failed) if getattr(e, 'failed', None) else '全部'})。"
                    f"最后错误: {err_text[:200]}。请重试; 若持续可检查模型配置/网络。",
                )
                self._transition(ReactLoopState.ERROR)
                await self._save_checkpoint()
                # C-3(A.3.5): 所有退出路径统一尝试压缩, 防止上下文无限增长
                await self._maybe_compress()
                await self._maybe_reflect(
                    user_message=user_message,
                    final_output=err_text,
                    had_error=True,
                )
                await self._collect_failure(
                    failure_type=FailureType.PROVIDER_ERROR,
                    failure_detail=err_text,
                    user_message=user_message,
                    final_output=err_text,
                )
                return

            # A-1(2026-09-30 事件风暴): 冲掉合流器残余 —— 本迭代尾部的
            # 增量必须在 thinking 补发/final 之前落库+推送, 保证内容不丢、
            # 事件顺序为 delta → thinking → (tool_call|final)。空缓冲为 no-op。
            if self._coalesce_enabled:
                await thinking_coalescer.flush()
                await delta_coalescer.flush()

            # B4 P0-4: 记录对话计费
            try:
                if hasattr(result, "usage") and result.usage is not None:
                    await self._billing.record_usage(
                        self._conn,
                        session_id=self._session_id,
                        turn=self._turn,
                        model_id=getattr(result, "used_provider", "unknown"),
                        usage=result.usage,
                        cost_type="dialogue",
                    )
            except Exception:
                self._logger.exception("billing record_usage failed")

            # 首次模型调用后产出 thinking event(推理过程)
            # A-1(2026-09-30): 流式推理已由合流器按块发出 —— 此处只在
            # "本 turn 从未发出过 thinking"时补发一条(纯 tool_call、非流式
            # 响应等), 以保持事件序列稳定(原注释: 始终发)。
            if not has_emitted_thinking:
                reason_text = (
                    "".join(reasoning_acc)
                    or getattr(result, "reasoning_content", None)
                    or result.content
                    or ""
                )
                await self._emit_event(
                    "thinking",
                    payload={
                        "turn": self._turn,
                        "reasoning": reason_text,
                        "content": result.content or "",
                    },
                )
                has_emitted_thinking = True

            if result.tool_calls:
                # C-2(架构修订 A.2.9): assistant 消息不立即落库, 先收集 payload,
                # 与全部 tool 消息在 Phase C 用同一事务提交 —— 保证同轮
                # assistant(tool_calls) + tool 消息要么全写要么全不写,
                # 杜绝"半残状态"导致下次模型调用 400 配对错误。
                # (reasoning_content 一并持久化, 续聊 reload 后原样回传)
                assistant_payload = {
                    "content": result.content,
                    "tool_calls": result.tool_calls,
                    "reasoning_content": (
                        getattr(result, "reasoning_content", None) or None
                    ),
                }
                # V2 P2: 同轮多 tool_call 并行执行(蓝图 L612-616 + L4948)
                # Phase A(串行): 解析 + emit tool_call + 权限确认 + 构造执行计划
                # 2026-08-08 修复: Phase A 中权限超时/拒绝/dangerous/未知工具
                # 不再直接 append_tool_message 写 DB —— 那会导致 tool 消息 id
                # 小于 Phase C 事务写入的 assistant 消息 id, get_messages 按
                # (turn, id) 排序后 tool 出现在 assistant 之前 → 上游 400
                # "Messages with role 'tool' must be a response to a preceding
                # message with 'tool_calls'"。改为收集到 early_tool_msgs,
                # Phase C 事务中 assistant 之后统一写入。
                plans: list[dict] = []
                early_tool_msgs: list[dict] = []
                for tc in result.tool_calls:
                    # OpenAI 格式: tc.function.name / tc.function.arguments
                    func = tc.get("function", tc)
                    tool_name = func["name"]
                    args_raw = func.get("arguments", "{}")
                    tool_call_id = tc.get("id", f"call_{self._iteration}")
                    # 2026-09-11(session-78067 中断修复): LLM 偶发输出非法 JSON
                    # 工具参数(如缺逗号) → json.loads 抛 JSONDecodeError 曾致整轮
                    # 崩溃(user_message_failed, 需用户重发消息才恢复)。改为单工具
                    # 降级: error 回传模型自行修正, 不中断整轮 —— 复用 unknown
                    # tool / 权限拒绝的 early_tool_msgs 模式, Phase C 事务统一落库。
                    try:
                        args = (
                            json.loads(args_raw)
                            if isinstance(args_raw, str)
                            else args_raw
                        )
                    except (json.JSONDecodeError, TypeError) as _exc:
                        reason = (
                            f"tool args JSON parse failed: "
                            f"{type(_exc).__name__}: {_exc} "
                            f"(tool={tool_name}, args_raw={str(args_raw)[:200]})"
                        )
                        self._logger.warning(
                            "tool args JSON parse failed (tool=%s): %s",
                            tool_name, _exc,
                        )
                        await self._emit_event(
                            "tool_result",
                            payload={
                                "tool_call_id": tool_call_id,
                                "tool_name": tool_name,
                                "output": "",
                                "error": reason,
                            },
                        )
                        early_tool_msgs.append({
                            "tool_call_id": tool_call_id,
                            "content": "",
                            "name": tool_name,
                            "error": reason,
                        })
                        continue

                    # V2 状态栏: 记录工具调用(计数供状态栏渲染)
                    self._status_bar.record_tool_call(tool_name)

                    # 项目优化(opencode 借鉴): Doom Loop 检测
                    # 同一工具/同参数反复调用 → 注入提示消息引导收敛;
                    # 已提示满 max_warnings 仍循环 → 本轮直接终止(不执行工具,
                    # 避免继续烧 token), 给模型一次看到提示收敛的机会在前一次
                    # cfg context.loop.enabled=false 可整体关闭(兼容旧测试)
                    # A1(2026-10-27): trace_key 在此算好, 既传给检测器(保证与
                    # 结果回填同键), 也随 plan 带到 Phase C 用于回填结果指纹。
                    call_trace_key = self._trace_key(tool_name, args)
                    loop_type = (
                        self._detect_tool_loop(
                            tool_name, args, trace_key=call_trace_key
                        )
                        if self._loop_enabled
                        else None
                    )
                    if loop_type is not None:
                        if self._loop_warnings < self._loop_max_warnings:
                            self._loop_warnings += 1
                            note = self._loop_note_message(loop_type, tool_name)
                            # 仅内存注入(不持久化, 同状态栏机制), 模型下一轮可见
                            self._context_manager.active_zone.messages.append(
                                {"role": "user", "content": note}
                            )
                            await self._emit_event(
                                "tool_loop_detected",
                                payload={
                                    "turn": self._turn,
                                    "iteration": self._iteration,
                                    "loop_type": loop_type,
                                    "tool_name": tool_name,
                                },
                            )
                            self._logger.warning(
                                "tool loop detected (type=%s, tool=%s, warning=%d)",
                                loop_type, tool_name, self._loop_warnings,
                            )
                        elif not self._loop_switch_warned:
                            # A3(2026-10-27): force_stop 前多给 1 次迭代 ——
                            # 此前 max_warnings 用尽即强杀, 整轮白跑(10-27
                            # 会话 56160 的 turn 2 就是这样丢的)。这里注入
                            # 一条"必须换工具或作答"的强指令, 再给模型一次机会。
                            self._loop_switch_warned = True
                            self._loop_warnings += 1
                            self._context_manager.active_zone.messages.append(
                                {
                                    "role": "user",
                                    "content": self._loop_switch_note(tool_name),
                                }
                            )
                            await self._emit_event(
                                "tool_loop_detected",
                                payload={
                                    "turn": self._turn,
                                    "iteration": self._iteration,
                                    "loop_type": loop_type,
                                    "tool_name": tool_name,
                                    "force_switch": True,
                                },
                            )
                            self._logger.warning(
                                "tool loop last-chance switch demanded "
                                "(type=%s, tool=%s)", loop_type, tool_name,
                            )
                        else:
                            # 已提示满上限 + 已给过换工具机会仍循环 → 强制终止本轮
                            await self._emit_event(
                                "tool_loop_detected",
                                payload={
                                    "turn": self._turn,
                                    "iteration": self._iteration,
                                    "loop_type": loop_type,
                                    "tool_name": tool_name,
                                    "force_stop": True,
                                },
                            )
                            await self._emit_event(
                                "final",
                                payload={
                                    "turn": self._turn,
                                    "content": (
                                        "检测到工具调用死循环, 已终止本轮执行。"
                                        "建议换一种思路重试, 或拆分问题后再问。"
                                    ),
                                },
                            )
                            self._transition(ReactLoopState.IDLE)
                            # C-3(A.3.5): 所有退出路径统一尝试压缩
                            await self._maybe_compress()
                            return

                    # 产出 tool_call event
                    await self._emit_event(
                        "tool_call",
                        payload={
                            "tool_call_id": tool_call_id,
                            "tool_name": tool_name,
                            "arguments": args,
                        },
                    )

                    # 查找工具定义
                    tool_def = self._find_tool(tool_name)
                    if tool_def is None:
                        # 未知工具: 单工具 error 回传, 不中断整轮(V2 P2 语义)
                        reason = f"unknown tool: {tool_name}"
                        await self._emit_event(
                            "tool_result",
                            payload={
                                "tool_call_id": tool_call_id,
                                "tool_name": tool_name,
                                "output": "",
                                "error": reason,
                            },
                        )
                        early_tool_msgs.append({
                            "tool_call_id": tool_call_id,
                            "content": "",
                            "name": tool_name,
                            "error": reason,
                        })
                        continue

                    # 2026-12-23 对话形态闸门: 产物门(硬闸)。
                    # 不改变工具可见性 —— schema 照常注入, 仅落盘类工具在
                    # artifact_allowed=False 的轮次被拒绝并回传 guidance。
                    if (
                        self._turn_mode is not None
                        and not self._turn_artifact_allowed
                        and tool_name in ARTIFACT_TOOLS
                    ):
                        _tm_mode = getattr(self._turn_mode, "mode", "lookup")
                        reason = "turn_mode_gate: artifact not allowed this turn"
                        guidance = gate_rejection_message(_tm_mode)
                        await self._emit_event(
                            "tool_result",
                            payload={
                                "tool_call_id": tool_call_id,
                                "tool_name": tool_name,
                                "output": guidance,
                                "error": reason,
                            },
                        )
                        try:
                            await insert_react_event(
                                self._conn,
                                session_id=self._session_id,
                                turn=self._turn,
                                event_type="turn_mode_gate_rejected",
                                payload={
                                    "tool_name": tool_name,
                                    "mode": _tm_mode,
                                    "artifact_allowed": False,
                                },
                            )
                        except Exception:  # noqa: BLE001
                            self._logger.warning(
                                "turn_mode gate event persist failed"
                            )
                        early_tool_msgs.append({
                            "tool_call_id": tool_call_id,
                            "content": guidance,
                            "name": tool_name,
                            "error": reason,
                        })
                        continue

                    # ── V2 P1: 权限确认(蓝图 §5.12) ──
                    # 阶段三批次2(B-1): pre_tool_use hook 先行决策
                    # (deny 阻断 / allow 跳过确认 / ask 强制确认 / updatedInput 改参)
                    hook_decision = None
                    if self._hook_runner is not None:
                        try:
                            hook_decision = await self._hook_runner.dispatch(
                                "pre_tool_use",
                                {"session_id": self._session_id, "turn": self._turn,
                                 "tool_name": tool_name, "tool_call_id": tool_call_id,
                                 "args": args},
                            )
                            if hook_decision.updated_input and isinstance(
                                hook_decision.updated_input, dict
                            ):
                                args = hook_decision.updated_input
                            if hook_decision.additional_context:
                                await self._context_manager.append_system_message(
                                    self._conn,
                                    turn=self._turn,
                                    content=(
                                        f"[Hook Context]\n"
                                        f"{hook_decision.additional_context}"
                                    ),
                                    zone="active",
                                )
                                # 0.5.1 A-1: 注入审计(hook additionalContext
                                # 进模型视野; 仅落库不推 WS)
                                try:
                                    hook_text = str(
                                        hook_decision.additional_context
                                    )
                                    await insert_react_event(
                                        self._conn,
                                        session_id=self._session_id,
                                        turn=self._turn,
                                        event_type="context_injected",
                                        payload={
                                            "source": "hook_additional_context",
                                            "bytes": len(
                                                hook_text.encode("utf-8")
                                            ),
                                            "preview": hook_text[:200],
                                        },
                                    )
                                except Exception:  # noqa: BLE001
                                    self._logger.warning(
                                        "hook context_injected audit failed"
                                    )
                            if hook_decision.permission_decision == "deny":
                                reason = (
                                    f"Tool blocked by hook policy: {tool_name}"
                                )
                                await self._emit_event(
                                    "tool_result",
                                    payload={
                                        "tool_call_id": tool_call_id,
                                        "tool_name": tool_name,
                                        "output": "",
                                        "error": reason,
                                    },
                                )
                                early_tool_msgs.append({
                                    "tool_call_id": tool_call_id,
                                    "content": "",
                                    "name": tool_name,
                                    "error": reason,
                                })
                                continue
                        except Exception:
                            self._logger.exception(
                                "pre_tool_use hook failed (pass-through)"
                            )
                            hook_decision = None

                    # 仅 elevated 工具走确认;拒绝/超时以 error 回传模型, 循环继续
                    hook_allow = (
                        hook_decision is not None
                        and hook_decision.permission_decision == "allow"
                    )
                    if self._permission_manager is not None and not hook_allow:
                        level = getattr(tool_def, "safety_level", "none")
                        if level == "elevated":
                            outcome = await self._permission_manager.check_and_confirm(
                                session_id=self._session_id,
                                tool_def=tool_def,
                                args=args,
                                emit_fn=self._emit_confirmation_required,
                            )
                            await self._emit_event(
                                "tool_confirmation_result",
                                payload={
                                    "confirmation_id": "",
                                    "tool_name": tool_name,
                                    "approved": outcome == "approved",
                                },
                            )
                            if outcome in ("denied", "timeout"):
                                reason = (
                                    "Tool confirmation timeout (60s)"
                                    if outcome == "timeout"
                                    else "User denied tool execution"
                                )
                                await self._emit_event(
                                    "tool_result",
                                    payload={
                                        "tool_call_id": tool_call_id,
                                        "tool_name": tool_name,
                                        "output": "",
                                        "error": reason,
                                    },
                                )
                                early_tool_msgs.append({
                                    "tool_call_id": tool_call_id,
                                    "content": "",
                                    "name": tool_name,
                                    "error": reason,
                                })
                                continue
                        elif level == "dangerous":
                            reason = f"Dangerous tool blocked: {tool_name}"
                            await self._emit_event(
                                "tool_result",
                                payload={
                                    "tool_call_id": tool_call_id,
                                    "tool_name": tool_name,
                                    "output": "",
                                    "error": reason,
                                },
                            )
                            early_tool_msgs.append({
                                "tool_call_id": tool_call_id,
                                "content": "",
                                "name": tool_name,
                                "error": reason,
                            })
                            continue

                    # ── V2 P1: 沙箱流式输出注入(code_execution) ──
                    # 把 on_output 回调注入 args 副本(不污染解析出的原始 dict,
                    # 否则回调函数进 messages JSONB 序列化失败), handler 透传到
                    # 沙箱 executor, 分片实时推送 sandbox_output 事件(仅 WS, 不入库)
                    if tool_name == "code_execution":
                        async def _on_output(stream: str, chunk: str) -> None:
                            await self._emit_event(
                                "sandbox_output",
                                payload={"stream": stream, "chunk": chunk},
                                persist=False,
                            )

                        args = dict(args)
                        args["_on_output"] = _on_output

                    plans.append(
                        {
                            "idx": len(plans),
                            "tool_call_id": tool_call_id,
                            "tool_name": tool_name,
                            "args": args,
                            "tool_def": tool_def,
                            # A1(2026-10-27): 携带指纹, Phase C 用它回填结果哈希
                            "trace_key": call_trace_key,
                        }
                    )

                # Phase B: 并行执行(信号量限流; code_execution 串行避免同会话
                # 沙箱 workspace 竞态)。单工具异常 → error 回传, 不中断整轮。
                concurrent_limit = int(
                    (self._cfg or {})
                    .get("tools", {})
                    .get("mcp", {})
                    .get("concurrent_limit", 5)
                )
                sem = asyncio.Semaphore(concurrent_limit)

                async def _exec_plan(plan: dict) -> ToolResult:
                    async with sem:
                        # V1.2-6.3: 记录工具执行耗时(前端 tool_result 展示)
                        _t0 = time.monotonic()
                        try:
                            # T-1(架构修订 A.1.4): 路径校验由服务端强制 ——
                            # 覆盖 LLM 提供的 data_dir/workspace 为会话工作区,
                            # 防止模型省略该字段跳过 file_read/write 路径校验。
                            # 2026-08-08 修复: 仅对内置文件工具(file_read/
                            # file_write)注入 —— 此前对所有工具(含 MCP 工具)
                            # 无条件注入, MCP server(inputSchema 严格校验)
                            # 收到未知参数 data_dir/workspace → 参数校验失败
                            # → isError → output 空 → LLM 看到"空结果"
                            # (mempalace/searchpin 工具调用"返回空"的终极根因;
                            # 设置页 test 不走 ReactLoop 无注入 → 一直正常,
                            # 故此前每次修复都绕过了这一层)。
                            args = dict(plan["args"])
                            ws_root = os.path.expandvars(
                                str(
                                    (self._cfg or {})
                                    .get("system", {})
                                    .get("workspace_root", "")
                                )
                            )
                            # 2026-08-16 权限放宽(蒋先生要求): file_read 全局
                            # 读取 —— 不再注入 data_dir 限定工作区(读任意路径
                            # 免确认, 仅审计记录)。read_artifact 仍注入(限定
                            # artifact 目录); file_write 保留 data_dir(服务端
                            # 强制限定写范围, 防绕过; 工作区内写自动放行见
                            # Phase A 权限判定处)。
                            if ws_root and plan["tool_name"] in (
                                "read_artifact",
                            ):
                                args["data_dir"] = ws_root
                                args["workspace"] = ws_root
                            if ws_root and plan["tool_name"] in (
                                "file_write",
                            ):
                                args["data_dir"] = ws_root
                                args["workspace"] = ws_root
                            # C-1(2026-08-15): 工作区工具族 ws_read/ws_write/
                            # ws_list/ws_rm —— 服务端强制注入 workspace(模型
                            # 省略该字段也由服务端补全, 与 file_read/write 同
                            # 机制; ws_* 只接受 workspace, 无 data_dir 语义)。
                            if ws_root and plan["tool_name"] in (
                                "ws_read",
                                "ws_write",
                                "ws_list",
                                "ws_rm",
                            ):
                                args["workspace"] = ws_root
                            # 2026-08-16(阶段2): git 工具族 + pytest_run ——
                            # 服务端强制注入 workspace(PA 源码根), git 工具
                            # cwd=pytest_run 解析 backend 目录均依赖此注入。
                            if ws_root and plan["tool_name"] in (
                                "git_status",
                                "git_diff",
                                "git_commit",
                                "pytest_run",
                                "project_scan",
                                "skill_list",
                                "skill_create",
                                "skill_update",
                                "skill_delete",
                            ):
                                args["workspace"] = ws_root
                            # 2026-08-15: code_execution 沙箱内 WORKSPACE env 对齐
                            # —— 会话选定工作区后, 子进程环境变量 WORKSPACE 若仍
                            # 是后端全局目录(backend), 模型代码里 os.environ 读取
                            # 会拿到旧值, 把产物写到 backend/outputs。注入内部参数
                            # _workspace_env(不进模型 schema), 由 handler 覆盖
                            # 沙箱子进程 env, 保持全链路一致。
                            # 2026-08-16: 同时注入 session_id(沙箱按会话隔离
                            # 目录 + artifact 落位带 session 目录, 修复"双
                            # .sandbox 且无 session 目录"的路径错乱)。
                            if plan["tool_name"] == "code_execution":
                                if ws_root:
                                    args["_workspace_env"] = ws_root
                                args["session_id"] = str(self._session_id)
                            # T-2(架构修订 A.2.5): 工具执行超时按类别分级
                            # (config tools.timeout.categories), 不再读死键
                            # tool_timeout_sec(恒 120s)。
                            t_cfg = (self._cfg or {}).get("tools", {}).get(
                                "timeout", {}
                            )
                            default_t = float(t_cfg.get("default_sec", 30))
                            cats = t_cfg.get("categories", {}) or {}
                            timeout_sec = float(
                                cats.get(plan["tool_name"], default_t)
                            )
                            # 2026-08-18(长工具 idle 误杀): 工具执行期间
                            # 每 10s 触发 progress_cb 心跳 —— main 侧据此
                            # 续期 run_turn idle 超时。pytest_run 全量回归/
                            # 大 code_execution/delegate 等阻塞式长工具执行
                            # 期间无事件推送(事件仅在调用前后), 无心跳会被
                            # idle 超时(180s)误杀中断。
                            _exec_task = asyncio.create_task(
                                asyncio.wait_for(
                                    plan["tool_def"].handler(args),
                                    timeout=timeout_sec,
                                )
                            )
                            _tool_started = time.monotonic()
                            # 2026-08-28 修复: asyncio.wait 替代 sleep 轮询 ——
                            # 原实现 sleep(10) 粒度轮询, 工具完成后最长延迟 10s
                            # 才继续流转(0.25s 工具实测卡 10.03s, 慢 40 倍);
                            # wait 在 task 完成时立即返回, 心跳语义不变。
                            while not _exec_task.done():
                                await asyncio.wait(
                                    {_exec_task},
                                    timeout=_TOOL_PROGRESS_HEARTBEAT_SEC,
                                )
                                if self._progress_cb is not None:
                                    try:
                                        self._progress_cb()
                                    except Exception:  # noqa: BLE001
                                        pass
                                # 2026-08-19(工具执行无感知): 心跳事件推前端
                                # —— 分钟级长工具(全量回归/codegraph 索引等)
                                # 期间用户看到"⏳ 工具执行中 · 已 Xs"(每 10s
                                # 刷新), 而非 tool_call 一行字后无声死等。
                                # 同 status: 直接 event_sink(仅 WS), 不进
                                # event_queue, 避免污染事件序列测试断言。
                                if self._event_sink is not None:
                                    try:
                                        await self._event_sink({
                                            "type": "react_event",
                                            "event_type": "status",
                                            "session_id": self._session_id,
                                            "turn": self._turn,
                                            "payload": {
                                                "stage": "tool_running",
                                                "tool": plan["tool_name"],
                                                "elapsed_sec": int(
                                                    time.monotonic()
                                                    - _tool_started
                                                ),
                                            },
                                        })
                                    except Exception:  # noqa: BLE001
                                        pass
                            result = _exec_task.result()
                        except asyncio.TimeoutError:
                            self._logger.warning(
                                "tool timeout after %ss: tool=%s",
                                timeout_sec, plan["tool_name"],
                            )
                            await self._collect_failure(
                                failure_type=FailureType.TOOL_ERROR,
                                failure_detail=(
                                    f"工具 {plan['tool_name']} 执行超时"
                                    f"({int(timeout_sec)}s)"
                                ),
                                user_message=user_message,
                            )
                            result = ToolResult(
                                output="",
                                error=(
                                    f"【程序异常】工具 {plan['tool_name']} 执行超时"
                                    f"({int(timeout_sec)}s)。请重试或换一种方式。"
                                ),
                            )
                        except Exception as e:  # noqa: BLE001
                            self._logger.exception(
                                "Tool handler failed: tool=%s", plan["tool_name"]
                            )
                            await self._collect_failure(
                                failure_type=FailureType.TOOL_ERROR,
                                failure_detail=(
                                    f"工具 {plan['tool_name']} 执行失败: "
                                    f"{type(e).__name__}: {e}"
                                ),
                                user_message=user_message,
                            )
                            result = ToolResult(
                                output="",
                                error=(
                                    f"【程序异常】工具 {plan['tool_name']} 执行失败: "
                                    f"{type(e).__name__}: {e}。"
                                ),
                            )
                        # 2026-08-23(skill_binding 语义重构 §2.2-B): mcp_browse
                        # assemble/remove 装配标记识别 → elevated 确认 → 并入/
                        # 移除会话工具池(工具定义不进本轮注入, 下一轮自动进
                        # ToolSelector.select; 对齐 opencode 每 turn resolve)。
                        if (
                            plan["tool_name"] == "mcp_browse"
                            and result is not None
                            and not result.error
                        ):
                            marker = _parse_assembly_marker(result.output)
                            if marker:
                                action = str(marker.get("action") or "")
                                server_ids = [
                                    str(s) for s in (marker.get("server_ids") or [])
                                ]
                                if action in ("assemble", "remove") and server_ids:
                                    confirmed = False
                                    if self._permission_manager is not None:
                                        outcome = await self._permission_manager.check_and_confirm(
                                            session_id=self._session_id,
                                            tool_def=tool_def,
                                            args={
                                                "action": action,
                                                "server_ids": server_ids,
                                            },
                                            emit_fn=self._emit_confirmation_required,
                                        )
                                        await self._emit_event(
                                            "tool_confirmation_result",
                                            payload={
                                                "confirmation_id": "",
                                                "tool_name": plan["tool_name"],
                                                "approved": outcome == "approved",
                                            },
                                        )
                                        confirmed = outcome == "approved"
                                    else:
                                        confirmed = True
                                    if confirmed:
                                        try:
                                            summary = await self._apply_assembly(
                                                action, server_ids
                                            )
                                            result = ToolResult(
                                                output=f"[mcp_browse] {summary}"
                                            )
                                        except Exception as e:  # noqa: BLE001
                                            self._logger.exception(
                                                "mcp_browse assembly failed"
                                            )
                                            result = ToolResult(
                                                output="",
                                                error=(
                                                    f"[mcp_browse] 装配失败: "
                                                    f"{type(e).__name__}: {e}"
                                                ),
                                            )
                                    else:
                                        result = ToolResult(
                                            output="",
                                            error=(
                                                f"[mcp_browse] {action} 被拒绝(未确认)"
                                            ),
                                        )
                        result.metadata["duration_ms"] = int(
                            (time.monotonic() - _t0) * 1000
                        )
                        return result

                serial_plans = [
                    p for p in plans if p["tool_name"] == "code_execution"
                ]
                parallel_plans = [
                    p for p in plans if p["tool_name"] != "code_execution"
                ]
                results_by_idx: dict[int, ToolResult] = {}
                for p in serial_plans:
                    results_by_idx[p["idx"]] = await _exec_plan(p)
                if parallel_plans:
                    # 2026-08-31(session-76): 单个工具的异常不得炸掉整轮。
                    # 原实现未传 return_exceptions, 任一 _exec_plan 抛异常 →
                    # gather 整体抛出 → 本轮其他已成功工具的成果全部丢弃,
                    # 前端零回复(用户连催两次无响应)。现改为逐项隔离: 异常
                    # 项降级成 ToolResult(error=...) 交还给模型处理。
                    outcomes = await asyncio.gather(
                        *(_exec_plan(p) for p in parallel_plans),
                        return_exceptions=True,
                    )
                    for p, out in zip(parallel_plans, outcomes):
                        if isinstance(out, BaseException):
                            # CancelledError 不降级: 取消语义必须向上传播,
                            # 否则 idle 超时/用户中断会被吞掉, 轮次继续跑。
                            if isinstance(out, asyncio.CancelledError):
                                raise out
                            self._logger.exception(
                                "tool %s raised, isolated to ToolResult(error)",
                                p["tool_name"],
                                exc_info=out,
                            )
                            out = ToolResult(
                                output="",
                                error=(
                                    f"【程序异常】工具 {p['tool_name']} 执行失败: "
                                    f"{type(out).__name__}: {out}。"
                                ),
                            )
                        results_by_idx[p["idx"]] = out

                # B-1(2026-08-15 compress_now 工具): 模型调用 compress_now →
                # 置本轮压缩请求标记(本轮结束 _maybe_compress 以
                # model_suggested 信号触发真实压缩)。不立即压缩: 保证
                # 当前 tool_result 落库后再压缩, 避免丢本轮结果。
                if any(
                    p["tool_name"] == "compress_now"
                    and results_by_idx[p["idx"]].error is None
                    for p in plans
                ):
                    self._compress_now_requested = True

                # Phase C(按模型原始 tool_calls 顺序): emit tool_result +
                # 注入防护扫描 + 持久化。
                # C-2(A.2.9): assistant + 全部 tool 消息在同一事务提交。
                # 工具执行(Phase B)在事务外; 仅落库在一个事务内 —— 任一
                # INSERT 失败整体回滚, DB 不留"assistant(tool_calls) 无配对
                # tool 消息"的半残状态(400 根治)。emit 事件在事务内无碍(非 DB)。
                # 2026-08-08: early_tool_msgs(权限超时/拒绝/dangerous/未知工具)
                # 也在此事务内 assistant 之后写入, 保证 DB id 顺序正确。
                async with self._conn.transaction():
                    # 先写 assistant(含 tool_calls + reasoning_content)
                    await self._context_manager.append_assistant_message(
                        self._conn,
                        turn=self._turn,
                        content=assistant_payload["content"],
                        tool_calls=assistant_payload["tool_calls"],
                        reasoning_content=assistant_payload["reasoning_content"],
                    )
                    for plan in plans:
                        tool_result = results_by_idx[plan["idx"]]
                        tool_name = plan["tool_name"]
                        tool_call_id = plan["tool_call_id"]

                        # A1(2026-10-27): 回填本次执行的结果指纹 —— 供下一次
                        # same_args 判定区分"参数同但每次有新产出"与"真无进展"。
                        self._record_tool_output(
                            plan.get("trace_key"), tool_result.output or ""
                        )

                        # V2 状态栏: 记录工具结果(失败计数供状态栏渲染)
                        self._status_bar.record_tool_result(
                            tool_name, error=tool_result.error
                        )

                        # 产出 tool_result event
                        await self._emit_event(
                            "tool_result",
                            payload={
                                "tool_call_id": tool_call_id,
                                "tool_name": tool_name,
                                "output": tool_result.output,
                                "error": tool_result.error,
                                # V1.2-6.3: 工具耗时(前端展示)
                                "duration_ms": (
                                    tool_result.metadata or {}
                                ).get("duration_ms"),
                            },
                        )

                        # B3 P0-2 + 阶段三批次1(B-12): 注入防护扫描 + 净化回灌
                        # (告警不阻断: 高危阻断原始内容回灌, 注入占位; 低危包裹不可信标记)
                        if self._injection_guard.is_enabled(self._cfg):
                            tool_output = tool_result.output or ""
                            source = "sandbox" if tool_name == "code_execution" else "mcp"
                            try:
                                truncated = self._injection_guard.truncate_tool_result(
                                    tool_output, source
                                )
                                sanitized, scan_result = (
                                    self._injection_guard.sanitize_external(
                                        truncated, tool_call_id, source
                                    )
                                )
                                for alert in scan_result.high_alerts:
                                    await self._emit_event(
                                        "injection_alert",
                                        payload={
                                            "pattern": alert.pattern,
                                            "call_id": alert.call_id,
                                            "risk": alert.risk,
                                            "source": alert.source,
                                            "snippet": alert.snippet,
                                        },
                                    )
                                tool_result.output = sanitized
                            except Exception:
                                self._logger.exception("injection_guard scan failed")

                        # 阶段三批次2(B-1): post_tool_use hook(additionalContext 注入)
                        if self._hook_runner is not None:
                            try:
                                post_decision = await self._hook_runner.dispatch(
                                    "post_tool_use",
                                    {"session_id": self._session_id,
                                     "turn": self._turn,
                                     "tool_name": tool_name,
                                     "tool_call_id": tool_call_id,
                                     "tool_result": tool_result.output,
                                     "tool_error": tool_result.error},
                                )
                                if post_decision.additional_context:
                                    await self._context_manager.append_system_message(
                                        self._conn,
                                        turn=self._turn,
                                        content=(
                                            f"[Hook Context]\n"
                                            f"{post_decision.additional_context}"
                                        ),
                                        zone="active",
                                    )
                            except Exception:
                                self._logger.exception(
                                    "post_tool_use hook failed (pass-through)"
                                )

                        # 持久化 tool message
                        # 2026-08-13 修复: 补传 error —— 此前超时/失败只写
                        # output(空), error 丢失, 用户与 LLM 都看不到报错原因
                        # ("子任务被取消未发现报错"的根因之一)。
                        await self._context_manager.append_tool_message(
                            self._conn,
                            turn=self._turn,
                            tool_call_id=tool_call_id,
                            content=tool_result.output,
                            name=tool_name,
                            error=tool_result.error,
                        )

                        # §4.15 [MVP]: search_knowledge 结果额外注入 Stable Zone
                        # (除本轮 tool message 外, 供后续轮次长期参考; 蓝图要求
                        # "工具返回的 KB 片段由 context_manager 注入 Stable Zone")
                        if (
                            tool_name == "search_knowledge"
                            and not tool_result.error
                            and tool_result.output
                        ):
                            try:
                                await self._context_manager.inject_kb_chunks(
                                    self._conn,
                                    turn=self._turn,
                                    content=tool_result.output,
                                )
                            except Exception:
                                # 注入失败不影响本轮对话
                                self._logger.exception(
                                    "inject_kb_chunks failed (turn=%s)", self._turn,
                                )

                    # Phase C 补充: 写入 early-exit tool 消息(权限超时/拒绝/
                    # dangerous/未知工具)。必须在 assistant 之后写入, 保证
                    # DB id 顺序 = assistant < tool, 避免 get_messages 排序后
                    # tool 出现在 assistant 之前导致上游 400 配对错误。
                    for em in early_tool_msgs:
                        await self._context_manager.append_tool_message(
                            self._conn,
                            turn=self._turn,
                            tool_call_id=em["tool_call_id"],
                            content=em["content"],
                            name=em["name"],
                            error=em.get("error"),
                        )

                # OBSERVING → 继续循环
                self._transition(ReactLoopState.OBSERVING)
            else:
                # 无 tool_calls → final response
                await self._context_manager.append_assistant_message(
                    self._conn, turn=self._turn, content=result.content,
                    reasoning_content=(
                        getattr(result, "reasoning_content", None) or None
                    ),
                )
                if not result.content and not (result.tool_calls or []):
                    # 2026-08-10 错误零静默: 模型返回空内容不再静默
                    await self._emit_error_msg(
                        "能力边界",
                        "模型返回了空内容(无文本也无工具调用)。请重试; "
                        "若持续出现可切换其他模型。",
                    )
                await self._emit_event(
                    "final",
                    payload={
                        "turn": self._turn,
                        "content": result.content,
                    },
                )
                # C-2(2026-08-15 大产物文件化引导, 设计文档 §3.3-C2):
                # 单条 assistant 消息超过阈值时注入提示 —— 长内容建议写入
                # 工作区文件(ws_write), 上下文保留路径引用(防 token 膨胀)。
                await self._maybe_guide_large_output(result.content)
                self._transition(ReactLoopState.IDLE)
                await self._save_checkpoint()
                await self._maybe_compress()
                await self._maybe_reflect(
                    user_message=user_message,
                    final_output=result.content or "",
                    had_error=False,
                )
                return

        # 用户选择停止(break 出口): 正常收尾, 不当作失败
        await self._emit_error_msg(
            "已停止",
            f"已执行 {self._iteration} 步, 按你的要求停止。"
            f"如需继续可回复'继续执行'。",
        )
        self._transition(ReactLoopState.IDLE)
        await self._save_checkpoint()
        await self._maybe_compress()
        return

    async def _ask_continue_or_stop(self) -> None:
        """迭代上限询问(2026-08-16 阶段2 反馈): 达到 max_iterations 时挂起。

        - emit iteration_limit_reached(前端弹"是否继续"确认)
        - 挂起等待用户决定(continue_iterations / stop_iteration)
        - 30s 超时默认继续(无人值守不静默中断; 仅扩展上限, 不放大权限)
        - 继续时扩展 _max_iterations(_ITERATION_CONTINUE_STEP)
        """
        await self._emit_event(
            "iteration_limit_reached",
            payload={
                "turn": self._turn,
                "used": self._iteration,
                "max": self._max_iterations,
            },
            persist=False,
        )
        self._limit_pending = True
        self._limit_stop = False
        self._limit_event.clear()
        try:
            await asyncio.wait_for(
                self._limit_event.wait(), timeout=self._limit_confirm_timeout
            )
        except asyncio.TimeoutError:
            self._logger.info(
                "iteration limit confirm timeout: default continue "
                "session=%s iter=%d", self._session_id, self._iteration,
            )
            self._limit_stop = False
        finally:
            self._limit_pending = False
        if not self._limit_stop:
            # 继续: 扩展上限(while 循环条件重新判断后进入下一轮)
            self._max_iterations += _ITERATION_CONTINUE_STEP

    def continue_iterations(self, extra: int | None = None) -> None:
        """用户选择继续: 扩展迭代上限并唤醒挂起的循环(WS continue_iteration)。"""
        self._limit_stop = False
        if extra is not None:
            self._max_iterations += int(extra)
        self._limit_event.set()

    def stop_iteration(self) -> None:
        """用户选择停止: 结束挂起的循环(WS stop_iteration)。"""
        self._limit_stop = True
        self._limit_event.set()

    async def _emit_delta(self, text: str) -> None:
        """delta 事件发射点(前端打字机渲染)。

        2026-09-30(A-1 事件风暴治理): 本方法不再直接作为 adapter 的
        `on_delta` —— 正文增量先经 `StreamCoalescer` 按 时间/长度 阈值合并,
        再以本方法作**块级**发射点落库 + 推送; 直接调用本方法则退化为
        单条 delta(测试/兼容路径, 行为与旧版一致)。
        """
        if not text:
            return
        await self._emit_event(
            "delta",
            payload={"turn": self._turn, "content": text},
        )

    async def _emit_confirmation_required(self, ev: dict) -> None:
        """权限确认请求回调(PermissionManager emit_fn)。

        将确认请求持久化(审计) + 实时推送 WS, 前端渲染确认卡片。
        """
        await self._emit_event(
            "tool_confirmation_required",
            payload={
                "confirmation_id": ev["confirmation_id"],
                "tool_name": ev["tool_name"],
                "args_summary": ev["args_summary"],
                "message": ev["message"],
            },
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Internal helpers
    # ──────────────────────────────────────────────────────────────────────────

    async def _save_checkpoint(self) -> None:
        """B3 P0-3: 每轮结束写入 checkpoint(蓝图 §2.14)。"""
        try:
            ctx_summary = {
                "frozen_zone_len": len(self._context_manager.frozen_zone.messages),
                "stable_zone_len": len(self._context_manager.stable_zone.messages),
                "active_zone_msg_count": len(self._context_manager.active_zone.messages),
                "active_zone_turn_range": [self._turn, self._turn],
            }
            await CheckpointManager.save_checkpoint(
                self._conn,
                session_id=self._session_id,
                turn=self._turn,
                ctx_summary=ctx_summary,
            )
        except Exception as e:
            self._logger.warning("checkpoint save failed: %s", e)

    async def _maybe_guide_large_output(self, content: str | None) -> None:
        """C-2(2026-08-15 大产物文件化引导, 设计文档 §3.3-C2)。

        单条 assistant 消息超过阈值(config context.compression.
        large_output_threshold_chars, 0=关闭)且会话有工作区时, 注入提示:
        长内容建议写入工作区文件(ws_write), 上下文保留路径引用 ——
        防 token 膨胀(调研"大中间产物文件化"结论落地)。

        提示写入 active zone 系统消息(下一轮模型可见), 不改变本轮 final。
        无 workspace / 阈值 0 / 内容未超 → 零行为变化。
        """
        try:
            if not content:
                return
            comp_cfg = (self._cfg or {}).get("context", {}).get("compression", {})
            threshold = int(comp_cfg.get("large_output_threshold_chars", 0) or 0)
            if threshold <= 0:
                return
            if len(content) < threshold:
                return
            if not self._workspace_label:
                return
            note = (
                f"[提示] 本次回复内容较长({len(content)} 字符, 超阈值 "
                f"{threshold})。为控制上下文占用, 若后续需要继续处理这份内容, "
                f"请用 ws_write 将内容写入工作区文件, 上下文只保留路径引用; "
                f"不要在对话中重复大段原文。"
            )
            await self._context_manager.append_system_message(
                self._conn,
                turn=self._turn,
                content=note,
                zone="active",
            )
            self._logger.info(
                "large output guidance injected: session=%s turn=%s chars=%d",
                self._session_id, self._turn, len(content),
            )
        except Exception:  # noqa: BLE001 - 引导失败不影响主流程
            self._logger.warning("large output guidance failed", exc_info=True)

    async def _maybe_merge_stable_zone(self) -> bool:
        """§3.10.3 [MVP]: 每 N 轮或 KB 片段超阈值时合并 Stable Zone。

        流程(蓝图 §3.10.3):
        1. 触发判断: turn % N == 0 或 kb_count > threshold(且存在 KB 片段)
        2. 调 compress_adapter 合并所有未压缩 stable 消息 → 单一知识摘要
        3. 旧 stable 消息标记 compressed(DB + 内存)
        4. 新 merged 消息 INSERT zone='stable' + 追加到 stable_zone
        5. 存档 version_snapshots(scope='stable_zone', version=f'turn-{turn}')

        无 compress_adapter 时跳过(无法摘要, 降级不报错)。

        Returns:
            True 表示执行了合并。
        """
        cm = self._context_manager
        kb_count = cm.kb_chunk_count()
        if kb_count <= 0:
            return False
        merge_cfg = self._cfg.get("context", {}).get("compression", {})
        merge_interval = int(merge_cfg.get("merge_interval_turns", 5))
        kb_threshold = int(merge_cfg.get("kb_chunks_merge_threshold", 20))
        if not Compressor.should_merge_stable(
            self._turn, kb_count, merge_interval, kb_threshold
        ):
            return False
        stable_msgs = [
            m for m in cm.stable_zone.messages if not m.get("compressed")
        ]
        if not stable_msgs:
            return False
        if self._compress_adapter is None:
            return False
        try:
            prompt = Compressor.build_merge_prompt(stable_msgs)
            result = await self._compress_adapter.chat(
                [{"role": "user", "content": prompt}], tools=[]
            )
            merged_text = (result.content or "").strip()
            if not merged_text:
                return False
            if not merged_text.startswith("[Merged KB Context]"):
                merged_text = f"[Merged KB Context]\n{merged_text}"
            # 1. 存档 version_snapshots(scope='stable_zone', 蓝图 §3.10.3)
            try:
                await self._conn.execute(
                    """
                    INSERT INTO version_snapshots (scope, version, payload)
                    VALUES ('stable_zone', $1, $2::jsonb)
                    ON CONFLICT (scope, version) DO UPDATE
                    SET payload = EXCLUDED.payload, created_at = now()
                    """,
                    f"turn-{self._turn}",
                    json.dumps(
                        {
                            "messages": [
                                {"role": m.get("role"), "content": m.get("content")}
                                for m in stable_msgs
                            ]
                        },
                        ensure_ascii=False,
                    ),
                )
            except Exception:
                # 存档失败不影响合并主流程
                self._logger.warning("stable_zone snapshot save failed")
            # 2. 旧 stable 消息标记 compressed(DB + 内存)
            msg_ids = [
                m.get("msg_id") for m in stable_msgs if m.get("msg_id")
            ]
            if msg_ids:
                await self._conn.execute(
                    "UPDATE messages SET compressed=TRUE "
                    "WHERE id = ANY($1::bigint[])",
                    msg_ids,
                )
            for m in stable_msgs:
                m["compressed"] = True
            # 3. 新 merged 消息 INSERT + 内存追加
            merged_id = await self._conn.fetchval(
                """
                INSERT INTO messages (session_id, turn, role, content, zone)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id
                """,
                self._session_id,
                self._turn,
                "user",
                merged_text,
                "stable",
            )
            cm.stable_zone.messages.append(
                {
                    "role": "user",
                    "content": merged_text,
                    "turn": self._turn,
                    "msg_id": merged_id,
                    "zone": "stable",
                }
            )
            self._logger.info(
                "stable zone merged: %d msgs → 1 summary (turn=%s)",
                len(stable_msgs), self._turn,
            )
            return True
        except Exception as e:
            self._logger.warning("stable zone merge failed: %s", e)
            return False

    async def _maybe_compress(self) -> None:
        """V2 上下文工程: 每轮结束后检查并执行上下文压缩(蓝图 §3.9)。

        触发条件(AI-Agents-in-Depth §2.7.4): 轮次 > 10 或 token 超
        context_window 的 80%(接近阈值时批量压缩, 不每轮都压, 避免频繁
        破坏 KV Cache)。

        执行: 滑动窗口标记旧轮次 compressed=True; 有 compress_adapter 时
        对压缩掉的消息生成摘要(摘要进 API); 更新内存 + DB; emit compress 事件。

        熔断器(§2.7.4 第 5 层): 连续失败 3 次禁用本会话压缩, 避免在反复
        失败的会话上持续烧钱。
        """
        if self._compress_disabled:
            return
        try:
            # 阶段三批次2(B-1): pre_compact hook(压缩前关键信息 flush)
            if self._hook_runner is not None:
                try:
                    compact_decision = await self._hook_runner.dispatch(
                        "pre_compact",
                        {"session_id": self._session_id, "turn": self._turn},
                    )
                    if compact_decision.additional_context:
                        await self._context_manager.append_system_message(
                            self._conn,
                            turn=self._turn,
                            content=(
                                f"[Hook Context]\n"
                                f"{compact_decision.additional_context}"
                            ),
                            zone="active",
                        )
                except Exception:
                    self._logger.exception("pre_compact hook failed (pass-through)")
            # §3.10.3 [MVP]: Stable Zone 合并(先于 active 压缩, 防止
            # Agentic RAG 多轮检索导致 Stable Zone 膨胀)
            await self._maybe_merge_stable_zone()
            cfg = self._cfg.get("context", {}).get("compression", {})
            if not cfg.get("enabled", True):
                return
            cfg_window = cfg.get("context_window", 8000)
            # 方向二: 触发线 = min(provider 模型能力, 配置值) × 0.8;
            # provider 未配置 context_window 时直接用配置值
            context_window = (
                min(self._context_window, cfg_window)
                if self._context_window is not None
                else cfg_window
            )
            messages = await self._context_manager.build_messages()
            active_turns = self._turn
            # B-1(2026-08-15 多信号触发, 设计文档 §3.2-B1):
            # - task_phase / model_suggested 信号默认关闭(config 可开)
            # - 触发优先级: token_limit > model_suggested > task_phase > turn_limit
            # - keep_ratio(B-2): 保留最近 ~10% token 原始消息
            cfg_keep_ratio = float(cfg.get("keep_ratio", 0.1))
            # model_suggested 信号 = config 开启 AND 本轮模型调用过 compress_now
            model_suggested = bool(cfg.get("model_suggested", False)) and (
                self._compress_now_requested
            )
            trigger = self._compressor.maybe_compress(
                messages,
                active_turns=active_turns,
                context_window=context_window,
                compress_adapter=self._compress_adapter,
                task_phase=bool(cfg.get("task_phase", False)),
                model_suggested=model_suggested,
                keep_ratio=cfg_keep_ratio,
            )
            if not trigger:
                return
            # 触发 → 执行压缩(滑动窗口 + 可选摘要)。
            # C-1(架构修订 P1-7): 压缩只作用于 active zone —— Frozen/Stable
            # (system prompt/记忆/KB) 永不参与压缩, 防止被误标 compressed
            # 过滤出 API 上下文。_apply_compression 按 msg_id 回写也只命中
            # active zone 消息。
            meta_msgs = list(self._context_manager.active_zone.messages)
            result = await self._compressor.execute(
                meta_msgs,
                keep_turns=int(cfg.get("keep_turns", 6)),
                keep_ratio=cfg_keep_ratio,
                compress_adapter=self._compress_adapter,
                # C-3(2026-08-15 压缩转存联动): 会话工作区非空时事实型
                # 消息转存 {workspace}/archive/ 文件, 摘要保留路径引用;
                # 无 workspace → 维持内联截断(零回归)。
                workspace=self._workspace_label,
            )
            if not result["compressed_msgs"]:
                return
            await self._apply_compression(result)
            # 摘要失败(已降级滑动窗口) → 熔断计数; 成功则清零
            if result.get("summary_error"):
                self._compress_failures += 1
                if self._compress_failures >= 3:
                    self._compress_disabled = True
                    self._logger.warning(
                        "compression disabled for session %s after %d failures",
                        self._session_id,
                        self._compress_failures,
                    )
            else:
                self._compress_failures = 0
            # B-1(2026-08-15): trigger 直接来自 maybe_compress 返回值
            # (token_limit/model_suggested/task_phase/turn_limit 枚举)。
            await self._compressor._emit_compress_event(
                self._conn,
                session_id=self._session_id,
                turn=self._turn,
                trigger=trigger,
                compressed_msgs=result["compressed_msgs"],
                summary=result.get("summary"),
            )
            self._logger.info(
                "context compressed: %d msgs (trigger=%s, summary=%s)",
                len(result["compressed_msgs"]),
                trigger,
                bool(result["summary"]),
            )
        except Exception as e:
            self._compress_failures += 1
            if self._compress_failures >= 3:
                self._compress_disabled = True
                self._logger.warning(
                    "compression disabled for session %s after %d failures",
                    self._session_id,
                    self._compress_failures,
                )
            self._logger.warning("compression failed: %s", e)

    async def _maybe_reflect(
        self,
        user_message: str,
        final_output: str,
        had_error: bool,
    ) -> None:
        """Phase 1(2026-08-11): 任务完成后触发反思(对应 EvoSkill Proposer)。

        条件: reflection_engine 与 evolution_repo 均已注入, 且会话有场景
        (locked_skill_name 非空 —— 无场景归属的经验不沉淀)。反思异常仅
        告警不中断对话(经验沉淀为旁路能力)。
        """
        if self._reflection_engine is None or self._evolution_repo is None:
            return
        try:
            scope = await self._conn.fetchval(
                "SELECT locked_skill_name FROM sessions WHERE id = $1",
                self._session_id,
            )
        except Exception as e:
            self._logger.warning("reflection_scope_query_failed: %s", e)
            return
        if not scope:
            return
        try:
            result = await self._reflection_engine.reflect(
                scope=scope,
                user_message=user_message,
                react_events=self._turn_events,
                final_output=final_output,
                had_error=had_error,
            )
            if result is not None:
                # 2026-12-15 M4(spec §2): 三条硬门决策后写库；门失败只留痕不阻断对话
                await self._persist_gated_lesson(result)
        except Exception as e:
            self._logger.warning("reflection_persist_failed scope=%s error=%s", scope, e)

    def _get_gate_pipeline(self):
        """M4(2026-12-15): 懒构造三条硬门管线（每 ReactLoop 实例一个）。"""
        pipe = getattr(self, "_gate_pipeline", None)
        if pipe is None:
            from private_agent.core.capability_registry import CapabilityRegistry
            from private_agent.skills.gate_pipeline import GatePipeline

            pipe = GatePipeline(
                registry=CapabilityRegistry(self._cfg),
                cfg=self._cfg,
            )
            self._gate_pipeline = pipe
        return pipe

    async def _persist_gated_lesson(self, result: Any) -> None:
        """M4(2026-12-15): 三条硬门决策后写库（spec §2 / §2.5）。

        - drop → `gate_rejected` 事件留痕（不写 skill_lessons）
        - merge → `apply_merge`（sample_count++ / procedure 取更详细者）
        - add / divergence → `EvolutionRepo.add`（带 family/procedure/vec 等）
        """
        from private_agent.skills.evolution_repo import SkillLesson
        from private_agent.skills.gate_pipeline import LessonDraft
        from private_agent.skills.gates import apply_merge
        from private_agent.skills.importance import compute_importance

        pipeline = self._get_gate_pipeline()
        draft = LessonDraft(
            task_summary=result.task_summary,
            lesson_content=result.lesson_content,
            lesson_type=result.lesson_type,
            scene=result.scope,
            family=None,
            procedure=result.procedure,
            counterfactual=result.counterfactual,
            tool_refs=result.tool_chain,
            tool_calls=[],
        )
        decision = await pipeline.check(draft, conn=self._conn)

        if decision.action == "drop":
            await self._emit_event(
                "gate_rejected",
                payload={
                    "gate": decision.failed_gate,
                    "reason": decision.code,
                    "family": decision.family or "",
                    "task_summary": (result.task_summary or "")[:200],
                    "session_id": self._session_id,
                    "turn": self._turn,
                },
            )
            return

        if decision.action == "merge":
            await apply_merge(
                self._conn, target_id=decision.target_id,
                new_procedure=decision.procedure)
            return

        await self._evolution_repo.add(SkillLesson(
            scope=result.scope,
            lesson_category=result.lesson_category,
            task_summary=result.task_summary,
            lesson_type=result.lesson_type,
            lesson_content=result.lesson_content,
            tool_chain=result.tool_chain,
            source_session_id=self._session_id,
            # 2026-12-15 M6(spec §3): importance 用派生公式（模型不再自评）
            importance=compute_importance(lesson_type=result.lesson_type),
            family=decision.family,
            tool_fingerprint=decision.fingerprint,
            procedure=list(decision.procedure),
            counterfactual=decision.counterfactual,
            input_kind=decision.input_kind,
            output_kind=decision.output_kind,
            vec=list(decision.vec) if decision.vec else None,
            vec_model=decision.vec_model or None,
            divergence_of=(decision.target_id
                           if decision.action == "divergence" else None),
        ))

    async def _collect_failure(
        self,
        failure_type: FailureType,
        failure_detail: str,
        user_message: str,
        final_output: str = "",
    ) -> None:
        """Phase 3(2026-08-11): 在线失败案例采集(对应 EvoSkill Executor Agent)。

        条件: failure_collector 已注入。scope 从 sessions.locked_skill_name
        读取(与 _maybe_reflect 同模式)。采集失败/异常仅告警不中断对话
        (失败案例收集为旁路能力, 不影响主对话流程)。
        """
        if self._failure_collector is None:
            return
        try:
            scope = await self._conn.fetchval(
                "SELECT locked_skill_name FROM sessions WHERE id = $1",
                self._session_id,
            )
        except Exception as e:  # noqa: BLE001
            self._logger.warning("failure_scope_query_failed: %s", e)
            return
        try:
            await self._failure_collector.collect(
                session_id=self._session_id,
                scope=scope,
                user_message=user_message,
                failure_type=failure_type,
                failure_detail=failure_detail,
                react_events=self._turn_events,
                final_output=final_output,
            )
        except Exception as e:  # noqa: BLE001
            self._logger.warning("failure_collect_failed: %s", e)

    async def _apply_compression(self, result: dict) -> None:
        """把压缩结果落库 + 更新内存 active_zone。

        - 被压缩消息: UPDATE messages SET compressed=true + 内存标记
          (原文保留, 仅不进 API, 未来可恢复)
        - 被压缩消息归档到 messages_archive(§3.10 [MVP] 压缩存档:
          soft delete + 归档, ttl_cleanup 按 90 天清理)
        - 摘要消息(如有): INSERT zone='active' + compressed_from JSONB,
          插入 active_zone 头部(压缩后仍进 API, 信息密度更高)
        """
        cm = self._context_manager
        compressed_msgs = result["compressed_msgs"]
        msg_ids = [
            m.get("msg_id") for m in compressed_msgs if m.get("msg_id")
        ]
        if msg_ids:
            await self._conn.execute(
                "UPDATE messages SET compressed=TRUE WHERE id = ANY($1::bigint[])",
                msg_ids,
            )
            # §3.10 [MVP] 压缩存档: 原文归档到 messages_archive
            await self._archive_compressed(compressed_msgs)
        # 内存: 按 msg_id 标记 active_zone 原消息(_sliding_window 返回的是
        # 浅拷贝, 直接标记副本无效, 必须回写原对象)
        compressed_ids = set(msg_ids)
        for m in cm.active_zone.messages:
            if m.get("msg_id") in compressed_ids:
                m["compressed"] = True
        # 摘要消息落库 + 内存插入 active 头部
        summary = result["summary"]
        if summary is not None:
            compressed_from = [
                m.get("msg_id") for m in compressed_msgs if m.get("msg_id")
            ]
            summary_id = await self._conn.fetchval(
                """
                INSERT INTO messages
                    (session_id, turn, role, content, compressed_from, zone)
                VALUES ($1, $2, $3, $4, $5::jsonb, $6)
                RETURNING id
                """,
                self._session_id,
                self._turn,
                summary.get("role", "assistant"),
                summary.get("content", ""),
                json.dumps(compressed_from, ensure_ascii=False),
                "active",
            )
            summary["msg_id"] = summary_id
            summary["turn"] = self._turn
            cm.active_zone.messages.insert(0, summary)
        # 0.5.1(2026-08-10 事实型压缩保护): 事实快照同样落库 + 插入 active
        # 头部(原文保留, 不摘要化 —— 数字/表格/路径/代码不丢)。
        factual = result.get("factual_snapshot")
        if factual is not None:
            f_compressed_from = [
                m.get("msg_id") for m in compressed_msgs if m.get("msg_id")
            ]
            factual_id = await self._conn.fetchval(
                """
                INSERT INTO messages
                    (session_id, turn, role, content, compressed_from, zone)
                VALUES ($1, $2, $3, $4, $5::jsonb, $6)
                RETURNING id
                """,
                self._session_id,
                self._turn,
                factual.get("role", "user"),
                factual.get("content", ""),
                json.dumps(f_compressed_from, ensure_ascii=False),
                "active",
            )
            factual["msg_id"] = factual_id
            factual["turn"] = self._turn
            cm.active_zone.messages.insert(0, factual)

    async def _archive_compressed(self, compressed_msgs: list[dict]) -> None:
        """§3.10 [MVP] 压缩存档: 被压缩消息原文写入 messages_archive。

        表结构(蓝图 §9.14): original_msg_id/session_id/turn/role/content/
        reasoning_content/tool_calls/zone。ttl_cleanup 按 90 天清理。
        单条 INSERT(压缩消息数有限, 无需批量优化)。
        """
        for m in compressed_msgs:
            msg_id = m.get("msg_id")
            if not msg_id:
                continue
            tool_calls_json = None
            if m.get("tool_calls"):
                tool_calls_json = json.dumps(
                    m["tool_calls"], ensure_ascii=False
                )
            try:
                await self._conn.execute(
                    """
                    INSERT INTO messages_archive
                        (original_msg_id, session_id, turn, role, content,
                         reasoning_content, tool_calls, zone)
                    VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8)
                    """,
                    msg_id,
                    self._session_id,
                    m.get("turn") or self._turn,
                    m.get("role", "assistant"),
                    m.get("content") or "",
                    m.get("reasoning_content"),
                    tool_calls_json,
                    m.get("zone", "active"),
                )
            except Exception:
                # 归档失败不影响压缩主流程(压缩已标记 compressed)
                self._logger.warning(
                    "archive compressed msg %s failed", msg_id,
                )

    @staticmethod
    def _trace_key(tool_name: str, args: dict) -> str:
        """工具调用指纹 `name:sha1(完整参数)`。

        2026-10-27(A1): 原实现 `json.dumps(args)[:200]` 只取前 200 字符 ——
        参数有共同样板前缀时(如 code_execution 每次都是同一段 import/header,
        差异在后面的 URL 与正则), 截断后指纹完全相同 → 换参数重试被误判成
        "同参死循环"。改为完整参数 sha1, 不截断。

        Phase A 与 _detect_tool_loop 共用本函数, 保证 trace 与结果回填的
        键严格一致(同一 args 得到同一 key)。
        """
        try:
            raw = json.dumps(args, sort_keys=True, ensure_ascii=False)
        except Exception:  # noqa: BLE001 - 不可序列化的参数退化为无指纹
            return f"{tool_name}:"
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()
        return f"{tool_name}:{digest}"

    def _record_tool_output(self, trace_key: str | None, output: str) -> None:
        """回填一次工具执行的输出指纹(A1 结果维度, 供 same_args 判定)。

        只保留最近 3 次, 防止同一 trace_key 长期占用内存。
        """
        if not trace_key:
            return
        digest = hashlib.sha1((output or "").encode("utf-8")).hexdigest()
        bucket = self._recent_results.setdefault(trace_key, [])
        bucket.append(digest)
        if len(bucket) > 3:
            del bucket[0]

    def _detect_tool_loop(
        self, tool_name: str, args: dict, trace_key: str | None = None
    ) -> str | None:
        """Doom Loop 检测(opencode 借鉴): 识别工具调用死循环模式。

        记录调用到本轮 trace 后, 检查两种循环模式:
        - same_args: 同一工具 + 同一参数指纹连续出现 ≥ threshold 次,
          **且**最近两次执行结果没有差异(真死循环的双重特征)
        - same_tool: 最近 N 次调用中同一工具占比过高且无其他工具穿插
          (单工具轰炸, 如反复 web_search 同一查询)

        Args:
            tool_name: 工具名。
            args: 工具参数 dict。
            trace_key: 预先算好的指纹(Phase A 传入, 与结果回填对齐);
                缺省时内部按 _trace_key 现算。

        Returns:
            循环类型("same_args"/"same_tool")或 None(无循环)。
        """
        trace_key = trace_key or self._trace_key(tool_name, args)
        self._tool_call_trace.append(trace_key)

        # 模式 1: 同参数重复
        recent = self._tool_call_trace[-self._loop_same_args_threshold:]
        if (
            len(recent) >= self._loop_same_args_threshold
            and len(set(recent)) == 1
        ):
            # A1 结果维度: 参数确已相同, 但若最近两次结果不同 → 说明每次
            # 调用仍有新产出(如实时行情/时间戳), 不算无进展的死循环。
            seen = self._recent_results.get(trace_key, [])
            if len(seen) >= 2 and seen[-1] != seen[-2]:
                pass  # 有进展, 不判 same_args
            else:
                return "same_args"
        # 模式 2: 同工具高频(最近 8 次中 ≥ threshold 次)且参数种类少
        # 0.5.1(2026-08-10 蒋先生反馈"批量记忆被判死循环"): 原实现只看
        # 工具名不看参数 —— 批量记忆多只股票(同工具不同参数)被误判。
        # 加"参数种类 < 3"条件: 参数各异的高频调用视为合法的批量/遍历操作,
        # 参数高度重复才判死循环(真正无进展)。
        window = self._tool_call_trace[-8:]
        if len(window) >= self._loop_same_tool_threshold:
            tool_names = [k.split(":")[0] for k in window]
            if tool_names.count(tool_name) >= self._loop_same_tool_threshold:
                same_tool_keys = [
                    k.split(":", 1)[1] for k in window
                    if k.split(":")[0] == tool_name
                ]
                if len(set(same_tool_keys)) < 3:
                    return "same_tool"
        return None

    def _loop_note_message(self, loop_type: str, tool_name: str) -> str:
        """构造循环提示消息(注入模型上下文, 引导收敛而非硬终止)。

        2026-10-27(A2): 原文案断言"你在用**完全相同的参数**重试" —— 与
        10-27 会话的事实不符(参数已变, 只是效果相同), 模型据此无法纠正。
        改为区分两种情形并给出可执行动作。
        """
        if loop_type == "same_args":
            return (
                "[System Note] 检测到你用相同的参数反复调用工具 "
                f"{tool_name}，且返回结果没有变化——这看起来是死循环。\n"
                "请立即停止重试，并按情况改变策略：\n"
                "1) 若你其实换过参数/换过写法但效果仍相同（例如换了 URL、"
                "换了关键词，返回的却是同一批内容），说明**该工具/该数据源"
                "当前不可用**，请改用其他工具或数据源；\n"
                "2) 若确实需要同一参数，说明这条路径已走不通，请直接基于"
                "已有信息作答，并明确说明数据缺口。"
            )
        return (
            "[System Note] 检测到你连续多次调用工具 "
            f"{tool_name} 且没有进展——这看起来是一个死循环。请停止该模式, "
            "要么换一种方法继续, 要么直接给出最终回答。"
        )

    def _loop_switch_note(self, tool_name: str) -> str:
        """A3: force_stop 前的最后机会 —— 强指令, 必须换工具或直接作答。"""
        return (
            "[System Note] 最后一次机会：本轮已连续多次检测到循环，"
            "下一次再触发将直接终止本轮执行（当前进度会白费）。\n"
            "你现在必须二选一，不要再调用 "
            f"{tool_name}：\n"
            "① 换用一个与它不同的工具/数据源继续推进；或\n"
            "② 停止调用工具，直接基于已获得的信息作答，并说明哪些数据没拿到。"
        )

    async def _rollback_last_tool_round(self) -> bool:
        """回退最近一轮工具调用(保险箱): 删除最后一个 assistant(tool_calls)
        及其后续 tool 消息, 让模型下一迭代不带这轮数据重新决策。

        内存与 DB 同步清理(否则下一迭代 build_messages 从 DB 恢复又回来)。

        Returns:
            True 表示回退成功(有可回退的轮次)。
        """
        try:
            az = self._context_manager.active_zone.messages
            # 从后往前找最后一个 assistant 且带 tool_calls
            last_idx = -1
            for i in range(len(az) - 1, -1, -1):
                m = az[i]
                if m.get("role") == "assistant" and m.get("tool_calls"):
                    last_idx = i
                    break
            if last_idx < 0:
                return False
            # 收集该 assistant 及之后的消息(tool_calls id 用于匹配 tool 消息)
            removed = az[last_idx:]
            ids_to_del: list[int] = []
            for m in removed:
                mid = m.get("msg_id")
                if mid is not None:
                    ids_to_del.append(int(mid))
            # 清理内存
            del az[last_idx:]
            # 清理 DB(该轮 assistant + tool 消息删除)
            if ids_to_del and self._conn is not None:
                await self._conn.execute(
                    "DELETE FROM messages WHERE id = ANY($1::int[])",
                    ids_to_del,
                )
            self._logger.info(
                "rolled back tool round: removed %d messages (session=%s)",
                len(removed), self._session_id,
            )
            return True
        except Exception:  # noqa: BLE001
            self._logger.exception("rollback tool round failed")
            return False

    def _trim_tool_results(self, messages: list[dict]) -> list[dict]:
        """0.5.1(P2-A): 超长工具结果 API 侧摘要化, 治上下文膨胀。

        规则:
        - 仅处理 role=tool 消息; content 超 _TRIM_TOOL_CHARS(12000) 截断:
          保留前 1500 + 后 800, 中段标注"已截断(完整见会话记录)"。
        - 事实型内容(表格/数字密集/路径/代码)不截断 —— 复用
          compressor.Compressor._is_factual, 避免丢失数据。
        - DB 原文保留(仅内存态修改, 不写库), 可追溯。

        Args:
            messages: build_messages 输出的消息列表(内存态)。

        Returns:
            截断后的消息列表(未修改原列表结构)。
        """
        try:
            from private_agent.core.compressor import Compressor

            is_factual = Compressor._is_factual
        except Exception:  # noqa: BLE001
            is_factual = lambda _c: False  # noqa: E731
        limit = 12000
        head = 1500
        tail = 800
        out: list[dict] = []
        for msg in messages:
            if msg.get("role") == "tool":
                content = msg.get("content")
                if isinstance(content, str) and len(content) > limit:
                    if not is_factual(content):
                        msg = {
                            **msg,
                            "content": (
                                content[:head]
                                + f"\n…[工具结果过长({len(content)} 字符), "
                                f"中段已截断, 完整内容见会话记录]\n"
                                + content[-tail:]
                            ),
                        }
            out.append(msg)
        return out

    def _repair_tool_pairing(self, messages: list[dict]) -> list[dict]:
        """修复 tool_calls 配对完整性(只读, 返回新列表)。

        双向修复:
        1. 正向: assistant 带 tool_calls 但缺少对应 role=tool 响应 →
           补占位 tool 消息(防 "tool_calls must be followed by tool messages")
        2. 反向: role=tool 消息缺少**前置** assistant.tool_calls →
           移除孤儿 tool 消息(防 "tool must be a response to preceding
           message with tool_calls")。根因场景: Phase A 时序 bug(已修复) /
           上下文压缩打破配对 / DB 恢复残留。

        注意: 反向检查只看**已遍历过的** assistant 消息(seen_call_ids),
        不看后续 assistant —— 否则 tool 先于 assistant 落库的时序 bug
        无法被检测(tool_call_id 存在于后面的 assistant 中但不是"前置")。

        Args:
            messages: build_messages 输出(可能是内部引用, 不改原列表)。

        Returns:
            修复后的消息列表(新列表, 原列表不变)。
        """
        pending_ids: list[str] = []
        seen_call_ids: set[str] = set()  # 到目前为止出现过的 assistant tool_call ID
        fixed: list[dict] = []
        for msg in messages:
            role = msg.get("role")
            # 反向修复: 孤儿 tool 消息(tool_call_id 不在已见 assistant 中)
            if role == "tool" and msg.get("tool_call_id"):
                if msg["tool_call_id"] not in seen_call_ids:
                    self._logger.warning(
                        "repair_tool_pairing: dropping orphan tool message "
                        "(tool_call_id=%s has no preceding assistant "
                        "tool_calls)",
                        msg["tool_call_id"],
                    )
                    continue
            fixed.append(msg)
            if role == "assistant":
                for tc in msg.get("tool_calls") or []:
                    cid = tc.get("id") if isinstance(tc, dict) else None
                    if cid:
                        pending_ids.append(cid)
                        seen_call_ids.add(cid)
            elif role == "tool" and msg.get("tool_call_id"):
                if msg["tool_call_id"] in pending_ids:
                    pending_ids.remove(msg["tool_call_id"])
        # 残留未配对的 tool_call_id → 补占位 tool 消息
        for cid in pending_ids:
            fixed.append(
                {
                    "role": "tool",
                    "tool_call_id": cid,
                    "content": "(工具结果缺失, 已忽略该调用)",
                }
            )
        return fixed

    def _find_tool(self, name: str) -> ToolDef | None:
        """按名查找工具定义。

        Args:
            name: 工具名称。

        Returns:
            匹配的 ToolDef,未找到时返回 None。
        """
        # 流畅度优化(方向一): 记录实际调用 → 下次评分加权。
        # 遍历全池(安全网): 即使未被本轮注入, 模型明确请求时仍可执行
        for td in self._tools:
            if td.name == name:
                self._tool_selector.record_usage(name)
                return td
        return None

    async def _apply_assembly(self, action: str, server_ids: list[str]) -> str:
        """装配/移除 MCP server 工具到会话工具池(2026-08-23 skill_binding
        语义重构 §2.2-B)。

        assemble: 按需装配 server 工具并入 self._tools(去重), 后续每轮自动进
            ToolSelector.select(对齐 opencode 每 turn resolve 语义)。
        remove: 移除 self._tools 中对应 mcp__{sid}__* 前缀工具。
        """
        from private_agent.tools.mcp_tools import get_mcp_manager

        attached = set(self._attached_servers)
        if action == "assemble":
            tools, missing = await get_mcp_manager().load_tools_by_server(
                self._cfg, server_ids
            )
            existing = {t.name for t in self._tools}
            added = [t for t in tools if t.name not in existing]
            if added:
                self._tools = [*self._tools, *added]
            attached.update(server_ids)
            self._attached_servers = attached
            msg = f"已装配 {len(added)} 个工具(共发现 {len(tools)})"
            if missing:
                msg += f"; 未命中/禁用: {missing}"
            return msg
        if action == "remove":
            before = len(self._tools)
            self._tools = [
                t
                for t in self._tools
                if not any(
                    t.name.startswith(f"mcp__{sid}__") for sid in server_ids
                )
            ]
            removed = before - len(self._tools)
            attached.difference_update(server_ids)
            self._attached_servers = attached
            return f"已移除 {removed} 个工具"
        return f"未知 action: {action}"

    def _to_schema(self, td: ToolDef) -> dict:
        """生成工具 OpenAI schema(A-1: 应用场景级描述覆盖)。

        命中 harness.tool_descriptions 的工具用覆盖描述替换默认 description;
        未命中 → 与 td.to_openai_schema() 完全一致(零回归)。
        """
        schema = td.to_openai_schema()
        override = self._tool_desc_overrides.get(td.name)
        if override:
            fn = schema["function"]
            fn["description"] = override
        return schema