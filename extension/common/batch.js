const PRESETS = {
  all: null,
  archives: /\.(?:zip|7z|rar|tar|gz|xz|bz2)(?:$|[?#])/i,
  videos: /\.(?:mp4|mkv|webm|mov|avi|m3u8|mpd|mp3|flac)(?:$|[?#])/i,
  installers: /\.(?:exe|msi|iso|img|dmg|apk|deb|rpm)(?:$|[?#])/i,
  docs: /\.(?:pdf|epub|docx|xlsx|csv)(?:$|[?#])/i
};

const params = new URLSearchParams(location.search);
const targetTabId = Number(params.get("tabId")) || null;
const pageTitle = params.get("title") || "";

let allLinks = [];
let activePreset = "all";
const selectedUrls = new Set();

function escHtml(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function getVisibleLinks() {
  const rx = PRESETS[activePreset];
  const sub = document.getElementById("filterInput").value.trim().toLowerCase();
  return allLinks.filter((item) => {
    if (rx && !rx.test(item.url)) return false;
    if (sub && !item.url.toLowerCase().includes(sub) && !item.text.toLowerCase().includes(sub)) {
      return false;
    }
    return true;
  });
}

function setStatusMsg(text, color = "#6E6962", withSetupLink = false) {
  const msg = document.getElementById("statusMsg");
  msg.style.color = color;
  msg.textContent = text;
  if (withSetupLink && chrome?.runtime?.getURL) {
    const linkBtn = document.createElement("button");
    linkBtn.textContent = "Open Setup Guide";
    linkBtn.onclick = () => chrome.tabs.create({ url: chrome.runtime.getURL("setup.html") });
    msg.appendChild(linkBtn);
  }
}

function renderList() {
  const box = document.getElementById("linksBox");
  const visible = getVisibleLinks();
  if (!visible.length) {
    box.innerHTML = '<div class="row" style="color:#6E6962;">No matching http/https links found.</div>';
    document.getElementById("queueBtn").textContent = `Queue Selected (${selectedUrls.size})`;
    return;
  }
  box.innerHTML = "";
  for (const item of visible) {
    const row = document.createElement("label");
    row.className = "row";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = selectedUrls.has(item.url);
    cb.onchange = () => {
      if (cb.checked) selectedUrls.add(item.url);
      else selectedUrls.delete(item.url);
      document.getElementById("queueBtn").textContent = `Queue Selected (${selectedUrls.size})`;
    };
    const txt = document.createElement("span");
    txt.className = "url";
    txt.title = item.url;
    if (item.text) {
      const strong = document.createElement("strong");
      strong.textContent = item.text;
      txt.appendChild(strong);
      txt.appendChild(document.createTextNode(" — "));
    }
    txt.appendChild(document.createTextNode(item.url));
    row.appendChild(cb);
    row.appendChild(txt);
    box.appendChild(row);
  }
  document.getElementById("queueBtn").textContent = `Queue Selected (${selectedUrls.size})`;
}

async function scanLinks() {
  const meta = document.getElementById("pageMeta");
  const grantBtn = document.getElementById("grantBtn");
  if (!targetTabId) {
    meta.textContent = "No source tab specified.";
    return;
  }
  meta.textContent = pageTitle ? `Source: ${pageTitle}` : `Tab #${targetTabId}`;

  let hasPerm = false;
  if (chrome.permissions?.contains) {
    try {
      hasPerm = await chrome.permissions.contains({ permissions: ["scripting"] });
    } catch {}
  }
  if (!hasPerm || !chrome.scripting?.executeScript) {
    grantBtn.style.display = "inline-block";
    setStatusMsg('Click "Allow Reading Links on This Page" to find downloadable files.');
    return;
  }

  grantBtn.style.display = "none";
  try {
    const results = await chrome.scripting.executeScript({
      target: { tabId: targetTabId },
      func: () => {
        const seen = new Set();
        const out = [];
        for (const el of document.querySelectorAll("a[href], video[src], audio[src], source[src]")) {
          const raw = el.href || el.src || "";
          if (!/^https?:\/\//i.test(raw) || seen.has(raw)) continue;
          seen.add(raw);
          const text = (el.textContent || "").trim().slice(0, 48);
          out.push({ url: raw, text });
        }
        return out;
      }
    });
    allLinks = (results && results[0] && results[0].result) || [];
    for (const item of allLinks) {
      if (/\.(?:zip|7z|rar|tar|gz|iso|exe|msi|mp4|mkv|pdf)(?:$|[?#])/i.test(item.url)) {
        selectedUrls.add(item.url);
      }
    }
    setStatusMsg(`Found ${allLinks.length} unique URLs (${selectedUrls.size} pre-selected downloadable files).`);
    renderList();
  } catch (err) {
    setStatusMsg(`Could not read links on this tab: ${err.message}`, "#B91C1C");
  }
}

document.getElementById("grantBtn").addEventListener("click", async () => {
  if (chrome.permissions?.request) {
    const ok = await chrome.permissions.request({ permissions: ["scripting"] });
    if (ok) scanLinks();
  }
});

for (const btn of document.querySelectorAll("button[data-preset]")) {
  btn.addEventListener("click", () => {
    activePreset = btn.getAttribute("data-preset") || "all";
    for (const peer of document.querySelectorAll("button[data-preset]")) {
      const isSelected = peer === btn;
      peer.classList.toggle("active", isSelected);
      peer.setAttribute("aria-pressed", String(isSelected));
    }
    renderList();
  });
}

document.getElementById("filterInput").addEventListener("input", renderList);

document.getElementById("selectAllBtn").addEventListener("click", () => {
  for (const item of getVisibleLinks()) selectedUrls.add(item.url);
  renderList();
});

document.getElementById("selectNoneBtn").addEventListener("click", () => {
  selectedUrls.clear();
  renderList();
});

document.getElementById("queueBtn").addEventListener("click", async () => {
  const urls = Array.from(selectedUrls);
  if (!urls.length) {
    setStatusMsg("Select at least one link first.", "#B91C1C");
    return;
  }
  const btn = document.getElementById("queueBtn");
  const s = await chrome.storage.local.get({
    port: 9742,
    token: "",
    streamQuality: "best",
    disabledInterfaces: []
  });
  if (!s.token) {
    setStatusMsg("SpeedForge isn't connected yet.", "#B91C1C", true);
    return;
  }
  btn.disabled = true;
  try {
    let allowedInterfaces;
    if ((s.disabledInterfaces || []).length) {
      const ifResp = await fetch(`http://127.0.0.1:${s.port}/api/interfaces`, {
        headers: { Authorization: `Bearer ${s.token}` }
      });
      if (ifResp.ok) {
        const ifData = await ifResp.json();
        const disabled = new Set(s.disabledInterfaces.map((x) => x.toLowerCase()));
        const chosen = (ifData.interfaces || [])
          .map((i) => i.name)
          .filter((n) => !disabled.has(n.toLowerCase()));
        if (chosen.length && chosen.length < (ifData.interfaces || []).length) {
          allowedInterfaces = chosen;
        }
      }
    }
    const resp = await fetch(`http://127.0.0.1:${s.port}/api/downloads/batch`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${s.token}`
      },
      body: JSON.stringify({
        urls,
        source: "batch",
        stream_quality: s.streamQuality || "best",
        allowed_interfaces: allowedInterfaces,
        auto_start: true
      })
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    setStatusMsg(`Queued ${(data.jobs || []).length} download(s) in SpeedForge!`, "#059669");
  } catch (err) {
    const needsSetup = /failed to fetch|401|abort|timeout/i.test(err.message);
    const friendly = /401/.test(err.message)
      ? "Connection needs a refresh — open SpeedForge once and try again."
      : /failed to fetch|abort|timeout/i.test(err.message)
        ? "Can't reach SpeedForge — make sure the app is open."
        : err.message;
    setStatusMsg(`Couldn't queue files: ${friendly}`, "#B91C1C", needsSetup);
  } finally {
    btn.disabled = false;
  }
});

scanLinks();
