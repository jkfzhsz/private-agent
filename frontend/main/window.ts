// Phase 1 Task 13 - 窗口管理(蓝图 §2.15 B2.1 补全)
//
// createWindow:
// - 挂接 preload(preload.js, 与主进程同目录)
// - contextIsolation 开启, nodeIntegration 关闭
// - dev 模式加载 VITE_DEV_SERVER_URL(vite dev server)
// - prod 模式加载构建产物 dist/index.html
import { BrowserWindow, shell } from "electron";
import { join } from "path";

/**
 * 是否属于应用自身的页面（可安全在主窗口内导航）。
 *
 * dev: 仅允许 vite dev server 同源；prod: 仅允许 file://（dist/index.html）。
 */
function isInternalUrl(raw: string, devUrl: string | undefined): boolean {
  try {
    const u = new URL(raw);
    if (devUrl) {
      return u.origin === new URL(devUrl).origin;
    }
    return u.protocol === "file:";
  } catch {
    return false;
  }
}

/** 把外部链接交给系统默认浏览器/程序，不在 PA 窗口内导航。 */
function openExternally(raw: string): void {
  if (/^https?:\/\//i.test(raw) || /^file:\/\//i.test(raw)) {
    void shell.openExternal(raw);
  }
}

export function createWindow(): BrowserWindow {
  const win = new BrowserWindow({
    width: 1280,
    height: 840,
    minWidth: 960,
    minHeight: 640,
    title: "私人智能体",
    autoHideMenuBar: true, // 隐藏默认英文菜单栏(File/Edit/View...), 界面全中文
    backgroundColor: "#eef1f8", // 与首页底色一致, 避免加载白闪
    // 窗口左上角/任务栏图标(开发与生产均生效; 打包后 exe/桌面快捷方式
    // 图标由 electron-builder 的 win.icon 控制 —— 见 package.json build 段)
    icon: join(__dirname, "..", "build", "icon-256.png"),
    webPreferences: {
      preload: join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false, // preload 需访问 process.env 判定 key 状态
    },
  });

  // 开发模式: vite dev server(由 start-dev.mjs 注入); 生产模式: 构建产物
  const devUrl = process.env.VITE_DEV_SERVER_URL;

  // 2026-10-19(蒋先生反馈: 产物栏点击白屏 file_not_found):
  // 根因是 <a href download> 跨源下载被 Chromium 忽略 → 主窗口导航到
  // http://127.0.0.1:8765/files/outputs/xxx，后端返回 JSON 404 就成了白屏。
  // 这里做兜底防护: 任何非应用自身的导航一律拦截并交给系统浏览器，
  // 从架构上杜绝「点一次链接整窗变白」。
  win.webContents.setWindowOpenHandler(({ url }) => {
    openExternally(url);
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (event, url) => {
    if (isInternalUrl(url, devUrl)) return;
    event.preventDefault();
    openExternally(url);
  });

  if (devUrl) {
    void win.loadURL(devUrl);
  } else {
    void win.loadFile(join(__dirname, "..", "dist", "index.html"));
  }

  return win;
}
