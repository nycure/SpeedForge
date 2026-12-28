const NATIVE_HOST_NAME = "com.dualdl.host";
const MICROSOFT_STORE_URL =
  "https://apps.microsoft.com/detail/9NGJZV3SFHX2";
const DEFAULT_SETTINGS = {
  enabled: true,
  port: 9742,
  token: "",
  appMode: "full",
  mediaSnifferEnabled: false,
  streamQuality: "best",
  disabledInterfaces: []
};

const STATUS_LABELS = {
  downloading: "Downloading",
  completed: "Done",
  paused: "Paused",
  failed: "Failed",
  queued: "Waiting",
  awaiting_save: "Pick folder",
  waiting_schedule: "Scheduled",
  cancelled: "Cancelled"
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

function friendlyStatus(status) {
  const key = String(status || "").toLowerCase();
  return STATUS_LABELS[key] || key.replace(/_/g, " ");
}

function friendlyError(err) {
  const msg = String(err?.message || err || "");
  if (/401/.test(msg)) {
    return "Connection needs a refresh — open SpeedForge once and click Retry.";
  }
  if (/failed to fetch|abort|timeout|network/i.test(msg)) {
    return "Can't reach SpeedForge — make sure the app is open.";
  }
  const httpJson = msg.match(/^HTTP \d+:\s*(\{.*\})$/s);
  if (httpJson) {
    try {
      const parsed = JSON.parse(httpJson[1]);
      if (parsed && parsed.error) return String(parsed.error);
    } catch {}
  }
  return msg.replace(/^HTTP \d+:\s*/, "") || "Something went wrong.";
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
  if (!resp.ok) {
    const raw = await resp.text().catch(() => "");
    throw new Error(raw ? `HTTP ${resp.status}: ${raw}` : `HTTP ${resp.status}`);
  }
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

function showOfflineState(hasToken, isAuthError = false) {
  const heading = document.getElementById("setupHeading");
  const body = document.getElementById("setupBody");
  const storeBtn = document.getElementById("openStorePopupBtn");
  const retryBtn = document.getElementById("retryConnBtn");

  if (isAuthError) {
    heading.textContent = "Connection needs a quick refresh";
    body.textContent = "Open SpeedForge once, then click Retry. You shouldn't need to enter a token manually.";
    storeBtn.style.display = "none";
    retryBtn.className = "primary";
  } else if (hasToken) {
    heading.textContent = "SpeedForge isn't running right now";
    body.textContent = "Open SpeedForge from your Start Menu to speed up downloads, then click Retry.";
    storeBtn.style.display = "none";
    retryBtn.className = "primary";
  } else {
    heading.textContent = "Get SpeedForge for Windows";
    body.textContent = "Install the free SpeedForge app from the Microsoft Store to combine Wi-Fi + 5G speeds — zero warnings, auto-connects.";
    storeBtn.style.display = "inline-block";
    retryBtn.className = "";
  }

  document.getElementById("appSetup").style.display = "block";
  // Never auto-open the scary token box just because the app is closed
  document.getElementById("tokenSetup").style.display = manualBoxExpanded ? "block" : "none";
  document.getElementById("modeBar").style.display = "none";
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
      '<div style="font-size:11px;color:var(--muted-foreground);">Click Detect Videos to grab MP4 / streams on this tab, or save multiple links at once.</div>';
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
        '<div style="font-size:11px;color:var(--muted-foreground);">Video detection active — play a video on this tab to capture it.</div>';
      return;
    }
    const sig = items.slice(0, 6).map((x) => `${x.kind}|${x.url}`).join("\n");
    if (listEl.dataset.mediaSig === sig) return;
    listEl.dataset.mediaSig = sig;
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
          showPopupMessage(friendlyError(err));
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

function renderAdapters(ifaces, settings) {
  const modeBar = document.getElementById("modeBar");
  if (!modeBar) return;
  const disabled = new Set((settings.disabledInterfaces || []).map((x) => x.toLowerCase()));
  const enabledList = ifaces.filter((i) => !disabled.has(i.name.toLowerCase()));
  const sig = ifaces.map((i) => `${i.name}|${i.ip}|${disabled.has(i.name.toLowerCase())}`).join(",");
  if (sig === lastIfaceSig) return;
  lastIfaceSig = sig;

  modeBar.innerHTML = "";
  modeBar.style.display = "flex";
  if (!ifaces.length) {
    const tip = document.createElement("span");
    tip.className = "single-tip";
    tip.textContent = "No active internet connections detected yet.";
    modeBar.appendChild(tip);
    return;
  }

  if (ifaces.length === 1) {
    const pill = document.createElement("span");
    pill.className = "mode-pill active";
    pill.title = `${ifaces[0].name} (${ifaces[0].ip})`;
    pill.textContent = `${friendlyAdapterName(ifaces[0].name)} active`;
    modeBar.appendChild(pill);
    const tip = document.createElement("span");
    tip.className = "single-tip";
    tip.textContent = "+ Plug in phone USB tethering to boost speed";
    modeBar.appendChild(tip);
    return;
  }

  const allActive = enabledList.length === ifaces.length || enabledList.length === 0;
  const addModePill = (label, title, active, nextDisabled) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "mode-pill" + (active ? " active" : "");
    btn.textContent = label;
    btn.title = title;
    btn.setAttribute("aria-pressed", String(active));
    btn.onclick = async () => {
      lastIfaceSig = null;
      await chrome.storage.local.set({ disabledInterfaces: nextDisabled });
      refresh();
    };
    modeBar.appendChild(btn);
  };
  addModePill("All Links", "Combine all active internet connections", allActive, []);
  const seenLabels = new Map();
  for (const iface of ifaces) {
    const base = friendlyAdapterName(iface.name);
    const count = (seenLabels.get(base) || 0) + 1;
    seenLabels.set(base, count);
    const label = count > 1 ? `${base} ${count}` : base;
    const onlyThis =
      enabledList.length === 1 && enabledList[0].name.toLowerCase() === iface.name.toLowerCase();
    const disableOthers = ifaces
      .filter((o) => o.name.toLowerCase() !== iface.name.toLowerCase())
      .map((o) => o.name);
    addModePill(label, `${iface.name} (${iface.ip})`, onlyThis, disableOthers);
  }
}

function buildJobStructSig(job) {
  return [
    String(job.status || ""),
    String(job.error || ""),
    Object.keys(job.interfaces || {}).sort().join(",")
  ].join("\u001f");
}

function buildJobCard(job, settings, structSig) {
  const card = document.createElement("div");
  card.className = "job";
  card.dataset.jobId = String(job.id);
  card.dataset.structSig = structSig;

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
  statusEl.textContent = friendlyStatus(rawStatus);
  top.appendChild(nameEl);
  top.appendChild(statusEl);
  card.appendChild(top);

  const barBg = document.createElement("div");
  barBg.className = "bar-bg";
  const barFill = document.createElement("div");
  barFill.className = `bar-fill ${rawStatus === "completed" ? "done" : ""}`;
  barFill.style.width = `${safePct}%`;
  barBg.appendChild(barFill);
  card.appendChild(barBg);

  const meta = document.createElement("div");
  meta.className = "job-meta";
  const sizeSpan = document.createElement("span");
  sizeSpan.dataset.field = "size";
  sizeSpan.textContent = `${fmtBytes(job.completed_bytes)} / ${job.total_size ? fmtBytes(job.total_size) : "?"} (${safePct}%)`;
  const spdSpan = document.createElement("span");
  spdSpan.dataset.field = "speed";
  const eta = fmtEta(job);
  spdSpan.textContent =
    rawStatus === "downloading"
      ? `${fmtSpeed(job.speed_bps)}${eta ? ` · ${eta}` : ""}`
      : "";
  meta.appendChild(sizeSpan);
  meta.appendChild(spdSpan);
  card.appendChild(meta);

  const splitParts = Object.entries(job.interfaces || {})
    .sort((a, b) => a[0].localeCompare(b[0]))
    .map(([name, st]) => `${friendlyAdapterName(name)}: ${fmtBytes(st.bytes)} (${fmtSpeed(st.bps)})`);
  const splitEl = document.createElement("div");
  splitEl.className = "iface-split mono";
  splitEl.dataset.field = "split";
  splitEl.style.display = splitParts.length ? "block" : "none";
  splitEl.textContent = splitParts.join("  |  ");
  card.appendChild(splitEl);

  if (job.error) {
    const errEl = document.createElement("div");
    errEl.className = "iface-split";
    errEl.style.color = "#B91C1C";
    errEl.style.fontWeight = "500";
    errEl.textContent = friendlyError(job.error);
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
      } catch (err) {
        showPopupMessage(friendlyError(err));
      } finally {
        b.disabled = false;
      }
    };
    actions.appendChild(b);
  };

  if (rawStatus === "awaiting_save") {
    addBtn("Start Here", () =>
      apiCall(settings, `/api/downloads/${job.id}/confirm`, "POST", { start_now: true })
    );
  }
  if (rawStatus === "waiting_schedule") {
    addBtn("Start Now", () =>
      apiCall(settings, `/api/downloads/${job.id}/resume`, "POST")
    );
  }
  if (rawStatus === "downloading" || rawStatus === "queued" || rawStatus === "waiting_schedule") {
    addBtn("Pause", () => apiCall(settings, `/api/downloads/${job.id}/pause`, "POST"));
  }
  if (rawStatus === "paused" || rawStatus === "failed") {
    addBtn("Resume", () => apiCall(settings, `/api/downloads/${job.id}/resume`, "POST"));
  }
  if (rawStatus === "completed") {
    addBtn("Open Folder", () =>
      apiCall(settings, `/api/downloads/${job.id}/open-folder`, "POST")
    );
  }
  if (
    rawStatus === "downloading" ||
    rawStatus === "queued" ||
    rawStatus === "paused" ||
    rawStatus === "awaiting_save" ||
    rawStatus === "waiting_schedule"
  ) {
    addBtn("Cancel", () => apiCall(settings, `/api/downloads/${job.id}/cancel`, "POST"));
  } else {
    addBtn("Remove", () => apiCall(settings, `/api/downloads/${job.id}`, "DELETE"));
  }

  return card;
}

function patchJobCardInPlace(card, job) {
  const safePct = Math.max(0, Math.min(100, Number(job.progress_pct) || 0));
  const rawTitle = String(job.filename || job.url || "");
  const nameEl = card.querySelector(".job-name");
  if (nameEl && nameEl.textContent !== rawTitle) {
    nameEl.textContent = rawTitle;
    nameEl.title = rawTitle;
  }
  const fill = card.querySelector(".bar-fill");
  if (fill) {
    const nextW = `${safePct}%`;
    if (fill.style.width !== nextW) fill.style.width = nextW;
  }
  const sizeEl = card.querySelector('[data-field="size"]');
  if (sizeEl) {
    const txt = `${fmtBytes(job.completed_bytes)} / ${job.total_size ? fmtBytes(job.total_size) : "?"} (${safePct}%)`;
    if (sizeEl.textContent !== txt) sizeEl.textContent = txt;
  }
  const spdEl = card.querySelector('[data-field="speed"]');
  if (spdEl) {
    const eta = fmtEta(job);
    const txt =
      job.status === "downloading"
        ? `${fmtSpeed(job.speed_bps)}${eta ? ` · ${eta}` : ""}`
        : "";
    if (spdEl.textContent !== txt) spdEl.textContent = txt;
  }
  const splitEl = card.querySelector('[data-field="split"]');
  if (splitEl) {
    const splitParts = Object.entries(job.interfaces || {})
      .sort((a, b) => a[0].localeCompare(b[0]))
      .map(([name, st]) => `${friendlyAdapterName(name)}: ${fmtBytes(st.bytes)} (${fmtSpeed(st.bps)})`);
    const txt = splitParts.join("  |  ");
    if (splitEl.textContent !== txt) splitEl.textContent = txt;
    splitEl.style.display = splitParts.length ? "block" : "none";
  }
}

function renderJobsList(jobsList, jobs, settings) {
  if (!jobs.length) {
    if (jobsList.dataset.emptyState !== "1") {
      jobsList.innerHTML =
        '<div class="empty">Click any download link normally — SpeedForge speeds it up automatically.<br />Or paste a link above.</div>';
      jobsList.dataset.emptyState = "1";
    }
    return;
  }

  if (jobsList.dataset.emptyState) {
    jobsList.innerHTML = "";
    delete jobsList.dataset.emptyState;
  }

  const existing = new Map();
  for (const child of jobsList.children) {
    if (child.dataset && child.dataset.jobId) {
      existing.set(child.dataset.jobId, child);
    }
  }
  const keepIds = new Set(jobs.map((j) => String(j.id)));
  for (const [id, el] of existing.entries()) {
    if (!keepIds.has(id)) {
      el.remove();
      existing.delete(id);
    }
  }

  let cursor = jobsList.firstElementChild;
  for (const job of jobs) {
    const id = String(job.id);
    const sig = buildJobStructSig(job);
    let card = existing.get(id);
    if (!card) {
      card = buildJobCard(job, settings, sig);
      jobsList.insertBefore(card, cursor);
    } else if (card.dataset.structSig !== sig) {
      const replacement = buildJobCard(job, settings, sig);
      jobsList.replaceChild(replacement, card);
      if (cursor === card) cursor = replacement;
      card = replacement;
    } else {
      patchJobCardInPlace(card, job);
    }
    if (card !== cursor) {
      jobsList.insertBefore(card, cursor);
    } else {
      cursor = cursor.nextElementSibling;
    }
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
      showOfflineState(Boolean(settings.token), false);
      jobsList.innerHTML = "";
      delete jobsList.dataset.emptyState;
      speedTotal.textContent = "Offline";
      speedTotal.className = "speed-readout";
      return;
    }

    if (!settings.token) {
      badge.textContent = "Setup Needed";
      badge.className = "badge offline";
      lastIfaceSig = null;
      showOfflineState(false, false);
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

      badge.textContent = "Ready";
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
          ? ` · Schedule: ${cfgRes.settings.schedule_window}`
          : "";
        hint.textContent = `Save to: ${shortFolder}${schedTag}`;
        hint.title = folder;
      }

      const ifaces = ifRes.interfaces || [];
      renderAdapters(ifaces, settings);
      await refreshTabMedia(settings);

      const jobs = dlRes.jobs || [];
      const totalBps = jobs
        .filter((j) => j.status === "downloading")
        .reduce((acc, j) => acc + (j.speed_bps || 0), 0);
      speedTotal.textContent = fmtSpeed(totalBps);
      speedTotal.className = totalBps > 0 ? "speed-readout active" : "speed-readout";

      renderJobsList(jobsList, jobs, settings);
    } catch {
      badge.textContent = "Reconnect";
      badge.className = "badge error";
      lastIfaceSig = null;
      showOfflineState(true, true);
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

let wakePollTimer = null;

function triggerSpeedForgeProtocol() {
  try {
    const a = document.createElement("a");
    a.href = "speedforge://start";
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    a.remove();
  } catch {}
}

document.getElementById("openSpeedForgeBtn").addEventListener("click", () => {
  showPopupMessage("Opening SpeedForge...", "ok");
  triggerSpeedForgeProtocol();
  if (wakePollTimer) clearInterval(wakePollTimer);
  let tries = 0;
  wakePollTimer = setInterval(async () => {
    tries += 1;
    await refresh();
    const badge = document.getElementById("statusBadge");
    if ((badge && badge.className.includes("online")) || tries >= 10) {
      clearInterval(wakePollTimer);
      wakePollTimer = null;
    }
  }, 1000);
});

document.getElementById("openStorePopupBtn").addEventListener("click", () => {
  chrome.tabs.create({ url: MICROSOFT_STORE_URL });
});

document.getElementById("retryConnBtn").addEventListener("click", () => {
  showPopupMessage("");
  lastIfaceSig = null;
  refresh();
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
    showPopupMessage("Please paste a download link first.");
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
    showPopupMessage(friendlyError(err));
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
