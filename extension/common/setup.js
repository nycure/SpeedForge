const NATIVE_HOST_NAME = "com.dualdl.host";
const MICROSOFT_STORE_URL =
  "https://apps.microsoft.com/store/detail/9NGJZV3SFHX2?cid=DevShareMCLPCS";
const RELEASES_FALLBACK_URL = "https://github.com/nycure/SpeedForge/releases/latest";

let pollTimer = null;

function setStatus(connected, text) {
  const dot = document.getElementById("statusDot");
  const label = document.getElementById("statusText");
  dot.className = connected ? "dot ok" : "dot";
  label.textContent = text;
}

async function fetchInterfaces(port, token) {
  const resp = await fetch(`http://127.0.0.1:${port}/api/interfaces`, {
    headers: { Authorization: `Bearer ${token}` },
    signal: AbortSignal.timeout(2000),
  });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

async function showReady(port, token, modeLabel) {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  setStatus(true, "SpeedForge Connected & Online");
  document.getElementById("setupSection").style.display = "none";
  document.getElementById("readySection").style.display = "block";
  document.getElementById("modeNote").textContent = "Connected to SpeedForge Desktop";

  const ifaceBox = document.getElementById("ifaceList");
  try {
    const data = await fetchInterfaces(port, token);
    const ifaces = data.interfaces || [];
    if (ifaces.length >= 2) {
      ifaceBox.textContent =
        "Active Adapters Ready: " + ifaces.map((i) => `${i.name} (${i.ip})`).join("  +  ");
    } else if (ifaces.length === 1) {
      ifaceBox.textContent =
        `1 Adapter Active: ${ifaces[0].name} (${ifaces[0].ip}). Plug in phone USB Tethering alongside Wi-Fi to bond speeds!`;
    } else {
      ifaceBox.textContent = "No active network adapters detected yet.";
    }
  } catch {
    ifaceBox.textContent = "SpeedForge paired successfully.";
  }

  document.getElementById("openDashBtn").onclick = async () => {
    let dashUrl = `http://127.0.0.1:${port}/`;
    try {
      const ex = await fetch(`http://127.0.0.1:${port}/api/auth/exchange`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.timeout(2000)
      });
      if (ex.ok) {
        const data = await ex.json();
        if (data && data.code) {
          dashUrl = `http://127.0.0.1:${port}/?code=${encodeURIComponent(data.code)}`;
        }
      }
    } catch {}
    chrome.tabs.create({ url: dashUrl });
  };
}

async function checkConnection() {
  try {
    const res = await chrome.runtime.sendNativeMessage(NATIVE_HOST_NAME, { cmd: "ensure_daemon" });
    if (res && res.ok && res.token) {
      const port = Number(res.port) || 9742;
      await chrome.storage.local.set({ port, token: res.token, appMode: res.mode || "full" });
      await showReady(port, res.token, res.mode || "full");
      return true;
    }
  } catch {
    // Not installed or waiting for installer completion
  }

  const stored = await chrome.storage.local.get({ port: 9742, token: "" });
  if (stored.token) {
    try {
      await fetchInterfaces(stored.port, stored.token);
      await showReady(stored.port, stored.token, "manual");
      return true;
    } catch {
      // Offline
    }
  }

  setStatus(false, "Waiting for SpeedForge Desktop to launch...");
  return false;
}

document.getElementById("openStoreBtn").addEventListener("click", () => {
  const note = document.getElementById("dlNote");
  note.textContent = "Opening Microsoft Store — install SpeedForge, then launch it once.";
  chrome.tabs.create({ url: MICROSOFT_STORE_URL });
});

const releasesLink = document.getElementById("releasesLink");
if (releasesLink) {
  releasesLink.addEventListener("click", (e) => {
    e.preventDefault();
    chrome.tabs.create({ url: RELEASES_FALLBACK_URL });
  });
}

document.getElementById("recheckBtn").addEventListener("click", () => {
  setStatus(false, "Checking connection...");
  checkConnection();
});

document.getElementById("saveManualBtn").addEventListener("click", async () => {
  const port = Number(document.getElementById("manualPort").value) || 9742;
  const token = document.getElementById("manualToken").value.trim();
  const msg = document.getElementById("manualMsg");
  if (!token) {
    msg.style.color = "#B91C1C";
    msg.textContent = "Please paste a valid token.";
    return;
  }
  try {
    await fetchInterfaces(port, token);
    await chrome.storage.local.set({ port, token });
    await showReady(port, token, "manual");
  } catch (err) {
    msg.style.color = "#B91C1C";
    msg.textContent = `Connection failed: ${err.message}`;
  }
});

document.getElementById("openOptionsBtn").addEventListener("click", () => {
  chrome.runtime.openOptionsPage();
});

document.getElementById("closeSetupBtn").addEventListener("click", () => {
  window.close();
});

checkConnection().then((ok) => {
  if (!ok) {
    pollTimer = setInterval(checkConnection, 2000);
  }
});
