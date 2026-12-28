const NATIVE_HOST_NAME = "com.dualdl.host";
const MICROSOFT_STORE_URL =
  "https://apps.microsoft.com/detail/9NGJZV3SFHX2";
const RELEASES_FALLBACK_URL = "https://github.com/nycure/SpeedForge/releases/latest";

let pollTimer = null;

function setStatus(connected, text) {
  const dot = document.getElementById("statusDot");
  const label = document.getElementById("statusText");
  dot.className = connected ? "dot ok" : "dot";
  label.textContent = text;
}

function setStepperState(stage) {
  const s1 = document.getElementById("stepNode1");
  const s2 = document.getElementById("stepNode2");
  const s3 = document.getElementById("stepNode3");
  if (!s1 || !s2 || !s3) return;
  for (const el of [s1, s2, s3]) el.classList.remove("active", "done");
  if (stage === 1) {
    s1.classList.add("active");
  } else if (stage === 2) {
    s1.classList.add("done");
    s2.classList.add("active");
  } else {
    s1.classList.add("done");
    s2.classList.add("done");
    s3.classList.add("done");
  }
}

function friendlyAdapterName(name) {
  const raw = String(name || "").trim();
  if (/rndis|usb|tether|android|iphone|cellular|mobile|5g|4g|lte/i.test(raw)) {
    return "Phone USB";
  }
  if (/wi-?fi|wlan|wireless/i.test(raw)) {
    return "Wi-Fi";
  }
  return raw || "Connection";
}

function friendlySetupError(err) {
  const msg = String(err?.message || err || "");
  if (/401/.test(msg)) {
    return "Connection token didn't match. Open SpeedForge once, then click Check Connection Now.";
  }
  if (/failed to fetch|abort|timeout|network/i.test(msg)) {
    return "Can't reach SpeedForge yet — make sure the app is open, then try again.";
  }
  return msg || "Could not connect yet.";
}

async function fetchInterfaces(port, token) {
  const resp = await fetch(`http://127.0.0.1:${port}/api/interfaces`, {
    headers: { Authorization: `Bearer ${token}` },
    signal: AbortSignal.timeout(2000),
  });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

async function showReady(port, token) {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  setStatus(true, "SpeedForge Connected & Online");
  setStepperState(3);
  document.getElementById("setupSection").style.display = "none";
  document.getElementById("readySection").style.display = "block";
  document.getElementById("modeNote").textContent = "Connected to SpeedForge Desktop";

  const ifaceBox = document.getElementById("ifaceList");
  const usbCard = document.getElementById("usbDiagramCard");
  const usbTitle = document.getElementById("usbDiagramTitle");
  try {
    const data = await fetchInterfaces(port, token);
    const ifaces = data.interfaces || [];
    if (ifaces.length >= 2) {
      const names = ifaces.map((i) => friendlyAdapterName(i.name)).join(" + ");
      ifaceBox.textContent = `${ifaces.length} connections ready: ${names}. Downloads will automatically combine both speeds!`;
      if (usbCard) usbCard.classList.remove("highlight");
      if (usbTitle) usbTitle.textContent = "How SpeedForge Combines Your Connections";
    } else if (ifaces.length === 1) {
      ifaceBox.textContent = `1 connection active right now (${friendlyAdapterName(ifaces[0].name)}). Plug in phone USB Tethering below to boost speed!`;
      if (usbCard) usbCard.classList.add("highlight");
      if (usbTitle) usbTitle.textContent = "Ready for a Speed Boost? Add Phone USB Tethering";
    } else {
      ifaceBox.textContent = "No active internet connections detected yet.";
    }
  } catch {
    ifaceBox.textContent = "SpeedForge connected successfully.";
  }

  document.getElementById("openDashBtn").onclick = async () => {
    try {
      const showResp = await fetch(`http://127.0.0.1:${port}/api/show-window`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.timeout(1500),
      });
      if (showResp.ok) {
        const showData = await showResp.json();
        if (showData && showData.shown) return;
      }
    } catch {}
    let dashUrl = `http://127.0.0.1:${port}/`;
    try {
      const ex = await fetch(`http://127.0.0.1:${port}/api/auth/exchange`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.timeout(2000),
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
      await showReady(port, res.token);
      return true;
    }
  } catch {
    // Not installed yet or waiting for first launch
  }

  const stored = await chrome.storage.local.get({ port: 9742, token: "" });
  if (stored.token) {
    try {
      await fetchInterfaces(stored.port, stored.token);
      await showReady(stored.port, stored.token);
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
  setStepperState(2);
  note.textContent = "Opening Microsoft Store — install SpeedForge, then open it once. This page connects automatically.";
  chrome.tabs.create({ url: MICROSOFT_STORE_URL });
});

const releasesLink = document.getElementById("releasesLink");
if (releasesLink) {
  releasesLink.addEventListener("click", (e) => {
    e.preventDefault();
    setStepperState(2);
    chrome.tabs.create({ url: RELEASES_FALLBACK_URL });
  });
}

document.getElementById("openProtocolBtn").addEventListener("click", () => {
  setStepperState(2);
  setStatus(false, "Opening SpeedForge...");
  try {
    const a = document.createElement("a");
    a.href = "speedforge://start";
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    a.remove();
  } catch {}
  let tries = 0;
  const quickPoll = setInterval(async () => {
    tries += 1;
    const ok = await checkConnection();
    if (ok || tries >= 10) clearInterval(quickPoll);
  }, 1000);
});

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
    msg.textContent = "Please paste a valid connection token.";
    return;
  }
  try {
    await fetchInterfaces(port, token);
    await chrome.storage.local.set({ port, token });
    await showReady(port, token);
  } catch (err) {
    msg.style.color = "#B91C1C";
    msg.textContent = friendlySetupError(err);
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
    setStepperState(1);
    pollTimer = setInterval(checkConnection, 2000);
  }
});
