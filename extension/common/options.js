const NATIVE_HOST_NAME = "com.dualdl.host";
const DEFAULTS = {
  port: 9742,
  token: "",
  minSizeMb: 2,
  mediaSnifferEnabled: false,
  excludedDomains: ["localhost", "127.0.0.1"],
  excludedExts: ["html", "htm", "crx", "xpi", "txt", "svg"]
};

function friendlyError(err) {
  const msg = String(err?.message || err || "");
  if (/401/.test(msg)) {
    return "Connection needs a refresh — open SpeedForge once and click Reconnect.";
  }
  if (/failed to fetch|abort|timeout|network/i.test(msg)) {
    return "Can't reach SpeedForge — make sure the app is open, then try again.";
  }
  return msg || "Something went wrong.";
}

async function load() {
  const s = { ...DEFAULTS, ...(await chrome.storage.local.get(DEFAULTS)) };
  document.getElementById("port").value = s.port;
  document.getElementById("token").value = s.token;
  document.getElementById("minSizeMb").value = s.minSizeMb;
  document.getElementById("mediaSnifferEnabled").checked = Boolean(s.mediaSnifferEnabled);
  document.getElementById("excludedDomains").value = (s.excludedDomains || []).join(", ");
  document.getElementById("excludedExts").value = (s.excludedExts || []).join(", ");
}

function showMsg(text, isError = false) {
  const msg = document.getElementById("msg");
  msg.style.color = isError ? "#B91C1C" : "#059669";
  msg.textContent = text;
}

document.getElementById("save").addEventListener("click", async () => {
  const rawPort = Number(document.getElementById("port").value);
  if (!Number.isInteger(rawPort) || rawPort < 1 || rawPort > 65535) {
    showMsg("Port must be a whole number between 1 and 65535.", true);
    return;
  }
  const rawMinMb = Number(document.getElementById("minSizeMb").value);
  if (Number.isNaN(rawMinMb) || rawMinMb < 0) {
    showMsg("Minimum file size must be 0 or greater.", true);
    return;
  }
  const port = rawPort;
  const token = document.getElementById("token").value.trim();
  const minSizeMb = rawMinMb;
  let mediaSnifferEnabled = document.getElementById("mediaSnifferEnabled").checked;
  if (mediaSnifferEnabled && chrome.permissions?.request) {
    try {
      const ok = await chrome.permissions.request({ permissions: ["webRequest"] });
      if (!ok) {
        mediaSnifferEnabled = false;
        document.getElementById("mediaSnifferEnabled").checked = false;
      } else {
        chrome.runtime.sendMessage({ cmd: "enable_sniffer" }).catch(() => {});
      }
    } catch {
      mediaSnifferEnabled = false;
    }
  }
  const excludedDomains = document.getElementById("excludedDomains").value
    .split(",").map((x) => x.trim()).filter(Boolean);
  const excludedExts = document.getElementById("excludedExts").value
    .split(",").map((x) => x.trim().replace(/^\./, "")).filter(Boolean);
  await chrome.storage.local.set({
    port,
    token,
    minSizeMb,
    mediaSnifferEnabled,
    excludedDomains,
    excludedExts
  });
  showMsg("Settings saved!", false);
});

document.getElementById("reconnectApp").addEventListener("click", async () => {
  const btn = document.getElementById("reconnectApp");
  btn.disabled = true;
  try {
    const res = await chrome.runtime.sendNativeMessage(NATIVE_HOST_NAME, { cmd: "ensure_daemon" });
    if (res && res.ok && res.token) {
      const port = Number(res.port) || 9742;
      await chrome.storage.local.set({ port, token: res.token, appMode: res.mode || "full" });
      document.getElementById("port").value = port;
      document.getElementById("token").value = res.token;
      showMsg("SpeedForge connected and ready!", false);
      return;
    }
    throw new Error(res?.error || "SpeedForge did not respond.");
  } catch {
    showMsg("Not connected yet — open SpeedForge once or click Setup Guide.", true);
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("testConn").addEventListener("click", async () => {
  const btn = document.getElementById("testConn");
  const port = Number(document.getElementById("port").value) || 9742;
  const token = document.getElementById("token").value.trim();
  btn.disabled = true;
  try {
    const resp = await fetch(`http://127.0.0.1:${port}/api/interfaces`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: AbortSignal.timeout(2000)
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const count = (data.interfaces || []).length;
    showMsg(`Connected! ${count} internet connection${count === 1 ? "" : "s"} ready.`, false);
  } catch (err) {
    showMsg(friendlyError(err), true);
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("openSetup").addEventListener("click", () => {
  chrome.tabs.create({ url: chrome.runtime.getURL("setup.html") });
});

load();
