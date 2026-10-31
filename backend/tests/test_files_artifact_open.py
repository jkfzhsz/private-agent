"""2026-10-19(蒋先生反馈: 产物栏点击白屏 file_not_found)。

覆盖三处修复:
- 中文文件名不再被安全正则拒绝(旧正则只允许 ASCII → 中文产物一律 404);
- GET /files/resolve 把产物定位为本地绝对路径(供系统默认程序打开);
- 沙箱产物目录改递归搜索, 覆盖 backend/.sandbox/.sandbox/{session}/outputs
  双层结构(旧实现只扫一层, 沙箱产物永远 404)。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from private_agent.api import files
from private_agent.api.files import _search_sandbox_outputs

CHINESE_NAME = "美的集团建仓方案_20260814.pptx"


def _make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(files.router)
    return app


def _patch_outputs_dir(monkeypatch, outputs_dir: Path) -> None:
    monkeypatch.setattr(files, "_get_outputs_dir", lambda: outputs_dir)


def _setup(tmp_path: Path, monkeypatch) -> tuple[Path, Path, TestClient]:
    outputs_dir = tmp_path / "outputs"
    outputs_dir.mkdir()
    target = outputs_dir / CHINESE_NAME
    target.write_bytes(b"fake-pptx")
    _patch_outputs_dir(monkeypatch, outputs_dir)
    return outputs_dir, target, TestClient(_make_app())


class TestChineseFilename:
    def test_chinese_filename_returns_200(self, tmp_path, monkeypatch):
        """中文产物名 → 200(修复前 404 file_not_found)。"""
        _o, target, client = _setup(tmp_path, monkeypatch)
        resp = client.get(f"/files/outputs/{CHINESE_NAME}")
        assert resp.status_code == 200
        assert resp.content == b"fake-pptx"

    def test_still_rejects_path_separator(self, tmp_path, monkeypatch):
        """放宽为黑名单后, 路径分隔符仍必须拒绝。"""
        _o, _t, client = _setup(tmp_path, monkeypatch)
        assert client.get("/files/outputs/..%2Fsecret.txt").status_code == 404
        assert client.get("/files/outputs/a%2Fb.pptx").status_code == 404


class TestResolveEndpoint:
    def test_resolve_relative_path(self, tmp_path, monkeypatch):
        """相对路径 outputs/xxx → 返回绝对路径。"""
        _o, target, client = _setup(tmp_path, monkeypatch)
        resp = client.get(
            "/files/resolve", params={"name": CHINESE_NAME, "path": f"outputs/{CHINESE_NAME}"}
        )
        assert resp.status_code == 200
        assert Path(resp.json()["path"]) == target.resolve()

    def test_resolve_absolute_path(self, tmp_path, monkeypatch):
        """绝对路径 → 直接命中(仍在白名单根内)。"""
        _o, target, client = _setup(tmp_path, monkeypatch)
        resp = client.get("/files/resolve", params={"path": str(target)})
        assert resp.status_code == 200
        assert Path(resp.json()["path"]) == target.resolve()

    def test_resolve_by_name_only(self, tmp_path, monkeypatch):
        """只给文件名 → outputs 目录兜底命中。"""
        _o, target, client = _setup(tmp_path, monkeypatch)
        resp = client.get("/files/resolve", params={"name": CHINESE_NAME})
        assert resp.status_code == 200
        assert Path(resp.json()["path"]) == target.resolve()

    def test_resolve_rejects_traversal(self, tmp_path, monkeypatch):
        """.. 穿越 → 404, 且不泄漏内容。"""
        outputs_dir, _t, client = _setup(tmp_path, monkeypatch)
        secret = outputs_dir.parent / "secret.txt"
        secret.write_text("top-secret")
        resp = client.get("/files/resolve", params={"path": "../secret.txt"})
        assert resp.status_code == 404
        assert "top-secret" not in resp.text

    def test_resolve_rejects_outside_absolute(self, tmp_path, monkeypatch):
        """绝对路径越出白名单根 → 404。"""
        _o, _t, client = _setup(tmp_path, monkeypatch)
        outside = tmp_path.parent / "outside-secret.txt"
        outside.write_text("nope")
        resp = client.get("/files/resolve", params={"path": str(outside)})
        assert resp.status_code == 404

    def test_resolve_missing(self, tmp_path, monkeypatch):
        """不存在 → 404。"""
        _o, _t, client = _setup(tmp_path, monkeypatch)
        assert client.get("/files/resolve", params={"name": "missing.pptx"}).status_code == 404


def test_search_sandbox_double_layer(tmp_path, monkeypatch):
    """backend/.sandbox/.sandbox/{session}/outputs 双层结构能被递归搜索命中。"""
    monkeypatch.setenv("PA_USER_DATA", str(tmp_path))
    sand = tmp_path / ".sandbox" / ".sandbox" / "105" / "outputs"
    sand.mkdir(parents=True)
    (sand / "chart.png").write_bytes(b"png-data")

    result = _search_sandbox_outputs("chart.png")
    assert result is not None
    assert result.read_bytes() == b"png-data"


def test_resolve_scene_workspace_outputs(tmp_path, monkeypatch):
    """场景智能体工作区(D:\\PA\\zizhan 等)的 outputs 产物应能被解析。

    2026-10-19 二次修复: 产物实际落在 skill.yaml 的 workspace/outputs,
    旧白名单只有 backend/outputs → 全部回退浏览器 → 浏览器同样 404。
    """
    backend_outputs = tmp_path / "backend" / "outputs"
    backend_outputs.mkdir(parents=True)
    scene = tmp_path / "PA" / "zizhan"
    (scene / "outputs").mkdir(parents=True)
    target = scene / "outputs" / CHINESE_NAME
    target.write_bytes(b"scene-docx")

    _patch_outputs_dir(monkeypatch, backend_outputs)
    monkeypatch.setattr(files, "_skill_workspaces", lambda: [scene, scene / "outputs"])
    client = TestClient(_make_app())

    # 相对路径 outputs/xxx（回答文本里的典型写法）
    resp = client.get(
        "/files/resolve", params={"name": CHINESE_NAME, "path": f"outputs/{CHINESE_NAME}"}
    )
    assert resp.status_code == 200
    assert Path(resp.json()["path"]) == target.resolve()

    # 只有文件名时的兜底
    resp2 = client.get("/files/resolve", params={"name": CHINESE_NAME})
    assert resp2.status_code == 200
    assert Path(resp2.json()["path"]) == target.resolve()


def test_search_sandbox_scene_workspace(tmp_path, monkeypatch):
    """场景工作区自己的 .sandbox 也在搜索范围内。"""
    monkeypatch.setenv("PA_USER_DATA", str(tmp_path))
    scene = tmp_path / "PA" / "zizhan"
    sand = scene / ".sandbox" / "42" / "outputs"
    sand.mkdir(parents=True)
    (sand / "scene.png").write_bytes(b"scene-png")

    monkeypatch.setattr(files, "_skill_workspaces", lambda: [scene])
    result = _search_sandbox_outputs("scene.png")
    assert result is not None
    assert result.read_bytes() == b"scene-png"

