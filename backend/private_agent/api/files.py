"""M3 数据分析前端预览卡片 - 文件服务 HTTP 端点(蓝图 §7.12,plan AC-8)。

提供 GET /files/outputs/{filename} 端点,返回 {workspace_root}/outputs/ 下的图片文件,
供前端 PreviewCard 通过 <img src="/files/outputs/xxx.png"> 渲染。

安全约束:
- 文件名仅允许字母/数字/下划线/连字符/点,禁止路径分隔符与 ..
- 路径穿越一律返回 404(不泄漏目录结构)
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from private_agent.config import loader

router = APIRouter(prefix="/files", tags=["files"])

# 安全文件名(2026-10-19 修复):允许中文/CJK 等非 ASCII 文件名。
# 旧实现只允许 [A-Za-z0-9_-.]，导致「美的集团建仓方案_20260814.pptx」这类
# 中文产物一律 404 file_not_found —— 前端白屏的直接原因之一。
# 安全边界改为「黑名单」而非「白名单字符集」：禁止路径分隔符、Windows 保留
# 字符、控制符；配合下方 resolved 路径前缀双重校验，路径穿越仍然不可能成功。
_SAFE_FILENAME_RE = re.compile(r"^[^/\\:*?\"<>|\x00-\x1f]+$")

# 沙箱产物目录递归搜索的最大深度（覆盖 .sandbox/.sandbox/{session}/outputs）
_SANDBOX_MAX_DEPTH = 6

# 扩展名 → MIME 类型(仅图片,符合 PreviewCard 用途)
_EXT_CONTENT_TYPE = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    # V2: 首页视频背景(<video> 循环播放需要正确 Content-Type)
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}


def _get_outputs_dir() -> Path:
    """获取 outputs 目录路径(从 config 读取 workspace_root)。

    Returns:
        Path(workspace_root) / "outputs"

    Notes:
        - workspace_root 形如 "${WORKSPACE}",需展开环境变量占位符。
        - 占位符缺失或环境变量未设置时回退为当前目录。
    """
    try:
        cfg = loader.load_config()
        workspace = cfg.get("system", {}).get("workspace_root", ".")
    except Exception:
        workspace = "."
    # 展开 ${VAR} 形式占位符
    workspace = os.path.expandvars(workspace)
    if workspace.startswith("${") and workspace.endswith("}"):
        # 环境变量未设置,expandvars 原样保留 → 回退到当前目录
        workspace = "."
    return Path(workspace) / "outputs"


def _search_sandbox_outputs(filename: str) -> Path | None:
    """2026-08-16: 回退搜索沙箱产物目录(按文件名, 取最新 mtime)。

    搜索范围(存在即扫):
    - {PA_USER_DATA}/.sandbox/{session_id}/outputs/  (沙箱原生产物)
    - {PA_USER_DATA}/.sandbox-artifacts/{session_id}/ (阶段1-C 同步产物)
    - {workspace_root}/.sandbox/... / .sandbox-artifacts/... (workspace 变体)

    Returns:
        命中文件 Path(最新 mtime), 未命中 None。
    """
    roots: list[Path] = []
    # 从 config workspace_root 推导候选根
    try:
        cfg = loader.load_config()
        ws = cfg.get("system", {}).get("workspace_root", ".")
        ws = os.path.expandvars(ws)
        if ws.startswith("${") and ws.endswith("}"):
            ws = "."
        ws_path = Path(ws)
        roots.append(ws_path / ".sandbox")
        roots.append(ws_path / ".sandbox-artifacts")
    except Exception:  # noqa: BLE001
        pass
    # 额外: 沙箱配置的 workspace_root(可能与 system 不同)
    try:
        cfg = loader.load_config()
        sand_ws = cfg.get("sandbox", {}).get("workspace_root", "")
        if sand_ws:
            sand_ws = os.path.expandvars(sand_ws)
            if not (sand_ws.startswith("${") and sand_ws.endswith("}")):
                roots.append(Path(sand_ws) / ".sandbox")
                roots.append(Path(sand_ws) / ".sandbox-artifacts")
    except Exception:  # noqa: BLE001
        pass
    # 2026-10-19: 场景智能体各有自己的 .sandbox(D:\PA\zizhan / baigui / qinghe),
    # 旧实现只扫全局 workspace 的沙箱 → 场景沙箱产物解析不到。
    for ws in _skill_workspaces():
        roots.append(ws / ".sandbox")
        roots.append(ws / ".sandbox-artifacts")

    best: Path | None = None
    best_mtime = 0.0
    for root in roots:
        if not root.is_dir():
            continue
        # 2026-10-19 修复: 原实现只扫一层 {root}/{session}/outputs/,但真实结构
        # 是 backend/.sandbox/.sandbox/{session}/outputs/ (双层 .sandbox) ——
        # 漏一层导致沙箱产物永远 404。改为受限深度递归, 兼容两种结构。
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                depth = len(Path(dirpath).relative_to(root).parts)
                if depth >= _SANDBOX_MAX_DEPTH:
                    dirnames[:] = []  # 到达深度上限, 不再下探
                if filename not in filenames:
                    continue
                fp = (Path(dirpath) / filename).resolve()
                if not fp.is_file():
                    continue
                try:
                    mtime = fp.stat().st_mtime
                except OSError:
                    mtime = 0.0
                if mtime > best_mtime:
                    best = fp
                    best_mtime = mtime
        except OSError:
            continue
    return best


@router.get("/outputs/{filename}", response_model=None)
async def get_output_file(filename: str):
    """返回 outputs 目录下的图片文件(AC-8)。

    Args:
        filename: 文件名(仅字母/数字/下划线/连字符/点)。

    Returns:
        200: FileResponse(image content-type)
        404: 文件不存在或文件名非法
    """
    # 文件名合法性校验
    if not filename or not _SAFE_FILENAME_RE.match(filename):
        raise HTTPException(status_code=404, detail="file_not_found")
    if filename in {".", ".."}:
        raise HTTPException(status_code=404, detail="file_not_found")

    outputs_dir = _get_outputs_dir()
    file_path = (outputs_dir / filename).resolve()

    # 二次校验:resolved 路径必须仍在 outputs_dir 内
    try:
        outputs_dir_resolved = outputs_dir.resolve()
    except OSError:
        raise HTTPException(status_code=404, detail="file_not_found")
    if not str(file_path).startswith(str(outputs_dir_resolved) + os.sep):
        raise HTTPException(status_code=404, detail="file_not_found")

    if not file_path.exists() or not file_path.is_file():
        # 2026-08-16(蒋先生反馈: 回答中 .png 损坏): 标准 outputs/ 未命中时
        # 回退扫描沙箱产物目录 —— 沙箱 outputs/ 落
        # {PA_USER_DATA}/.sandbox/{session_id}/outputs/, 阶段1-C 同步到
        # {workspace}/.sandbox-artifacts/{session_id}/, 均不在前端
        # files/outputs/ 服务目录下 → img 404 显示破损图标。
        # 按文件名匹配(取最新 mtime), 兼容多会话同名产物。
        fallback = _search_sandbox_outputs(filename)
        if fallback is None:
            raise HTTPException(status_code=404, detail="file_not_found")
        file_path = fallback
        ext = file_path.suffix.lower()
        content_type = _EXT_CONTENT_TYPE.get(ext, "application/octet-stream")
        return FileResponse(
            path=str(file_path),
            media_type=content_type,
            headers={"Cache-Control": "no-store"},
        )

    ext = file_path.suffix.lower()
    content_type = _EXT_CONTENT_TYPE.get(ext, "application/octet-stream")
    # 产物/壁纸为运行时动态文件,文件名固定(如 wallpaper.jpeg),必须禁止浏览器缓存,
    # 否则换图后 URL 不变,浏览器复用旧缓存导致永远显示第一张。
    return FileResponse(
        path=str(file_path),
        media_type=content_type,
        headers={"Cache-Control": "no-store"},
    )


# ──────────────────────────────────────────────────────────────────────────────
# 2026-10-19(蒋先生反馈: 产物栏点击白屏 file_not_found)
# 产物「独立打开」：把产物解析成本地绝对路径，交由前端调用系统默认程序打开，
# 彻底避免在 PA 主窗口内导航（导航到 JSON 就是白屏）。
# ──────────────────────────────────────────────────────────────────────────────


def _project_outputs_dir() -> Path | None:
    """仓库根 outputs/（dev 历史产物目录），不存在返回 None。"""
    try:
        p = Path(__file__).resolve().parents[3] / "outputs"
    except IndexError:
        return None
    return p if p.is_dir() else None


def _skills_dir() -> Path | None:
    """技能清单目录（skills.storage.dev_dir，dev = ${PA_USER_DATA}/skills）。"""
    try:
        cfg = loader.load_config()
        raw = str(cfg.get("skills", {}).get("storage", {}).get("dev_dir", "") or "").strip()
    except Exception:  # noqa: BLE001
        raw = ""
    if raw:
        raw = os.path.expandvars(raw)
        if not (raw.startswith("${") and raw.endswith("}")):
            p = Path(raw)
            # 仅在确实是技能清单目录时才采用 —— PA_USER_DATA 未注入时
            # "${PA_USER_DATA}/skills" 会展开成 "\\skills"(盘符根),不能误用。
            if p.is_dir() and any(p.glob("*/skill.yaml")):
                return p
    # 回退：backend/skills（files.py → api → private_agent → backend）
    try:
        p = Path(__file__).resolve().parents[2] / "skills"
    except IndexError:
        return None
    return p if p.is_dir() else None


def _skill_workspaces() -> list[Path]:
    """场景智能体工作区（skill.yaml 的 workspace 字段）。

    2026-10-19 修复：产物实际落在各场景自己的 workspace/outputs
    （office → D:\\PA\\zizhan，data_analysis → D:\\PA\\baigui，
    frontend_design → D:\\PA\\qinghe），而旧白名单只有 backend/outputs
    → 场景产物一律解析不到，前端只能回退浏览器，浏览器打开 404 URL 同样失败。
    """
    skills_root = _skills_dir()
    if skills_root is None:
        return []
    try:
        import yaml  # noqa: PLC0415  (局部导入: 缺 pyyaml 时降级为不扩根)
    except ImportError:  # pragma: no cover
        return []

    found: list[Path] = []
    for manifest in sorted(skills_root.glob("*/skill.yaml")):
        try:
            data = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        raw = str(data.get("workspace") or "").strip() if isinstance(data, dict) else ""
        if not raw:
            continue
        expanded = os.path.expandvars(raw)
        if expanded.startswith("${") and expanded.endswith("}"):
            continue
        p = Path(expanded)
        p = p if p.is_absolute() else (manifest.parent / p)
        try:
            p = p.resolve()
        except OSError:
            continue
        if p.is_dir():
            found.append(p)
            out = p / "outputs"
            if out.is_dir():
                found.append(out)
    return found


def _allowed_roots() -> list[Path]:
    """允许打开的文件根目录白名单（去重、已 resolve）。

    包含：outputs 目录、workspace_root（工具可能直接写工作区）、
    仓库根 outputs（dev 历史产物）、各场景技能 workspace 与其 outputs/。
    """
    candidates: list[Path] = []
    outputs_dir = _get_outputs_dir()
    candidates.append(outputs_dir)
    candidates.append(outputs_dir.parent)
    proj = _project_outputs_dir()
    if proj is not None:
        candidates.append(proj)
    candidates.extend(_skill_workspaces())

    roots: list[Path] = []
    for c in candidates:
        try:
            r = c.resolve()
        except OSError:
            continue
        if r not in roots:
            roots.append(r)
    return roots


def _is_within(child: Path, root: Path) -> bool:
    """child 是否位于 root 之内（含 root 自身）。"""
    try:
        child.relative_to(root)
        return True
    except ValueError:
        return False


@router.get("/resolve", response_model=None)
async def resolve_file_path(name: str = "", path: str = ""):
    """把产物定位为本地绝对路径（供前端交给系统默认程序打开）。

    Args:
        name: 产物文件名（前端从回答文本抽取）。
        path: 产物原始路径（可含相对目录或绝对路径），优先级高于 name。

    Returns:
        200: {"path": "<绝对路径>"}
        404: 未找到 / 路径非法 / 越出白名单根
    """
    raw = (path or "").strip() or (name or "").strip()
    if not raw:
        raise HTTPException(status_code=404, detail="file_not_found")

    roots = _allowed_roots()
    if not roots:  # pragma: no cover - 配置极端异常
        raise HTTPException(status_code=404, detail="file_not_found")

    candidate = Path(raw)
    # 1) 绝对路径：必须命中白名单根且是文件
    if candidate.is_absolute():
        try:
            resolved = candidate.resolve()
        except OSError:
            raise HTTPException(status_code=404, detail="file_not_found")
        if resolved.is_file() and any(_is_within(resolved, r) for r in roots):
            return {"path": str(resolved)}
        raise HTTPException(status_code=404, detail="file_not_found")

    # 2) 相对路径：拒绝 .. 片段后在各根下拼接
    rel_parts = Path(raw.replace("\\", "/").lstrip("/")).parts
    if ".." in rel_parts:
        raise HTTPException(status_code=404, detail="file_not_found")
    rel = Path(*rel_parts) if rel_parts else None
    if rel is not None:
        for root in roots:
            try:
                cand = (root / rel).resolve()
            except OSError:
                continue
            if _is_within(cand, root) and cand.is_file():
                return {"path": str(cand)}

    # 3) 兜底：仅按文件名在 outputs 目录 / 沙箱产物目录中查找
    filename = rel_parts[-1] if rel_parts else ""
    if not filename or not _SAFE_FILENAME_RE.match(filename):
        raise HTTPException(status_code=404, detail="file_not_found")
    for root in roots:
        cand = root / filename
        if cand.is_file():
            return {"path": str(cand.resolve())}
    fallback = _search_sandbox_outputs(filename)
    if fallback is not None:
        return {"path": str(fallback)}

    raise HTTPException(status_code=404, detail="file_not_found")
