/**
 * 2026-10-19(蒋先生反馈: 产物栏点击白屏 file_not_found)
 *
 * 覆盖:
 * - 点击产物 → 先解析本地绝对路径, 交给系统默认程序(openPath);
 * - 解析失败 → 回退系统浏览器(openExternal), 不把主窗口导航成白屏;
 * - 结构上不再渲染 <a href>, 彻底消除跨源 download 导航的可能。
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import ArtifactPanel, { type Artifact } from "../components/ArtifactPanel";

const LOCAL = "D:\\Private agent\\backend\\outputs\\美的集团建仓方案_20260814.pptx";

const ART: Artifact = {
  type: "file",
  url: "http://127.0.0.1:8765/files/outputs/%E7%BE%8E%E7%9A%84%E9%9B%86%E5%9B%A2.pptx",
  name: "美的集团建仓方案_20260814.pptx",
  path: "outputs/美的集团建仓方案_20260814.pptx",
};

function renderPanel(artifacts: Artifact[] = [ART]): ReturnType<typeof render> {
  return render(<ArtifactPanel open artifacts={artifacts} onToggle={() => undefined} />);
}

afterEach(() => {
  delete (window as unknown as { pa?: unknown }).pa;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("ArtifactPanel 产物独立打开", () => {
  it("点击产物: 解析本地路径后交给系统默认程序", async () => {
    const openPath = vi.fn().mockResolvedValue({ ok: true });
    const openExternal = vi.fn().mockResolvedValue({ ok: true });
    (window as unknown as { pa: unknown }).pa = { openPath, openExternal };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({ path: LOCAL }) })
    );

    renderPanel();
    fireEvent.click(screen.getByText("打开"));

    await waitFor(() => expect(openPath).toHaveBeenCalledWith(LOCAL));
    expect(openExternal).not.toHaveBeenCalled();
  });

  it("本地解析失败: 明确报错, 不再无脑开浏览器(URL 同样会 404)", async () => {
    const openPath = vi.fn().mockResolvedValue({ ok: true });
    const openExternal = vi.fn().mockResolvedValue({ ok: true });
    (window as unknown as { pa: unknown }).pa = { openPath, openExternal };
    const fetchMock = vi.fn().mockResolvedValue({ ok: false, json: async () => ({}) });
    vi.stubGlobal("fetch", fetchMock);

    renderPanel();
    fireEvent.click(screen.getByText("打开"));

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByText("打开")).toBeTruthy());
    expect(openPath).not.toHaveBeenCalled();
    expect(openExternal).not.toHaveBeenCalled();
  });

  it("系统无关联程序(openPath 失败)时才回退外部浏览器", async () => {
    const openPath = vi.fn().mockResolvedValue({ ok: false, error: "no association" });
    const openExternal = vi.fn().mockResolvedValue({ ok: true });
    (window as unknown as { pa: unknown }).pa = { openPath, openExternal };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({ path: LOCAL }) })
    );

    renderPanel();
    fireEvent.click(screen.getByText("打开"));

    await waitFor(() => expect(openExternal).toHaveBeenCalledWith(ART.url));
  });

  it("不再渲染 a[href]: 从结构上消除主窗口导航", () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, json: async () => ({}) }));
    const { container } = renderPanel();
    expect(container.querySelector("a")).toBeNull();
    expect(screen.getByText("打开")).toBeTruthy();
  });

  it("图片产物同样走独立打开", async () => {
    const openPath = vi.fn().mockResolvedValue({ ok: true });
    (window as unknown as { pa: unknown }).pa = { openPath };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({ path: "D:\\PA\\outputs\\a.png" }) })
    );

    renderPanel([
      { type: "image", url: "http://127.0.0.1:8765/files/outputs/a.png", name: "a.png", path: "outputs/a.png" },
    ]);
    fireEvent.click(screen.getByText("打开"));

    await waitFor(() => expect(openPath).toHaveBeenCalledWith("D:\\PA\\outputs\\a.png"));
  });

  it("产物很多时: 列表可滚动、卡片不被 column flex 压扁(2026-12-21)", () => {
    // 根因: 列表是 flex column, 卡片默认 flex-shrink:1 → 产物多时每张卡片被均摊压扁,
    // 高度不足一行文字 → 看不到字且不出滚动条。修法: 列表 min-height:0 + overflow-y:auto;
    // 卡片 flex-shrink:0。
    const many = Array.from({ length: 15 }, (_, i) => ({
      ...ART,
      url: `${ART.url}${i}`,
      name: `file_${i}.pptx`,
    }));
    const { container } = renderPanel(many);
    const list = container.querySelector('[data-testid="artifact-list"]') as HTMLElement;
    expect(list).toBeTruthy();
    expect(list.className).toContain("artifact-list-scroll");
    expect(list.style.overflowY).toBe("auto");
    expect(list.style.minHeight).toMatch(/^0(px)?$/);
    const cards = container.querySelectorAll('[data-testid="artifact-card"]');
    expect(cards.length).toBe(15);
    for (const c of Array.from(cards)) {
      expect((c as HTMLElement).style.flexShrink).toBe("0");
    }
  });
});
