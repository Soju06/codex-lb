const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("dotsShell", {
  getState: () => ipcRenderer.invoke("dots:getState"),
  selectTab: (tab) => ipcRenderer.invoke("dots:selectTab", tab),
  setLayout: (mode) => ipcRenderer.invoke("dots:setLayout", mode),
  addSlot: () => ipcRenderer.invoke("dots:addSlot"),
  reloadActive: () => ipcRenderer.invoke("dots:reloadActive"),
  fetchOverview: () => ipcRenderer.invoke("dots:fetchOverview"),
  onStateChanged: (cb) => {
    const handler = (_e, nextState) => cb(nextState);
    ipcRenderer.on("dots:stateChanged", handler);
    return () => ipcRenderer.removeListener("dots:stateChanged", handler);
  },
});
