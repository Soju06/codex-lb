const { app, BaseWindow, WebContentsView, ipcMain, session, shell } = require("electron");
const path = require("path");

const TOPBAR_HEIGHT = 48;
const CODEX_LB_URL = process.env.CODEX_LB_URL || "http://127.0.0.1:2455";
const CHATGPT_URL = "https://chatgpt.com/";

// Standard Chrome User-Agent (without Electron/ token) so ChatGPT & OAuth logins work natively
const CLEAN_CHROME_UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36";

let win = null;
let topbarView = null;
let dashboardView = null;
const dotViews = new Map(); // slotKey -> WebContentsView
let slotKeys = ["1", "2", "3"];
let activeTab = "1"; // "1", "2", "3", ..., or "dashboard"
let layoutMode = "single"; // "single" | "split"

function createDotView(slotKey) {
  const partSession = session.fromPartition(`persist:codex-lb-dot-${slotKey}`);
  partSession.setUserAgent(CLEAN_CHROME_UA);

  const view = new WebContentsView({
    webPreferences: {
      session: partSession,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  view.webContents.setUserAgent(CLEAN_CHROME_UA);

  // Open external links (non-OpenAI/non-auth) in default browser; keep OAuth popups in-app
  view.webContents.setWindowOpenHandler(({ url }) => {
    try {
      const host = new URL(url).hostname;
      if (
        host.endsWith("chatgpt.com") ||
        host.endsWith("openai.com") ||
        host.endsWith("auth0.com") ||
        host.endsWith("google.com") ||
        host.endsWith("microsoftonline.com") ||
        host.endsWith("live.com") ||
        host.endsWith("apple.com")
      ) {
        return {
          action: "allow",
          overrideBrowserWindowOptions: {
            width: 520,
            height: 680,
            autoHideMenuBar: true,
            webPreferences: {
              session: partSession,
              contextIsolation: true,
              nodeIntegration: false,
              sandbox: true,
            },
          },
        };
      }
    } catch {}
    try {
      const { protocol } = new URL(url);
      if (protocol === "http:" || protocol === "https:") {
        shell.openExternal(url);
      }
    } catch {}
    return { action: "deny" };
  });

  view.webContents.loadURL(CHATGPT_URL);
  dotViews.set(slotKey, view);
  return view;
}

function getOrCreateDashboardView() {
  if (!dashboardView) {
    dashboardView = new WebContentsView({
      webPreferences: {
        preload: path.join(__dirname, "preload.js"),
        contextIsolation: true,
        nodeIntegration: false,
      },
    });
    dashboardView.webContents.loadURL(`${CODEX_LB_URL}/dashboard`);
  }
  return dashboardView;
}

function layoutViews() {
  if (!win) return;
  const [width, height] = win.getContentSize();
  const contentHeight = Math.max(100, height - TOPBAR_HEIGHT);

  topbarView.setBounds({ x: 0, y: 0, width, height: TOPBAR_HEIGHT });

  // Remove all content views first, then attach only visible ones cleanly
  for (const v of dotViews.values()) {
    win.contentView.removeChildView(v);
  }
  if (dashboardView) {
    win.contentView.removeChildView(dashboardView);
  }

  if (activeTab === "dashboard") {
    const dv = getOrCreateDashboardView();
    win.contentView.addChildView(dv);
    dv.setBounds({ x: 0, y: TOPBAR_HEIGHT, width, height: contentHeight });
    return;
  }

  if (layoutMode === "split") {
    const visibleSlots = slotKeys.slice(0, 3);
    const count = visibleSlots.length;
    const colWidth = Math.floor(width / count);
    visibleSlots.forEach((sk, idx) => {
      const v = dotViews.get(sk) || createDotView(sk);
      win.contentView.addChildView(v);
      const x = idx * colWidth;
      const w = idx === count - 1 ? width - x : colWidth;
      v.setBounds({ x, y: TOPBAR_HEIGHT, width: w, height: contentHeight });
    });
  } else {
    const v = dotViews.get(activeTab) || createDotView(activeTab);
    win.contentView.addChildView(v);
    v.setBounds({ x: 0, y: TOPBAR_HEIGHT, width, height: contentHeight });
  }
}

function createWindow() {
  win = new BaseWindow({
    width: 1480,
    height: 920,
    minWidth: 960,
    minHeight: 620,
    title: "ChatGPT Dots ×3 — Codex LB",
    backgroundColor: "#0d0d0d",
    autoHideMenuBar: true,
  });

  topbarView = new WebContentsView({
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  win.contentView.addChildView(topbarView);
  topbarView.webContents.loadFile(path.join(__dirname, "topbar.html"));

  // Pre-create the 3 isolated ChatGPT/Dots views
  for (const sk of slotKeys) {
    createDotView(sk);
  }

  win.on("resize", layoutViews);
  win.on("closed", () => {
    for (const v of dotViews.values()) {
      try {
        v.webContents.close();
      } catch {}
    }
    dotViews.clear();
    try {
      topbarView?.webContents.close();
    } catch {}
    topbarView = null;
    try {
      dashboardView?.webContents.close();
    } catch {}
    dashboardView = null;
    win = null;
  });

  layoutViews();
}

function notifyTopbarState() {
  if (topbarView && !topbarView.webContents.isDestroyed()) {
    topbarView.webContents.send("dots:stateChanged", { slotKeys, activeTab, layoutMode });
  }
}

ipcMain.handle("dots:getState", () => ({
  slotKeys,
  activeTab,
  layoutMode,
  codexLbUrl: CODEX_LB_URL,
}));

ipcMain.handle("dots:selectTab", (_e, tab) => {
  activeTab = String(tab);
  if (activeTab !== "dashboard" && layoutMode === "split") {
    layoutMode = "single";
  }
  layoutViews();
  notifyTopbarState();
  return { activeTab, layoutMode };
});

ipcMain.handle("dots:setLayout", (_e, mode) => {
  layoutMode = mode === "split" ? "split" : "single";
  if (layoutMode === "split" && activeTab === "dashboard") {
    activeTab = slotKeys[0] || "1";
  }
  layoutViews();
  notifyTopbarState();
  return { activeTab, layoutMode };
});

ipcMain.handle("dots:addSlot", () => {
  const next = String(slotKeys.length + 1);
  slotKeys.push(next);
  createDotView(next);
  activeTab = next;
  layoutMode = "single";
  layoutViews();
  return { slotKeys, activeTab, layoutMode };
});

ipcMain.handle("dots:reloadActive", () => {
  if (activeTab === "dashboard" && dashboardView) {
    dashboardView.webContents.reload();
  } else if (layoutMode === "split") {
    for (const sk of slotKeys.slice(0, 3)) {
      dotViews.get(sk)?.webContents.reload();
    }
  } else {
    dotViews.get(activeTab)?.webContents.reload();
  }
  return true;
});

ipcMain.handle("dots:fetchOverview", async () => {
  const fetcher = dashboardView?.webContents?.session?.fetch
    ? (u) => dashboardView.webContents.session.fetch(u)
    : session.defaultSession?.fetch
      ? (u) => session.defaultSession.fetch(u)
      : fetch;
  try {
    const dotsRes = await fetcher(`${CODEX_LB_URL}/api/dots/overview`);
    if (dotsRes.ok) return await dotsRes.json();
  } catch {}
  try {
    const res = await fetcher(`${CODEX_LB_URL}/api/dashboard/overview?timeframe=7d`);
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  }
});

app.whenReady().then(createWindow);
app.on("activate", () => {
  if (!win) createWindow();
});
app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});
