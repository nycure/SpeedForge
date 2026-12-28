const NATIVE_HOST_NAME = "com.dualdl.host";
const MEDIA_URL_RE = /\.(?:m3u8|mpd|mp4|webm|mov|mkv|mp3|m4a)(?:$|[?#])/i;

const DEFAULT_SETTINGS = {
  enabled: true,
  port: 9742,
  token: "",
  appMode: "full",
  minSizeMb: 2,
  mediaSnifferEnabled: false,
  streamQuality: "best",
  disabledInterfaces: [],
  forwardCookies: true,
  excludedDomains: ["localhost", "127.0.0.1", "::1", "[::1]"],
  excludedExts: ["html", "htm", "crx", "xpi", "txt", "svg"]
};

const tabMediaCache = new Map();
const tabMediaLocks = new Map();
const tabsWithBadgeOverride = new Set();
let lastGlobalSpeedText = "";
let webRequestHooked = false;
let mediaSnifferEnabledCache = false;
let mediaSnifferSettingLoaded = false;
let snifferPermittedCache = false;

async function hydrateSessionMediaState() {
  if (!chrome.storage?.session) return;
  try {
    const all = await chrome.storage.session.get(null);
    for (const [k, v] of Object.entries(all || {})) {
      if (k.startsWith("media_") && Array.isArray(v)) {
        const tid = Number(k.slice(6));
        if (Number.isFinite(tid) && tid >= 0 && v.length > 0 && !tabMediaCache.has(tid)) {
          tabMediaCache.set(tid, v);
          tabsWithBadgeOverride.add(tid);
        }
      }
    }
  } catch {}
}

async function getSettings() {
  const stored = await chrome.storage.local.get(DEFAULT_SETTINGS);
  return { ...DEFAULT_SETTINGS, ...stored };
}

async function ensureDaemonViaNativeHost() {
  if (!chrome.runtime?.sendNativeMessage) {
    return { ok: false, reason: "unsupported" };
  }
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
      return { ok: true, credentials: creds };
    }
    return { ok: false, reason: "daemon_error", error: res?.error || "Failed to start daemon" };
  } catch (err) {
    const msg = String(err?.message || err || "").toLowerCase();
    const notInstalled =
      msg.includes("not found") ||
      msg.includes("specified native messaging host") ||
      msg.includes("exited");
    return {
      ok: false,
      reason: notInstalled ? "not_installed" : "error",
      error: msg
    };
  }
}

function getExtensionFromUrl(urlStr, filename) {
  const candidate = filename || (() => {
    try {
      return new URL(urlStr).pathname.split("/").pop() || "";
    } catch {
      return "";
    }
  })();
  const dot = candidate.lastIndexOf(".");
  return dot >= 0 ? candidate.slice(dot + 1).toLowerCase() : "";
}

function isPrivateOrLocalHost(rawHost) {
  const host = String(rawHost || "").toLowerCase().replace(/^\[|\]$/g, "");
  if (!host || host === "localhost" || host === "::1" || host === "0.0.0.0") return true;
  if (/^127\./.test(host)) return true;
  if (/^10\./.test(host)) return true;
  if (/^192\.168\./.test(host)) return true;
  if (/^169\.254\./.test(host)) return true;
  const m172 = host.match(/^172\.(\d{1,3})\./);
  if (m172) {
    const second = Number(m172[1]);
    if (second >= 16 && second <= 31) return true;
  }
  return false;
}

function isExcludedDomain(urlStr, excludedDomains) {
  try {
    const host = new URL(urlStr).hostname.toLowerCase();
    if (isPrivateOrLocalHost(host)) return true;
    return excludedDomains.some((d) => {
      const clean = d.trim().toLowerCase();
      return clean && (host === clean || host.endsWith("." + clean));
    });
  } catch {
    return true;
  }
}

function sanitizeReferer(referer, targetUrl) {
  if (!referer) return "";
  try {
    const refUrl = new URL(referer);
    const dstUrl = new URL(targetUrl);
    if (refUrl.origin !== dstUrl.origin) {
      return `${refUrl.origin}${refUrl.pathname}`;
    }
    return referer;
  } catch {
    return "";
  }
}

async function isDaemonOnline(port) {
  try {
    const resp = await fetch(`http://127.0.0.1:${port}/api/health`, {
      signal: AbortSignal.timeout(1200)
    });
    if (!resp.ok) return false;
    const data = await resp.json();
    return Boolean(data && data.ok);
  } catch {
    return false;
  }
}

async function collectCookiesHeader(urlStr, storeId) {
  try {
    const query = storeId ? { url: urlStr, storeId } : { url: urlStr };
    const cookies = await chrome.cookies.getAll(query);
    if (!cookies || cookies.length === 0) return "";
    return cookies.map((c) => `${c.name}=${c.value}`).join("; ");
  } catch {
    return "";
  }
}

function notifyUser(title, message, idPrefix = "sf_info") {
  chrome.notifications.create(`${idPrefix}_${Date.now()}`, {
    type: "basic",
    iconUrl: "icons/icon128.png",
    title,
    message
  });
}

function friendlyBgError(err) {
  const msg = String(err?.message || err || "");
  if (/401/.test(msg)) {
    return "Connection needs a refresh — open SpeedForge once and try again.";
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
  return msg.replace(/^HTTP \d+:\s*/, "") || "Please try again.";
}

let offlineHintShownMemory = false;

async function notifyOfflineOnce() {
  if (offlineHintShownMemory) return;
  if (chrome.storage?.session) {
    try {
      const saved = await chrome.storage.session.get("sfOfflineHintShown");
      if (saved && saved.sfOfflineHintShown) {
        offlineHintShownMemory = true;
        return;
      }
      await chrome.storage.session.set({ sfOfflineHintShown: true });
    } catch {}
  }
  offlineHintShownMemory = true;
  notifyUser(
    "SpeedForge isn't open",
    "Download continued normally in your browser. Open SpeedForge to combine speeds.",
    "sf_setup"
  );
}

async function computeAllowedInterfaces(settings) {
  const disabled = new Set(
    (settings.disabledInterfaces || []).map((s) => String(s).toLowerCase())
  );
  if (disabled.size === 0) return [];
  try {
    const resp = await fetch(`http://127.0.0.1:${settings.port}/api/interfaces`, {
      headers: { Authorization: `Bearer ${settings.token}` },
      signal: AbortSignal.timeout(1500)
    });
    if (!resp.ok) return [];
    const data = await resp.json();
    const allNames = (data.interfaces || []).map((i) => i.name);
    const active = allNames.filter((n) => !disabled.has(String(n).toLowerCase()));
    return active.length < allNames.length ? active : [];
  } catch {
    return [];
  }
}

async function sendToDaemon({ url, filename, referer, settings, streamQuality, storeId, skipCookies }) {
  const cookieHeader = (settings.forwardCookies === false || skipCookies)
    ? ""
    : await collectCookiesHeader(url, storeId);
  const safeReferer = sanitizeReferer(referer, url);
  const allowed = await computeAllowedInterfaces(settings);
  const resp = await fetch(`http://127.0.0.1:${settings.port}/api/downloads`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${settings.token}`
    },
    body: JSON.stringify({
      url,
      filename: filename || undefined,
      cookies: cookieHeader || undefined,
      referer: safeReferer || undefined,
      user_agent: navigator.userAgent,
      source: "extension",
      stream_quality: streamQuality || settings.streamQuality || "best",
      allowed_interfaces: allowed.length ? allowed : undefined,
      auto_start: true
    })
  });
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(`HTTP ${resp.status}: ${text}`);
  }
  return resp.json();
}

async function resolveReadySettings(allowAutoLaunch = true, forceRepair = false) {
  let settings = await getSettings();
  if (!forceRepair && settings.token && (await isDaemonOnline(settings.port))) {
    return { settings, nativeResult: { ok: true } };
  }
  if (allowAutoLaunch) {
    const native = await ensureDaemonViaNativeHost();
    if (native.ok && native.credentials) {
      settings = { ...settings, ...native.credentials };
      if (await isDaemonOnline(settings.port)) {
        return { settings, nativeResult: native };
      }
    }
    return { settings: null, nativeResult: native };
  }
  return { settings: null, nativeResult: { ok: false, reason: "offline" } };
}

function updateBadge(tabId, items) {
  if (!chrome.action?.setBadgeText || tabId < 0) return;
  if (items.length) {
    const text = String(Math.min(items.length, 99));
    tabsWithBadgeOverride.add(tabId);
    chrome.action.setBadgeText({ tabId, text });
    if (chrome.action.setBadgeBackgroundColor) {
      chrome.action.setBadgeBackgroundColor({ tabId, color: "#0F0E0D" });
    }
    return;
  }
  // Never write an empty per-tab override that hides the active global speed badge
  if (!tabsWithBadgeOverride.has(tabId)) return;
  if (lastGlobalSpeedText) {
    chrome.action.setBadgeText({ tabId, text: lastGlobalSpeedText });
    if (chrome.action.setBadgeBackgroundColor) {
      chrome.action.setBadgeBackgroundColor({ tabId, color: "#059669" });
    }
  } else {
    tabsWithBadgeOverride.delete(tabId);
    chrome.action.setBadgeText({ tabId, text: "" });
  }
}

function recordMediaItem(tabId, urlStr, kind) {
  if (!tabId || tabId < 0 || !/^https?:\/\//i.test(urlStr)) return Promise.resolve();
  if (urlStr.startsWith("http://127.0.0.1")) return Promise.resolve();
  const prev = tabMediaLocks.get(tabId) || Promise.resolve();
  const next = prev.catch(() => {}).then(() => _recordMediaItemImpl(tabId, urlStr, kind));
  tabMediaLocks.set(tabId, next);
  next.finally(() => {
    if (tabMediaLocks.get(tabId) === next) tabMediaLocks.delete(tabId);
  });
  return next;
}

async function _recordMediaItemImpl(tabId, urlStr, kind) {
  if (!tabMediaCache.has(tabId) && chrome.storage?.session) {
    try {
      const saved = await chrome.storage.session.get(`media_${tabId}`);
      if (Array.isArray(saved?.[`media_${tabId}`])) {
        tabMediaCache.set(tabId, saved[`media_${tabId}`]);
      }
    } catch {}
  }
  const list = tabMediaCache.get(tabId) || [];
  if (list.some((x) => x.url === urlStr)) return;
  let label = urlStr.split("?")[0].split("/").pop() || "stream";
  if (label.length > 48) label = label.slice(-48);
  const next = [{ url: urlStr, label, kind: kind || "media", detectedAt: Date.now() }, ...list].slice(0, 25);
  tabMediaCache.set(tabId, next);
  if (chrome.storage?.session) {
    chrome.storage.session.set({ [`media_${tabId}`]: next }).catch(() => {});
  }
  updateBadge(tabId, next);
}

function onBeforeMediaRequest(details) {
  if (mediaSnifferSettingLoaded && !mediaSnifferEnabledCache) return;
  if (!mediaSnifferEnabledCache && !snifferPermittedCache) return;
  if (details.tabId < 0) return;
  if (!MEDIA_URL_RE.test(details.url)) return;
  getSettings()
    .then((settings) => {
      mediaSnifferEnabledCache = Boolean(settings.mediaSnifferEnabled);
      mediaSnifferSettingLoaded = true;
      if (!settings.mediaSnifferEnabled) return;
      const m = details.url.match(MEDIA_URL_RE);
      const ext = m ? m[0].replace(/[^a-z0-9]/gi, "").toLowerCase() : "media";
      recordMediaItem(details.tabId, details.url, ext.toUpperCase());
    })
    .catch(() => {});
}

function attachWebRequestSniffer() {
  if (webRequestHooked || !chrome.webRequest?.onBeforeRequest) return;
  chrome.webRequest.onBeforeRequest.addListener(
    onBeforeMediaRequest,
    { urls: ["<all_urls>"] }
  );
  webRequestHooked = true;
  snifferPermittedCache = true;
}

// MV3 requires webRequest listeners to be registered synchronously at top-level when already granted
if (chrome.webRequest?.onBeforeRequest) {
  try {
    attachWebRequestSniffer();
  } catch {}
}

chrome.storage?.onChanged?.addListener((changes, area) => {
  if (area === "local" && changes.mediaSnifferEnabled) {
    mediaSnifferEnabledCache = Boolean(changes.mediaSnifferEnabled.newValue);
    mediaSnifferSettingLoaded = true;
  }
});

async function initMediaSnifferIfPermitted() {
  try {
    const settings = await getSettings();
    mediaSnifferEnabledCache = Boolean(settings.mediaSnifferEnabled);
    mediaSnifferSettingLoaded = true;
  } catch {}
  if (!chrome.permissions?.contains) return;
  try {
    const has = await chrome.permissions.contains({ permissions: ["webRequest"] });
    snifferPermittedCache = Boolean(has);
    if (has) attachWebRequestSniffer();
  } catch {}
}

chrome.permissions?.onAdded?.addListener((perms) => {
  if (perms?.permissions?.includes("webRequest")) {
    attachWebRequestSniffer();
  }
});

chrome.tabs?.onRemoved?.addListener((tabId) => {
  tabMediaCache.delete(tabId);
  tabMediaLocks.delete(tabId);
  tabsWithBadgeOverride.delete(tabId);
  if (chrome.storage?.session) {
    chrome.storage.session.remove(`media_${tabId}`).catch(() => {});
  }
});

chrome.tabs?.onUpdated?.addListener((tabId, changeInfo) => {
  if (changeInfo.status === "loading" && changeInfo.url) {
    tabMediaCache.delete(tabId);
    tabMediaLocks.delete(tabId);
    if (chrome.storage?.session) {
      chrome.storage.session.remove(`media_${tabId}`).catch(() => {});
    }
    updateBadge(tabId, []);
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || typeof msg !== "object") return false;
  if (msg.cmd === "get_tab_media") {
    const tabId = Number(msg.tabId);
    const cached = tabMediaCache.get(tabId);
    if (cached) {
      sendResponse({ items: cached });
      return false;
    }
    if (chrome.storage?.session) {
      chrome.storage.session
        .get(`media_${tabId}`)
        .then((res) => sendResponse({ items: res[`media_${tabId}`] || [] }))
        .catch(() => sendResponse({ items: [] }));
      return true;
    }
    sendResponse({ items: [] });
    return false;
  }
  if (msg.cmd === "enable_sniffer") {
    attachWebRequestSniffer();
    sendResponse({ ok: true });
    return false;
  }
  if (msg.cmd === "clear_tab_media") {
    const tabId = Number(msg.tabId);
    tabMediaCache.delete(tabId);
    if (chrome.storage?.session) {
      chrome.storage.session.remove(`media_${tabId}`).catch(() => {});
    }
    updateBadge(tabId, []);
    sendResponse({ ok: true });
    return false;
  }
  return false;
});

chrome.runtime.onInstalled.addListener(async (details) => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "dual_dl_send",
      title: "Download with SpeedForge (Wi-Fi + 5G)",
      contexts: ["link", "video", "audio"]
    });
    chrome.contextMenus.create({
      id: "sf_grab_links",
      title: "Grab all matching links on page with SpeedForge...",
      contexts: ["page", "selection"]
    });
  });

  await initMediaSnifferIfPermitted();
  const res = await ensureDaemonViaNativeHost();
  if (details.reason === "install" && !res.ok) {
    chrome.tabs.create({ url: chrome.runtime.getURL("setup.html") });
  }
});

chrome.runtime.onStartup.addListener(async () => {
  await initMediaSnifferIfPermitted();
  await ensureDaemonViaNativeHost();
});

chrome.notifications.onClicked.addListener((notificationId) => {
  if (notificationId.startsWith("sf_setup")) {
    chrome.tabs.create({ url: chrome.runtime.getURL("setup.html") });
  }
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId === "sf_grab_links") {
    const tabId = tab?.id ? String(tab.id) : "";
    const title = encodeURIComponent(tab?.title || "");
    chrome.tabs.create({
      url: chrome.runtime.getURL(`batch.html?tabId=${encodeURIComponent(tabId)}&title=${title}`)
    });
    return;
  }
  if (info.menuItemId !== "dual_dl_send") return;
  const targetUrl = info.linkUrl || info.srcUrl;
  if (!targetUrl || !/^https?:\/\//i.test(targetUrl)) return;

  const { settings, nativeResult } = await resolveReadySettings(true);
  if (!settings) {
    if (nativeResult.reason === "not_installed") {
      chrome.tabs.create({ url: chrome.runtime.getURL("setup.html") });
      notifyUser(
        "SpeedForge App Needed",
        "Install the free SpeedForge app from the Microsoft Store in the opened setup tab.",
        "sf_setup"
      );
    } else {
      notifyUser(
        "SpeedForge Offline",
        "Click this notification to open the SpeedForge setup guide.",
        "sf_setup"
      );
    }
    return;
  }

  try {
    if (isExcludedDomain(targetUrl, settings.excludedDomains)) {
      notifyUser("SpeedForge Skipped", "Local or excluded domain was not sent to SpeedForge.");
      return;
    }
    const res = await sendToDaemon({
      url: targetUrl,
      filename: "",
      referer: info.pageUrl || "",
      settings
    });
    notifyUser("Queued in SpeedForge", res.job?.filename || targetUrl);
    scheduleSpeedBadgePoll(800);
  } catch (err) {
    notifyUser("Couldn't add download", friendlyBgError(err));
  }
});

chrome.downloads.onCreated.addListener(async (item) => {
  try {
    if (item.byExtensionId) return;
    if (item.incognito) return;
    const targetUrl = item.finalUrl || item.url;
    if (!targetUrl || !/^https?:\/\//i.test(targetUrl)) return;

    const settings = await getSettings();
    if (!settings.enabled) return;
    if (isExcludedDomain(targetUrl, settings.excludedDomains)) return;

    const ext = getExtensionFromUrl(targetUrl, item.filename);
    if (ext && settings.excludedExts.map((e) => e.toLowerCase()).includes(ext)) return;

    const minBytes = Math.max(0, Number(settings.minSizeMb || 0)) * 1024 * 1024;
    if (item.fileSize && item.fileSize > 0 && item.fileSize < minBytes) return;

    let { settings: ready } = await resolveReadySettings(true);
    if (!ready) {
      await notifyOfflineOnce();
      return;
    }

    const leafName = item.filename ? item.filename.replace(/\\/g, "/").split("/").pop() : "";
    let res;
    try {
      res = await sendToDaemon({
        url: targetUrl,
        filename: leafName,
        referer: item.referrer || "",
        settings: ready
      });
    } catch (firstErr) {
      if (String(firstErr).includes("HTTP 401")) {
        const repaired = await resolveReadySettings(true, true);
        if (!repaired.settings) {
          throw firstErr;
        }
        ready = repaired.settings;
        res = await sendToDaemon({
          url: targetUrl,
          filename: leafName,
          referer: item.referrer || "",
          settings: ready
        });
      } else {
        throw firstErr;
      }
    }

    // Only cancel & erase the browser download AFTER the daemon accepts the job
    await chrome.downloads.cancel(item.id);
    if (chrome.downloads.erase) {
      try { await chrome.downloads.erase({ id: item.id }); } catch {}
    }
    notifyUser("Sent to SpeedForge", res.job?.filename || leafName || targetUrl);
    scheduleSpeedBadgePoll(800);
  } catch (err) {
    notifyUser("Kept in browser", friendlyBgError(err));
  }
});

let speedPollTimer = null;

function formatCompactBadgeSpeed(bps) {
  if (!bps || bps <= 0) return "";
  const mbs = bps / 1_000_000;
  if (mbs >= 100) return `${Math.round(mbs)}M`;
  if (mbs >= 1) return `${mbs >= 10 ? Math.round(mbs) : mbs.toFixed(1)}M`;
  const kbs = bps / 1_000;
  if (kbs >= 1) return `${Math.round(kbs)}K`;
  return "<1K";
}

function setGlobalSpeedBadge(totalBps, activeCount) {
  if (!chrome.action?.setBadgeText) return;
  const nextText =
    activeCount > 0 && totalBps > 0
      ? formatCompactBadgeSpeed(totalBps).slice(0, 4)
      : "";
  lastGlobalSpeedText = nextText;
  chrome.action.setBadgeText({ text: nextText });
  if (nextText && chrome.action.setBadgeBackgroundColor) {
    chrome.action.setBadgeBackgroundColor({ color: "#059669" });
  }
  // Keep tabs that previously showed/cleared a media badge synced with the global speed state
  for (const tid of Array.from(tabsWithBadgeOverride)) {
    const mediaItems = tabMediaCache.get(tid);
    if (mediaItems && mediaItems.length > 0) continue;
    if (nextText) {
      chrome.action.setBadgeText({ tabId: tid, text: nextText });
      if (chrome.action.setBadgeBackgroundColor) {
        chrome.action.setBadgeBackgroundColor({ tabId: tid, color: "#059669" });
      }
    } else {
      tabsWithBadgeOverride.delete(tid);
      chrome.action.setBadgeText({ tabId: tid, text: "" });
    }
  }
}

async function pollSpeedBadgeOnce() {
  try {
    const settings = await getSettings();
    if (!settings.token) {
      setGlobalSpeedBadge(0, 0);
      return false;
    }
    const resp = await fetch(`http://127.0.0.1:${settings.port}/api/downloads`, {
      headers: { Authorization: `Bearer ${settings.token}` },
      signal: AbortSignal.timeout(1500)
    });
    if (!resp.ok) {
      setGlobalSpeedBadge(0, 0);
      return false;
    }
    const data = await resp.json();
    const active = (data.jobs || []).filter((j) => j.status === "downloading");
    const totalBps = active.reduce((acc, j) => acc + (Number(j.speed_bps) || 0), 0);
    setGlobalSpeedBadge(totalBps, active.length);
    return active.length > 0;
  } catch {
    setGlobalSpeedBadge(0, 0);
    return false;
  }
}

function scheduleSpeedBadgePoll(delayMs = 2000) {
  if (speedPollTimer) clearTimeout(speedPollTimer);
  speedPollTimer = setTimeout(async () => {
    speedPollTimer = null;
    const isActive = await pollSpeedBadgeOnce();
    if (isActive) {
      scheduleSpeedBadgePoll(2000);
    }
  }, delayMs);
}

if (chrome.alarms?.create && chrome.alarms?.onAlarm) {
  try {
    chrome.alarms.create("sf_speed_badge", { periodInMinutes: 1 });
    chrome.alarms.onAlarm.addListener((alarm) => {
      if (alarm && alarm.name === "sf_speed_badge") {
        pollSpeedBadgeOnce().then((active) => {
          if (active) scheduleSpeedBadgePoll(2000);
        });
      }
    });
  } catch {}
}

hydrateSessionMediaState().finally(() => {
  initMediaSnifferIfPermitted();
  pollSpeedBadgeOnce().then((active) => {
    if (active) scheduleSpeedBadgePoll(2000);
  });
});
