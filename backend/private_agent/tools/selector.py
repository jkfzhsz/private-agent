"""动态工具选择器 —— 对话流畅度优化(方向一, 蓝图 §2.4 延伸)。

背景: 此前每轮把全部工具(内置 + 231 MCP)全量注入模型请求, 工具 schema
占用 20k-35k token/轮, 拖慢首 token 延迟。本选择器每轮从工具池
动态挑选 top-N 相关工具注入, 执行侧(_find_tool)仍遍历全池作安全网。

设计:
- 确定性评分(同输入同输出, 测试友好): 关键词重叠 + 历史使用衰减 + 锚点
- 每轮 turn 开始时求值一次, 迭代间固定(KV Cache 前缀友好)
- 池内工具 ≤ min_pool_size 时全量注入(小池无需裁剪)

2026-11-01 修复(锚点瘦身评估第二版, docs/assess-2026-11-01-anchor-slimming.md):

缺陷 A —— 评分器对中文用户失效。`_tokenize` 只做「英文小写词 + 中文 2-gram」,
  而 MCP 工具描述实测**全为英文**(mempalace 45 个含中文的 = 0 个)。中文提问
  与英文描述 token 重叠恒为 0 → kw_score 恒 0, 排序退化为「按描述长度」:
  实测与「描述字符数降序」前 10 名完全一致, 放它们去竞争会选中最没用的工具
  (event_list/event_wait/mine/mesh_peers), 而 mempalace_search/get_drawer/
  kg_query 全部落选。→ 新增 `keyword_aliases` 跨语言别名表(见下)。

缺陷 B —— usage_score 生产中恒 0。ToolSelector 在 ReactLoop.__init__ 创建,
  而 ReactLoop 每条用户消息新建一次(main.py), record_usage 发生在执行期、
  select 发生在轮次开始 → 打分时 _usage 永远是空 Counter。
  → _usage 提升为会话级(按 session_id 共享), 跨轮累积真正生效。
"""

from __future__ import annotations

import fnmatch
import re
from collections import Counter, OrderedDict

from private_agent.tools.defs import ToolDef

# 会话级使用计数缓存(缺陷 B 修复): session_id → Counter。
# 进程内内存态, 有界 LRU(避免长跑进程无限增长); 会话结束不显式清理,
# 由容量上限自然淘汰 —— 计数只影响评分权重, 丢失无正确性风险。
_SESSION_USAGE: OrderedDict[str, Counter[str]] = OrderedDict()
_SESSION_USAGE_MAX = 256

# 别名命中权重: 点名(精确工具名)全权重, 通配(整族)次权重。
# 目的: 让「记忆/行情」这类整族语义先把该族抬到其他 server 之上,
# 再让族内精确命中的工具继续胜出 —— 否则整族齐平又会退化成按描述长度排。
_ALIAS_EXACT_SCORE = 1.0
_ALIAS_PATTERN_SCORE = 0.6


def _session_usage(session_id: object) -> Counter[str]:
    """取(或创建)指定会话的使用计数(有界 LRU)。"""
    key = str(session_id)
    cnt = _SESSION_USAGE.get(key)
    if cnt is None:
        cnt = Counter()
        _SESSION_USAGE[key] = cnt
        while len(_SESSION_USAGE) > _SESSION_USAGE_MAX:
            _SESSION_USAGE.popitem(last=False)
    else:
        _SESSION_USAGE.move_to_end(key)
    return cnt


def clear_session_usage(session_id: object | None = None) -> None:
    """清空会话使用计数(测试/运维用; session_id=None 清全部)。"""
    if session_id is None:
        _SESSION_USAGE.clear()
    else:
        _SESSION_USAGE.pop(str(session_id), None)


def _tokenize(text: str) -> set[str]:
    """粗分词: 英文小写单词 + 中文 2-gram。用于关键词重叠打分。"""
    tokens: set[str] = set()
    for w in re.findall(r"[a-z][a-z0-9_]{1,}", text.lower()):
        tokens.add(w)
    # 中文 2-gram(避免逐字噪声)
    cjk = re.findall(r"[\u4e00-\u9fff]+", text)
    for seg in cjk:
        for i in range(len(seg) - 1):
            tokens.add(seg[i : i + 2])
    return tokens


class ToolSelector:
    """每轮从工具池挑选 top-N 注入模型请求。"""

    def __init__(self, cfg: dict | None = None, session_id: object | None = None):
        sel = (cfg or {}).get("tools", {}).get("tool_selection", {}) or {}
        self.enabled = bool(sel.get("enabled", True))
        self.top_n = max(1, int(sel.get("top_n", 15)))
        self.min_pool_size = max(1, int(sel.get("min_pool_size", 8)))
        always = sel.get("always_include", [])
        self.always_include = {str(a) for a in always} if always else set()
        # 2026-11-01(缺陷 A): 跨语言别名表 {工具名或 fnmatch 通配: [关键词]}。
        # 中文提问命中别名即得分, 不再依赖「中文 token 命中英文描述」。
        aliases = sel.get("keyword_aliases", {}) or {}
        self._aliases: dict[str, tuple[str, ...]] = {}
        if isinstance(aliases, dict):
            for pat, kws in aliases.items():
                if isinstance(kws, str):
                    kws = [kws]
                clean = tuple(
                    str(k).strip().lower() for k in (kws or []) if str(k).strip()
                )
                if clean:
                    self._aliases[str(pat)] = clean
        # 会话内历史使用计数(评分权重: 用过的工具倾向保留, 衰减避免僵化)。
        # 2026-11-01(缺陷 B): 有 session_id 时用会话级共享计数, 跨轮真正累积;
        # 无 session_id(测试/兼容路径)退回实例级 —— 与旧行为一致, 零回归。
        self._usage: Counter[str] = (
            _session_usage(session_id)
            if session_id is not None
            else Counter()
        )

    def record_usage(self, tool_name: str) -> None:
        """记录工具被实际调用(评分加权)。"""
        self._usage[tool_name] += 1

    def _alias_score(self, name: str, msg_lower: str) -> float:
        """跨语言别名命中分(0 / 族权重 / 点名权重)。"""
        if not self._aliases or not msg_lower:
            return 0.0
        best = 0.0
        exact = self._aliases.get(name)
        if exact and any(k in msg_lower for k in exact):
            best = _ALIAS_EXACT_SCORE
        if best < _ALIAS_EXACT_SCORE:
            for pat, kws in self._aliases.items():
                if pat == name:
                    continue
                if not fnmatch.fnmatch(name, pat):
                    continue
                if any(k in msg_lower for k in kws):
                    best = max(best, _ALIAS_PATTERN_SCORE)
                    if best >= _ALIAS_PATTERN_SCORE:
                        break
        return best

    def _score(
        self, td: ToolDef, query_tokens: set[str], msg_lower: str = ""
    ) -> float:
        """确定性评分: 关键词重叠/别名(0.6) + 历史使用衰减(0.3) + 描述长度归一(0.1)。

        关键词项取「token 重叠」与「别名命中」的较大值 —— 别名是跨语言通道,
        不替代原通道(英文提问仍走 token 重叠, 零回归)。
        """
        doc_tokens = _tokenize(f"{td.name} {td.description or ''}")
        overlap = len(doc_tokens & query_tokens)
        kw_score = min(1.0, overlap / 3.0)  # 重叠≥3 词即满分
        alias_score = self._alias_score(td.name, msg_lower)
        kw_score = max(kw_score, alias_score)
        usage = self._usage.get(td.name, 0)
        usage_score = min(1.0, usage / 5.0)  # 用过 5 次即满分
        desc_score = min(1.0, len(td.description or "") / 200.0)
        return 0.6 * kw_score + 0.3 * usage_score + 0.1 * desc_score

    def select(self, tools: list[ToolDef], user_message: str) -> list[ToolDef]:
        """从工具池挑选本轮注入子集(保持工具池原始顺序)。

        阶段三批次3(T3.3, 调研 round2 §4.3.1): is_kernel=True 的内核工具
        作为隐含锚点始终注入(高频基础能力), 非内核工具(search_knowledge/
        read_artifact 下沉)靠关键词/历史评分竞争 top-N —— 实现"非场景
        工具不主动注入"的下沉效果。
        """
        if not self.enabled or not tools:
            return tools
        if len(tools) <= self.min_pool_size:
            return tools
        query_tokens = _tokenize(user_message)
        msg_lower = (user_message or "").lower()
        # 内核工具 + always_include 配置 → 锚点集合
        # V1.5.1(2026-08-07 修复): always_include 支持 fnmatch 通配前缀
        # (如 "mcp__mempalace__*"), 使记忆/搜索类 server 的整组工具无条件
        # 注入 —— 修复 "LLM 看不到 mempalace/Searchpin 工具→返回空" 的注入层
        # 裁剪根因(top-15 竞争把关键工具挤出模型可见集)。
        anchors = [
            t for t in tools
            if any(fnmatch.fnmatch(t.name, pat) for pat in self.always_include)
            or getattr(t, "is_kernel", True)
        ]
        rest = [
            t for t in tools
            if not any(fnmatch.fnmatch(t.name, pat) for pat in self.always_include)
            and not getattr(t, "is_kernel", True)
        ]
        ranked = sorted(
            rest, key=lambda t: self._score(t, query_tokens, msg_lower), reverse=True
        )
        # top-N 减去锚点数后从 rest 取(防超限)
        remaining = max(1, self.top_n - len(anchors))
        chosen = ranked[:remaining]
        seen: set[str] = {t.name for t in anchors}
        result = list(anchors)
        for t in chosen:
            if t.name not in seen:
                result.append(t)
                seen.add(t.name)
        return result
