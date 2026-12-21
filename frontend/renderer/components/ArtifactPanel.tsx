// Phase 1.5 - ArtifactPanel 右侧产物预览栏(V1.1 改造: 双 Tab)
// Tab1 "产物": 当前会话工具调用产生的图片/文件
// Tab2 "文件": 工作区文件浏览(FilePanel embedded, 不占用对话界面)
import { useState } from "react";

import FilePanel from "./FilePanel";
import { toast } from "./Toast";

// 2026-10-19(蒋先生反馈: 产物栏点击白屏 file_not_found):
// 旧实现用 <a href download> 指向 http://127.0.0.1:8765/files/outputs/xxx。
// Chromium 对跨源链接忽略 download 属性 → 主窗口直接导航到该地址，后端返回
// JSON 404 就变成整窗白屏。现在改为「点击 → 定位本地绝对路径 → 系统默认
// 程序打开」，PA 窗口不再承载任何产物导航。
const API_BASE = "http://127.0.0.1:8765";

// 2026-08-10: 右侧面板固定宽度两态(展开/折叠), 取消外部拖拽调宽
// 与左栏 Sidebar 对称: 折叠宽度均为 44px
// 2026-08-10 21:15: 展开宽度 300→280 —— 蒋先生反馈右栏过宽, 收窄后
// 中间区随之变宽 20px, 与右栏之间的视觉空间更开阔(几何缝隙保持 12px)
export const PANEL_EXPANDED_WIDTH = 280;
export const PANEL_COLLAPSED_WIDTH = 44;

export interface Artifact {
  type: "image" | "file";
  url: string;
  name: string;
  /** 2026-10-19: 回答文本中抽取到的原始路径(相对/绝对均可), 优先用于定位本地文件 */
  path?: string;
}

/** 请求后端把产物解析成本地绝对路径; 失败返回 null。 */
async function resolveLocalPath(a: Artifact): Promise<string | null> {
  const qs = new URLSearchParams({ name: a.name });
  if (a.path) qs.set("path", a.path);
  try {
    const resp = await fetch(`${API_BASE}/files/resolve?${qs.toString()}`, { cache: "no-store" });
    if (!resp.ok) return null;
    const data = (await resp.json()) as { path?: string };
    return typeof data.path === "string" && data.path ? data.path : null;
  } catch {
    return null;
  }
}

/** 独立打开产物。返回 null 表示成功，否则返回面向用户的原因。 */
async function openArtifact(a: Artifact): Promise<string | null> {
  const bridge = window.pa;
  const localPath = await resolveLocalPath(a);

  // 2026-10-19 修订: 解析不到本地文件时不再回退浏览器 —— URL 大概率同样 404，
  // 用户只会看到"浏览器打开失败"，比明确报错更难排查。
  if (!localPath) {
    return "未找到该产物的本地文件（可能已移动或删除）";
  }
  if (!bridge?.openPath) {
    const win = window.open(a.url, "_blank", "noopener");
    return win !== null ? null : "无法打开文件";
  }

  const opened = await bridge.openPath(localPath);
  if (opened.ok) return null;

  // 仅当系统没有关联程序时(文件确实存在)才回退外部浏览器
  if (bridge.openExternal) {
    const external = await bridge.openExternal(a.url);
    if (external.ok) return null;
  }
  return `系统默认程序打开失败：${opened.error ?? "unknown"}`;
}

export default function ArtifactPanel({
  open,
  artifacts,
  onToggle,
  width = PANEL_EXPANDED_WIDTH,
}: {
  open: boolean;
  artifacts: Artifact[];
  onToggle: () => void;
  /** 2026-08-10: 展开宽度由 App 以固定常量传入(不可拖拽); 折叠为 PANEL_COLLAPSED_WIDTH */
  width?: number;
}): JSX.Element {
  const [tab, setTab] = useState<"artifacts" | "files">("artifacts");
  const [opening, setOpening] = useState<string | null>(null);

  const handleOpen = async (a: Artifact): Promise<void> => {
    if (opening) return; // 防重复点击触发多个外部窗口
    setOpening(a.url);
    try {
      const err = await openArtifact(a);
      if (err) toast.error(`${a.name}：${err}`);
    } finally {
      setOpening(null);
    }
  };

  return (
    <aside
      className="glass-sidebar"
      style={{
        width: open ? width : PANEL_COLLAPSED_WIDTH,
        flexShrink: 0,
        display: "flex",
        flexDirection: "column",
        height: "100%",
        boxSizing: "border-box",
        padding: open ? "24px 12px 16px" : "20px 8px 16px",
        transition: "width 0.3s var(--transition-smooth), padding 0.3s var(--transition-smooth)",
        overflow: "hidden",
      }}
    >
      {/* 折叠控制条: 按钮置于左侧(与左栏按钮镜像对称, 同一水平高度) */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          minHeight: 28,
          marginBottom: open ? 12 : 12,
          whiteSpace: "nowrap",
          flexShrink: 0, // 2026-12-21: 顶部控制条不参与压缩
        }}
      >
        <button
          onClick={onToggle}
          style={{
            width: 28,
            height: 28,
            borderRadius: 8,
            border: "1px solid rgba(148,163,184,0.15)",
            background: "var(--panel-bg)",
            cursor: "pointer",
            color: "var(--text-secondary)",
            fontSize: 13,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            flexShrink: 0,
          }}
          title={open ? "收起侧栏" : "展开侧栏"}
        >
          {open ? "»" : "«"}
        </button>
        {open && (
          <div style={{ display: "flex", gap: 4, alignItems: "center" }}>
            {(
              [
                { key: "artifacts", label: "产物" },
                { key: "files", label: "文件" },
              ] as const
            ).map((t) => (
              <button
                key={t.key}
                onClick={() => setTab(t.key)}
                style={{
                  fontSize: 12,
                  padding: "3px 12px",
                  borderRadius: 20,
                  border: "1px solid",
                  borderColor: tab === t.key ? "rgba(139,92,246,0.5)" : "rgba(148,163,184,0.3)",
                  background: tab === t.key ? "rgba(139,92,246,0.1)" : "transparent",
                  // 2026-08-08: 激活态用 var(--text-primary)(亮色深/暗色浅)而非硬编码深紫;
                  // 暗色主题下深紫字在紫色背景上对比度极低, 看起来像"残留黑字"
                  color: tab === t.key ? "var(--text-primary)" : "var(--text-tertiary)",
                  fontWeight: tab === t.key ? 600 : 400,
                  cursor: "pointer",
                }}
              >
                {t.label}
                {t.key === "artifacts" && artifacts.length > 0 && (
                  <span style={{ marginLeft: 4, fontSize: 10 }}>{artifacts.length}</span>
                )}
              </button>
            ))}
          </div>
        )}
      </div>

      {!open ? (
        <div
          style={{
            writingMode: "vertical-rl",
            fontSize: 12,
            color: "var(--text-tertiary)",
            margin: "auto 0",
            letterSpacing: "0.1em",
          }}
        >
          产物 / 文件
        </div>
      ) : tab === "files" ? (
        /* V1.1 反馈①: 工作区文件并入产物栏, 不占用对话界面 */
        <FilePanel embedded />
      ) : (
        <div
          data-testid="artifact-list"
          className="artifact-list-scroll"
          style={{
            flex: 1,
            // 2026-12-21(蒋先生反馈: 产物过多时右侧栏被压扁到看不见文字):
            // 列表是 column flex 容器, 卡片默认 flex-shrink:1 → 产物多时每张卡片被均摊压扁,
            // 高度不足 1 行文字 → 看起来"没有字"且不出现滚动条。
            // 修法: 列表 minHeight:0(允许在 aside 内收缩) + 卡片 flexShrink:0(不被压缩),
            // 溢出交给 overflowY:auto 滚动; scrollbarGutter:stable 稳定预留 5px 滚动条槽。
            minHeight: 0,
            overflowY: "auto",
            scrollbarGutter: "stable",
            display: "flex",
            flexDirection: "column",
            gap: 10,
          }}
        >
          {artifacts.length === 0 && (
            <div style={{ fontSize: 12, color: "var(--text-tertiary)", textAlign: "center", padding: "24px 0", lineHeight: 1.7 }}>
              暂无产物
              <br />
              运行工具后生成的图片 / 文件会显示在这里
            </div>
          )}
          {artifacts.map((a) => (
            <div
              key={a.url}
              data-testid="artifact-card"
              role="button"
              tabIndex={0}
              onClick={() => void handleOpen(a)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  void handleOpen(a);
                }
              }}
              title="点击用系统默认程序独立打开"
              style={{
                flexShrink: 0, // 2026-12-21: 产物卡片不得被 column flex 压扁(否则高度<1行字)
                borderRadius: "var(--radius-sm)",
                background: "var(--panel-bg)",
                overflow: "hidden",
                border: "1px solid rgba(148,163,184,0.12)",
                cursor: "pointer",
              }}
            >
              {a.type === "image" ? (
                <img
                  src={a.url}
                  alt={a.name}
                  style={{ width: "100%", display: "block", aspectRatio: "4/3", objectFit: "cover" }}
                />
              ) : (
                <div
                  style={{
                    padding: "10px 12px",
                    display: "flex",
                    alignItems: "center",
                    gap: 8,
                    fontSize: 12,
                    color: "var(--text-primary)",
                  }}
                >
                  <span style={{ flexShrink: 0 }}>📄</span>
                  <span style={{ flex: 1, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                    {a.name}
                  </span>
                </div>
              )}
              {/* 2026-10-19: 由 <a href download> 改为纯视觉操作条。
                  跨源 download 会被 Chromium 忽略并触发主窗口导航(白屏根因),
                  这里不再产生任何 href, 点击统一交给系统默认程序。 */}
              <div
                style={{
                  textAlign: "center",
                  fontSize: 11,
                  color: "#8b5cf6",
                  padding: "6px 0",
                  borderTop: "1px solid rgba(148,163,184,0.12)",
                }}
              >
                {opening === a.url ? "正在打开…" : "打开"}
              </div>
            </div>
          ))}
        </div>
      )}
    </aside>
  );
}
