const NATIVE_HOST_NAME = "com.dualdl.host";
const MICROSOFT_STORE_URL =
  "https://apps.microsoft.com/store/detail/9NGJZV3SFHX2?cid=DevShareMCLPCS";
const DEFAULT_SETTINGS = {
  enabled: true,
  port: 9742,
  token: "",
  appMode: "full",
  mediaSnifferEnabled: false,
  streamQuality: "best",
  disabledInterfaces: []
};

let manualBoxExpanded = false;
let currentActiveTabId = null;
let currentActiveTabTitle = "";
let currentActiveTabUrl = "";
let isRefreshing = false;
let lastIfaceSig = null;

function escHtml(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function showPopupMessage(text, isError = true) {
  const box = document.getElementById("popupMsg");
  if (!box) return;
  if (!text) {
    box.style.display = "none";
    box.textContent = "";
    return;
  }
  box.style.color = isError ? "#B91C1C" : "#059669";
  box.textContent = text;
  box.style.display = "block";
}

async function tryNativePair() {
  if (!chrome.runtime?.sendNativeMessage) return null;
  try {
    const res = await chrome.runtime.sendNativeMessage(NATIVE_HOST_NAME, {
      cmd: "ensure_daemon"
    });
    if (res && res.ok && res.token) {
      const creds = {
        port: Number(res.port) || 9742,
        token: res.token,
        appMode: res.mode || "full"
      };
      await chrome.storage.local.set(creds);
      return creds;
    }
  } catch {
    // Desktop app missing or not yet registered
  }
  return null;
}

function fmtBytes(n) {
  if (!n || n <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let idx = 0;
  let val = n;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx++;
  }
  return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
}

function fmtSpeed(bps) {
  if (!bps || bps <= 0) return "0.0 MB/s";
  const mbps = (bps * 8) / 1_000_000;
  const mbs = bps / 1_000_000;
  return `${mbs.toFixed(1)} MB/s (${mbps.toFixed(1)} Mbps)`;
}

function fmtEta(job) {
  if (job.status !== "downloading") return "";
  const total = Number(job.total_size) || 0;
  const done = Number(job.completed_bytes) || 0;
  const bps = Number(job.speed_bps) || 0;
  if (total <= 0 || done >= total || bps <= 100) return "Calculating...";
  const sec = Math.max(1, Math.ceil((total - done) / bps));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) return `${h}h ${m}m left`;
  if (m > 0) return `${m}m ${s}s left`;
  return `${s}s left`;
}

async function getSettings() {
  return { ...DEFAULT_SETTINGS, ...(await chrome.storage.local.get(DEFAULT_SETTINGS)) };
}

async function apiCall(settings, path, method = "GET", body = null) {
  const headers = { Authorization: `Bearer ${settings.token}` };
  const opts = { method, headers, signal: AbortSignal.timeout(2500) };
  if (body !== null) {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(`http://127.0.0.1:${settings.port}${path}`, opts);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

function openSetupTab() {
  chrome.tabs.create({ url: chrome.runtime.getURL("setup.html") });
}

function getSelectedInterfacesPayload(ifaces, settings) {
  const disabled = new Set((settings.disabledInterfaces || []).map((x) => x.toLowerCase()));
  if (!disabled.size || !ifaces.length) return undefined;
  const chosen = ifaces.map((i) => i.name).filter((n) => !disabled.has(n.toLowerCase()));
  return chosen.length && chosen.length < ifaces.length ? chosen : undefined;
}

function showOfflineState(hasToken) {
  document.getElementById("appSetup").style.display = "block";
  document.getElementById("tokenSetup").style.display =
    manualBoxExpanded || hasToken ? "block" : "none";
  document.getElementById("addBar").style.display = "none";
  document.getElementById("toolbarRow").style.display = "none";
  document.getElementById("openDash").style.display = "none";
  document.getElementById("mediaCard").style.display = "none";
}

async function refreshTabMedia(settings) {
  const card = document.getElementById("mediaCard");
  const enableBtn = document.getElementById("enableSnifferBtn");
  const listEl = document.getElementById("mediaList");
  card.style.display = "block";

  let hasPerm = false;
  if (chrome.permissions?.contains) {
    try {
      hasPerm = await chrome.permissions.contains({ permissions: ["webRequest"] });
    } catch {}
  }

  if (!hasPerm || !settings.mediaSnifferEnabled) {
    enableBtn.style.display = "inline-block";
    listEl.innerHTML =
      '<div style="font-size:11px;color:var(--muted-foreground);">Enable Media Sniffer to detect MP4 / HLS / DASH streams on this tab, or grab all page links.</div>';
    return;
  }

  enableBtn.style.display = "none";
  if (!currentActiveTabId) {
    listEl.innerHTML = '<div style="font-size:11px;color:var(--muted-foreground);">No active tab.</div>';
    return;
  }

  try {
    const res = await chrome.runtime.sendMessage({
      cmd: "get_tab_media",
      tabId: currentActiveTabId
    });
    const items = res?.items || [];
    if (!items.length) {
      listEl.innerHTML =
        '<div style="font-size:11px;color:var(--muted-foreground);">Sniffer active — play a video on this tab to capture streams.</div>';
      return;
    }
    listEl.innerHTML = "";
    for (const item of items.slice(0, 6)) {
      const row = document.createElement("div");
      row.className = "media-item";
      const lbl = document.createElement("div");
      lbl.className = "media-label";
      lbl.title = item.url;
      const kindSpan = document.createElement("span");
      kindSpan.style.color = "var(--amber)";
      kindSpan.style.fontWeight = "600";
      kindSpan.textContent = `[${String(item.kind ?? "")}]`;
      lbl.appendChild(kindSpan);
      lbl.appendChild(document.createTextNode(` ${String(item.label ?? "")}`));
      const dlBtn = document.createElement("button");
      dlBtn.className = "primary";
      dlBtn.textContent = "Download";
      dlBtn.onclick = async () => {
        dlBtn.disabled = true;
        try {
          const s = await getSettings();
          const ifRes = await apiCall(s, "/api/interfaces").catch(() => ({ interfaces: [] }));
          await apiCall(s, "/api/downloads", "POST", {
            url: item.url,
            referer: currentActiveTabUrl || undefined,
            source: "sniffer",
            stream_quality: s.streamQuality || "best",
            allowed_interfaces: getSelectedInterfacesPayload(ifRes.interfaces || [], s),
            auto_start: true
          });
          showPopupMessage("");
          refresh();
        } catch (err) {
          showPopupMessage(`Stream queue failed: ${err.message}`);
        } finally {
          dlBtn.disabled = false;
        }
      };
      row.appendChild(lbl);
      row.appendChild(dlBtn);
      listEl.appendChild(row);
    }
  } catch {
    listEl.innerHTML = "";
  }
}

function renderAdapters(ifacesBox, ifaces, settings) {
  const modeBar = document.getElementById("modeBar");
  const disabled = new Set((settings.disabledInterfaces || []).map((x) => x.toLowerCase()));
  const enabledList = ifaces.filter((i) => !disabled.has(i.name.toLowerCase()));
  const sig = ifaces.map((i) => `${i.name}|${i.ip}|${disabled.has(i.name.toLowerCase())}`).join(",");
  if (sig === lastIfaceSig) return;
  lastIfaceSig = sig;

  if (modeBar) {
    modeBar.innerHTML = "";
    if (ifaces.length >= 2) {
      modeBar.style.display = "flex";
      const allActive = enabledList.length === ifaces.length || enabledList.length === 0;
      const addModePill = (label, active, nextDisabled) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "mode-pill" + (active ? " active" : "");
        btn.textContent = label;
        btn.onclick = async () => {
          lastIfaceSig = null;
          await chrome.storage.local.set({ disabledInterfaces: nextDisabled });
          refresh();
        };
        modeBar.appendChild(btn);
      };
      addModePill("Bonded (All)", allActive, []);
      for (const iface of ifaces) {
        const onlyThis = enabledList.length === 1 && enabledList[0].name.toLowerCase() === iface.name.toLowerCase();
        const disableOthers = ifaces
          .filter((o) => o.name.toLowerCase() !== iface.name.toLowerCase())
          .map((o) => o.name);
        addModePill(`${iface.name} only`, onlyThis, disableOthers);
      }
    } else {
      modeBar.style.display = "none";
    }
  }

  ifacesBox.innerHTML = "";
  if (!ifaces.length) {
    ifacesBox.textContent = "No active adapters detected";
    return;
  }
  for (const iface of ifaces) {
    const label = document.createElement("label");
    label.className = "iface-pill";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !disabled.has(iface.name.toLowerCase());
    cb.onchange = async () => {
      const latest = await getSettings();
      const nextDisabled = new Set((latest.disabledInterfaces || []).map((x) => x.toLowerCase()));
      if (cb.checked) {
        nextDisabled.delete(iface.name.toLowerCase());
      } else {
        const remainingOn = ifaces.filter(
          (i) => i.name.toLowerCase() !== iface.name.toLowerCase() && !nextDisabled.has(i.name.toLowerCase())
        );
        if (!remainingOn.length) {
          cb.checked = true;
          return;
        }
        nextDisabled.add(iface.name.toLowerCase());
      }
      lastIfaceSig = null;
      await chrome.storage.local.set({ disabledInterfaces: Array.from(nextDisabled) });
    };
    const span = document.createElement("span");
    span.textContent = `${iface.name} (${iface.ip})`;
    label.appendChild(cb);
    label.appendChild(span);
    ifacesBox.appendChild(label);
  }
}

async function refresh() {
  if (isRefreshing) return;
  isRefreshing = true;
  try {
    let settings = await getSettings();
    const badge = document.getElementById("statusBadge");
    const appSetup = document.getElementById("appSetup");
    const tokenSetup = document.getElementById("tokenSetup");
    const addBar = document.getElementById("addBar");
    const toolbarRow = document.getElementById("toolbarRow");
    const openDash = document.getElementById("openDash");
    const ifacesBox = document.getElementById("ifacesBox");
    const jobsList = document.getElementById("jobsList");
    const speedTotal = document.getElementById("speedTotal");

    document.getElementById("toggleEnabled").checked = Boolean(settings.enabled);
    document.getElementById("qualitySelect").value = settings.streamQuality || "best";

    if (chrome.tabs?.query && currentActiveTabId === null) {
      try {
        const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
        if (tabs[0]) {
          currentActiveTabId = tabs[0].id;
          currentActiveTabTitle = tabs[0].title || "";
          currentActiveTabUrl = tabs[0].url || "";
        }
      } catch {}
    }

    let healthy = false;
    try {
      const h = await fetch(`http://127.0.0.1:${settings.port}/api/health`, {
        signal: AbortSignal.timeout(900)
      });
      healthy = h.ok;
    } catch {
      healthy = false;
    }

    if (!healthy || !settings.token) {
      const paired = await tryNativePair();
      if (paired) {
        settings = { ...settings, ...paired };
        healthy = true;
      }
    }

    if (!healthy) {
      badge.textContent = "Offline";
      badge.className = "badge offline";
      lastIfaceSig = null;
      showOfflineState(Boolean(settings.token));
      ifacesBox.textContent = "";
      jobsList.innerHTML = "";
      speedTotal.textContent = "Offline";
      speedTotal.className = "speed-readout";
      return;
    }

    if (!settings.token) {
      badge.textContent = "Setup Needed";
      badge.className = "badge offline";
      lastIfaceSig = null;
      showOfflineState(false);
      ifacesBox.textContent = "Background engine online — complete pairing via Setup Guide or paste token.";
      return;
    }

    try {
      let fetchAll;
      try {
        fetchAll = await Promise.all([
          apiCall(settings, "/api/interfaces"),
          apiCall(settings, "/api/downloads"),
          apiCall(settings, "/api/settings").catch(() => null)
        ]);
      } catch (firstErr) {
        if (String(firstErr).includes("HTTP 401")) {
          const paired = await tryNativePair();
          if (paired) {
            settings = { ...settings, ...paired };
            fetchAll = await Promise.all([
              apiCall(settings, "/api/interfaces"),
              apiCall(settings, "/api/downloads"),
              apiCall(settings, "/api/settings").catch(() => null)
            ]);
          } else {
            throw firstErr;
          }
        } else {
          throw firstErr;
        }
      }
      const [ifRes, dlRes, cfgRes] = fetchAll;

      badge.textContent = "Online";
      badge.className = "badge online";
      appSetup.style.display = "none";
      tokenSetup.style.display = "none";
      addBar.style.display = "flex";
      toolbarRow.style.display = "flex";
      openDash.style.display = "inline";
      openDash.onclick = async (e) => {
        e.preventDefault();
        try {
          const showResp = await fetch(`http://127.0.0.1:${settings.port}/api/show-window`, {
            method: "POST",
            headers: { Authorization: `Bearer ${settings.token}` },
            signal: AbortSignal.timeout(1500)
          });
          if (showResp.ok) {
            const showData = await showResp.json();
            if (showData && showData.shown) {
              showPopupMessage("Opened SpeedForge.", false);
              return;
            }
          }
        } catch {}
        let dashUrl = `http://127.0.0.1:${settings.port}/`;
        try {
          const ex = await fetch(`http://127.0.0.1:${settings.port}/api/auth/exchange`, {
            method: "POST",
            headers: { Authorization: `Bearer ${settings.token}` },
            signal: AbortSignal.timeout(2000)
          });
          if (ex.ok) {
            const data = await ex.json();
            if (data && data.code) {
              dashUrl = `http://127.0.0.1:${settings.port}/?code=${encodeURIComponent(data.code)}`;
            }
          }
        } catch {}
        chrome.tabs.create({ url: dashUrl });
      };

      const hint = document.getElementById("saveDirHint");
      if (cfgRes?.settings?.default_download_dir) {
        const folder = cfgRes.settings.default_download_dir;
        const shortFolder = folder.length > 32 ? "..." + folder.slice(-29) : folder;
        const schedTag = cfgRes.settings.schedule_enabled
          ? ` • Night: ${cfgRes.settings.schedule_window}`
          : "";
        hint.textContent = `Save to: ${shortFolder}${schedTag}`;
        hint.title = folder;
      }

      const ifaces = ifRes.interfaces || [];
      renderAdapters(ifacesBox, ifaces, settings);
      await refreshTabMedia(settings);

      const jobs = dlRes.jobs || [];
      const totalBps = jobs
        .filter((j) => j.status === "downloading")
        .reduce((acc, j) => acc + (j.speed_bps || 0), 0);
      speedTotal.textContent = fmtSpeed(totalBps);
      speedTotal.className = totalBps > 0 ? "speed-readout active" : "speed-readout";

      if (!jobs.length) {
        jobsList.innerHTML =
          '<div class="empty">No downloads yet. Paste a URL above or click a download link in your browser.</div>';
        return;
      }

      jobsList.innerHTML = "";
      for (const job of jobs) {
        const card = document.createElement("div");
        card.className = "job";

        const splitParts = Object.entries(job.interfaces || {}).map(
          ([name, st]) => `${name}: ${fmtBytes(st.bytes)} (${fmtSpeed(st.bps)})`
        );
        const safePct = Math.max(0, Math.min(100, Number(job.progress_pct) || 0));
        const rawTitle = String(job.filename || job.url || "");
        const rawStatus = String(job.status || "");

        const top = document.createElement("div");
        top.className = "job-top";
        const nameEl = document.createElement("div");
        nameEl.className = "job-name";
        nameEl.title = rawTitle;
        nameEl.textContent = rawTitle;
        const statusEl = document.createElement("div");
        statusEl.className = `job-status ${rawStatus}`;
        statusEl.textContent = rawStatus;
        top.appendChild(nameEl);
        top.appendChild(statusEl);
        card.appendChild(top);

        const barBg = document.createElement("div");
        barBg.className = "bar-bg";
        const barFill = document.createElement("div");
        barFill.className = `bar-fill ${job.status === "completed" ? "done" : ""}`;
        barFill.style.width = `${safePct}%`;
        barBg.appendChild(barFill);
        card.appendChild(barBg);

        const meta = document.createElement("div");
        meta.className = "job-meta";
        const sizeSpan = document.createElement("span");
        sizeSpan.textContent = `${fmtBytes(job.completed_bytes)} / ${job.total_size ? fmtBytes(job.total_size) : "?"} (${safePct}%)`;
        const spdSpan = document.createElement("span");
        const eta = fmtEta(job);
        spdSpan.textContent =
          job.status === "downloading"
            ? `${fmtSpeed(job.speed_bps)}${eta ? ` | ETA: ${eta}` : ""}`
            : "";
        meta.appendChild(sizeSpan);
        meta.appendChild(spdSpan);
        card.appendChild(meta);

        if (splitParts.length) {
          const splitEl = document.createElement("div");
          splitEl.className = "iface-split mono";
          splitEl.textContent = splitParts.join(" | ");
          card.appendChild(splitEl);
        }
        if (job.error) {
          const errEl = document.createElement("div");
          errEl.className = "iface-split";
          errEl.style.color = "#B91C1C";
          errEl.style.fontWeight = "500";
          errEl.textContent = String(job.error);
          card.appendChild(errEl);
        }

        const actions = document.createElement("div");
        actions.className = "job-actions";
        card.appendChild(actions);
        const addBtn = (label, fn) => {
          const b = document.createElement("button");
          b.textContent = label;
          b.onclick = async () => {
            b.disabled = true;
            try {
              await fn();
              refresh();
            } finally {
              b.disabled = false;
            }
          };
          actions.appendChild(b);
        };

        if (job.status === "awaiting_save") {
          addBtn("Start Here", () =>
            apiCall(settings, `/api/downloads/${job.id}/confirm`, "POST", { start_now: true })
          );
        }
        if (job.status === "waiting_schedule") {
          addBtn("Start Now", () =>
            apiCall(settings, `/api/downloads/${job.id}/resume`, "POST")
          );
        }
        if (job.status === "downloading" || job.status === "queued" || job.status === "waiting_schedule") {
          addBtn("Pause", () => apiCall(settings, `/api/downloads/${job.id}/pause`, "POST"));
        }
        if (job.status === "paused" || job.status === "failed") {
          addBtn("Resume", () => apiCall(settings, `/api/downloads/${job.id}/resume`, "POST"));
        }
        if (job.status === "completed") {
          addBtn("Open Folder", () =>
            apiCall(settings, `/api/downloads/${job.id}/open-folder`, "POST")
          );
        }
        if (
          job.status === "downloading" ||
          job.status === "queued" ||
          job.status === "paused" ||
          job.status === "awaiting_save" ||
          job.status === "waiting_schedule"
        ) {
          addBtn("Cancel", () => apiCall(settings, `/api/downloads/${job.id}/cancel`, "POST"));
        } else {
          addBtn("Remove", () => apiCall(settings, `/api/downloads/${job.id}`, "DELETE"));
        }

        jobsList.appendChild(card);
      }
    } catch {
      badge.textContent = "Auth Error";
      badge.className = "badge offline";
      lastIfaceSig = null;
      manualBoxExpanded = true;
      showOfflineState(true);
      ifacesBox.textContent = "Token rejected — open SpeedForge Setup Guide or update token below.";
    }
  } finally {
    isRefreshing = false;
  }
}

document.getElementById("toggleEnabled").addEventListener("change", async (e) => {
  await chrome.storage.local.set({ enabled: e.target.checked });
});

document.getElementById("qualitySelect").addEventListener("change", async (e) => {
  await chrome.storage.local.set({ streamQuality: e.target.value });
});

document.getElementById("openSetupBtn").addEventListener("click", openSetupTab);

document.getElementById("openStorePopupBtn").addEventListener("click", () => {
  chrome.tabs.create({ url: MICROSOFT_STORE_URL });
});

document.getElementById("toggleManualLink").addEventListener("click", (e) => {
  e.preventDefault();
  manualBoxExpanded = !manualBoxExpanded;
  document.getElementById("tokenSetup").style.display = manualBoxExpanded ? "block" : "none";
});

document.getElementById("saveQuickToken").addEventListener("click", async () => {
  const val = document.getElementById("quickToken").value.trim();
  if (val) {
    await chrome.storage.local.set({ token: val });
    manualBoxExpanded = false;
    refresh();
  }
});

document.getElementById("quickAddBtn").addEventListener("click", async () => {
  const btn = document.getElementById("quickAddBtn");
  const inp = document.getElementById("quickUrl");
  const rawUrl = inp.value.trim();
  if (!rawUrl) {
    showPopupMessage("Please enter a URL first.");
    return;
  }
  const settings = await getSettings();
  btn.disabled = true;
  try {
    const ifRes = await apiCall(settings, "/api/interfaces").catch(() => ({ interfaces: [] }));
    await apiCall(settings, "/api/downloads", "POST", {
      url: rawUrl,
      source: "extension",
      stream_quality: settings.streamQuality || "best",
      allowed_interfaces: getSelectedInterfacesPayload(ifRes.interfaces || [], settings),
      auto_start: true
    });
    inp.value = "";
    showPopupMessage("");
    refresh();
  } catch (err) {
    showPopupMessage(`Add failed: ${err.message}`);
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("enableSnifferBtn").addEventListener("click", async () => {
  let granted = true;
  if (chrome.permissions?.request) {
    try {
      granted = await chrome.permissions.request({ permissions: ["webRequest"] });
    } catch {
      granted = false;
    }
  }
  if (granted) {
    await chrome.storage.local.set({ mediaSnifferEnabled: true });
    chrome.runtime.sendMessage({ cmd: "enable_sniffer" }).catch(() => {});
    refresh();
  }
});

document.getElementById("grabLinksBtn").addEventListener("click", async () => {
  if (chrome.permissions?.request) {
    try {
      await chrome.permissions.request({ permissions: ["scripting"] });
    } catch {}
  }
  const q = `tabId=${encodeURIComponent(String(currentActiveTabId || ""))}&title=${encodeURIComponent(currentActiveTabTitle)}`;
  chrome.tabs.create({ url: chrome.runtime.getURL(`batch.html?${q}`) });
});

document.getElementById("pauseAllBtn").addEventListener("click", async () => {
  const btn = document.getElementById("pauseAllBtn");
  const settings = await getSettings();
  btn.disabled = true;
  try {
    const dlRes = await apiCall(settings, "/api/downloads");
    for (const j of dlRes.jobs || []) {
      if (j.status === "downloading" || j.status === "queued" || j.status === "waiting_schedule") {
        await apiCall(settings, `/api/downloads/${j.id}/pause`, "POST");
      }
    }
    refresh();
  } catch {}
  finally {
    btn.disabled = false;
  }
});

document.getElementById("clearDoneBtn").addEventListener("click", async () => {
  const btn = document.getElementById("clearDoneBtn");
  const settings = await getSettings();
  btn.disabled = true;
  try {
    const dlRes = await apiCall(settings, "/api/downloads");
    for (const j of dlRes.jobs || []) {
      if (j.status === "completed" || j.status === "cancelled" || j.status === "failed") {
        await apiCall(settings, `/api/downloads/${j.id}`, "DELETE");
      }
    }
    refresh();
  } catch {}
  finally {
    btn.disabled = false;
  }
});

document.getElementById("openOptions").addEventListener("click", (e) => {
  e.preventDefault();
  chrome.runtime.openOptionsPage();
});

refresh();
setInterval(refresh, 800);
