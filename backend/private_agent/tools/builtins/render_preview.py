"""render_preview 内置工具: 文档 → PDF → PNG 视觉预览。

2026-09-30(无涯·项目进化者, optim #10 蒋先生反馈落地):
子瞻做简历暴露三短板 —— ①格式混乱不自知; ②无法用视觉模型看自己截的图;
③看完截图去改图片(忘了在编辑 Word)。机制根因:
- react_loop._inject_image_urls() 只处理 role=user 的图片引用, 工具自己产出
  的图片永远进不了模型视觉上下文 → 模型只能"盲写";
- docx skill 工作流止于"生成文件", 无渲染核验环节。

本工具把 docx/xlsx/pptx 渲染成 PNG 预览图, 并返回标准渲染引用标记
[渲染预览: <name> 路径: <abs png>]; react_loop 侧已扩展注入通道, 下一轮把
该标记转为 image_url 交给多模态模型 → 模型真正"看见"排版, 从而自查格式。

链路: win32com(Word/Excel/PowerPoint COM)导出 PDF → PyMuPDF 渲染 PNG。
本机实测无 LibreOffice, 故走 COM; COM 不可用时明确报错(错误零静默)。
"""
from __future__ import annotations

import os
import tempfile

from private_agent.tools.defs import ToolDef, ToolResult

__all__ = ["RENDER_PREVIEW_TOOL", "render_preview_handler"]

_MAX_EDGE_DEFAULT = 1600
_SUPPORTED = {
    ".docx": "word", ".doc": "word",
    ".xlsx": "excel", ".xls": "excel",
    ".pptx": "powerpoint", ".ppt": "powerpoint",
}


def _export_pdf(src: str, kind: str, pdf_path: str) -> None:
    """用 Office COM 把源文件导出为 PDF(失败抛异常, 由调用方报错)。

    注意: late binding 不支持命名参数, 一律用位置参数。
    """
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        if kind == "word":
            app = win32com.client.DispatchEx("Word.Application")
            app.Visible = False
            app.DisplayAlerts = False
            doc = app.Documents.Open(src, False, True, False)
            try:
                doc.SaveAs2(pdf_path, 17)
            finally:
                doc.Close(False)
                app.Quit()
        elif kind == "excel":
            app = win32com.client.DispatchEx("Excel.Application")
            app.Visible = False
            app.DisplayAlerts = False
            wb = app.Workbooks.Open(src, 0, True)
            try:
                wb.ExportAsFixedFormat(0, pdf_path)
            finally:
                wb.Close(False)
                app.Quit()
        else:
            app = win32com.client.DispatchEx("PowerPoint.Application")
            pres = app.Presentations.Open(src, True, False, True)
            try:
                pres.SaveAs(pdf_path, 32)
            finally:
                pres.Close()
                app.Quit()
    finally:
        pythoncom.CoUninitialize()


def _render_png(pdf_path: str, page_idx: int, max_edge: int, out_png: str) -> int:
    """把 PDF 指定页渲染为 PNG(长边 <= max_edge), 返回总页数。"""
    import fitz

    doc = fitz.open(pdf_path)
    try:
        total = doc.page_count
        idx = max(0, min(page_idx, total - 1))
        page = doc.load_page(idx)
        rect = page.rect
        longest = max(rect.width, rect.height) or 1
        zoom = min(max_edge / longest, 3.0)
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
        pix.save(out_png)
        return total
    finally:
        doc.close()


async def render_preview_handler(args: dict) -> ToolResult:
    """渲染文档预览图(供视觉核验)。"""
    src = (args.get("path") or "").strip().strip('"')
    if not src:
        return ToolResult(output="", error="path required")
    src = os.path.abspath(src)
    if not os.path.exists(src):
        return ToolResult(output="", error="File not found: " + src)
    ext = os.path.splitext(src)[1].lower()
    kind = _SUPPORTED.get(ext)
    if kind is None:
        return ToolResult(
            output="",
            error=(
                "不支持的文件类型 " + (ext or "(无扩展名)")
                + "。支持: " + ", ".join(sorted(_SUPPORTED)) + "(md 请先转 docx)"
            ),
        )
    try:
        page_no = int(args.get("page") or 1)
    except (TypeError, ValueError):
        page_no = 1
    page_no = max(1, page_no)
    try:
        max_edge = int(args.get("max_edge") or _MAX_EDGE_DEFAULT)
    except (TypeError, ValueError):
        max_edge = _MAX_EDGE_DEFAULT
    max_edge = max(400, min(max_edge, 2400))
    out_dir = (args.get("out_dir") or "").strip()
    if not out_dir:
        out_dir = os.path.join(os.path.dirname(src), "preview")
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(src))[0]
    out_png = os.path.join(out_dir, stem + "_p" + str(page_no) + ".png")

    tmp_pdf = os.path.join(tempfile.gettempdir(), "pa_preview_" + str(os.getpid()) + ".pdf")
    try:
        _export_pdf(src, kind, tmp_pdf)
    except Exception as e:
        return ToolResult(
            output="",
            error=(
                "渲染失败(Office COM 导出 PDF 异常): " + type(e).__name__ + ": " + str(e)
                + "\n排查: ①确认本机已装 Microsoft Office(Word/Excel/PowerPoint);"
                "②若为 WPS, COM 名称不兼容, 需装 LibreOffice 或先手工另存 PDF 再重试。"
            ),
        )
    try:
        total = _render_png(tmp_pdf, page_no - 1, max_edge, out_png)
    except Exception as e:
        return ToolResult(output="", error="PNG 渲染失败: " + type(e).__name__ + ": " + str(e))
    finally:
        try:
            os.remove(tmp_pdf)
        except OSError:
            pass

    if not os.path.exists(out_png):
        return ToolResult(output="", error="PNG 未生成(未知原因)")
    size_kb = os.path.getsize(out_png) / 1024
    name = os.path.basename(out_png)
    output = (
        "已渲染预览: " + os.path.basename(src) + " → 第 " + str(page_no)
        + " 页(共 " + str(total) + " 页)\n"
        "预览图: " + out_png + " (" + str(round(size_kb)) + "KB, 长边<=" + str(max_edge) + "px)\n"
        "下一步: 预览图将作为视觉输入注入, 下一轮你可直接核验排版; 如需其他页再调用并指定 page。\n"
        "[渲染预览: " + name + " 路径: " + out_png + "]"
    )
    return ToolResult(
        output=output,
        metadata={"total_pages": total, "page": page_no, "png": out_png},
    )


RENDER_PREVIEW_TOOL = ToolDef(
    name="render_preview",
    description=(
        "把 docx/xlsx/pptx 渲染成 PNG 预览图(经 PDF), 返回图片路径供视觉核验。"
        "用途: 生成或修改 Word/Excel/PPT 后, 交付前自查排版(字号/行距/表格溢出/"
        "图片变形), 而不是盲交。预览图会自动作为视觉输入注入模型, 下一轮即可看见实际效果。"
    ),
    parameters_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "待渲染文档的绝对路径(docx/xlsx/pptx)"},
            "page": {"type": "integer", "description": "页码, 从 1 开始(默认 1)"},
            "max_edge": {"type": "integer", "description": "预览图长边像素上限(默认 1600, 范围 400-2400)"},
            "out_dir": {"type": "string", "description": "输出目录(默认源文件同级 preview/)"},
        },
        "required": ["path"],
    },
    handler=render_preview_handler,
    safety_level="safe",
    risk_level="low",
)
