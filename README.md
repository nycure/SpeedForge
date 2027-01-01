# SpeedForge

**Combine your Wi-Fi and 5G/4G USB Tethering bandwidth natively on Windows — no VPN subscriptions, no external proxies, zero monthly data caps.**

[![Microsoft Store](https://img.shields.io/badge/Microsoft%20Store-Live-0078D4?logo=microsoft&logoColor=white)](https://apps.microsoft.com/detail/9NGJZV3SFHX2)
[![Winget](https://img.shields.io/badge/Winget-nycure.SpeedForge-0078D4?logo=windows&logoColor=white)](https://github.com/microsoft/winget-pkgs/tree/master/manifests/n/nycure/SpeedForge)
[![Microsoft Edge Add-on](https://img.shields.io/badge/Microsoft%20Edge-Extension%20Live-0078D7?logo=microsoftedge&logoColor=white)](https://microsoftedge.microsoft.com/addons/detail/kleflgkjpejdnlpfolgieaendghjpncf)
[![Firefox Add-on](https://img.shields.io/badge/Firefox-Add--on%20Live-FF7139?logo=firefox&logoColor=white)](https://addons.mozilla.org/en-US/firefox/addon/speedforgedownloadcombiner/)
[![PyPI](https://img.shields.io/pypi/v/speedforge?label=PyPI&color=3776ab)](https://pypi.org/project/speedforge/)
[![GitHub Releases](https://img.shields.io/github/v/release/nycure/SpeedForge?label=Download&color=22c55e)](https://github.com/nycure/SpeedForge/releases)
[![Tests](https://github.com/nycure/SpeedForge/actions/workflows/tests.yml/badge.svg)](https://github.com/nycure/SpeedForge/actions/workflows/tests.yml)
[![CI Checks](https://github.com/nycure/SpeedForge/actions/workflows/ci-checks.yml/badge.svg)](https://github.com/nycure/SpeedForge/actions/workflows/ci-checks.yml)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0ea5e9)](#quick-start)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776ab)](#run-from-python-source)
[![License: MIT](https://img.shields.io/badge/License-MIT-slate)](LICENSE)
[![Sponsor on GitHub](https://img.shields.io/badge/Sponsor-GitHub%20Sponsors-EA4AAA?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/nycure)
[![Buy Me a Coffee](https://img.shields.io/badge/Support-Buy%20Me%20a%20Coffee-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/nycure)

Windows normally routes all traffic over a single adapter even when both Wi-Fi and Phone USB Tethering are connected. **SpeedForge** bypasses that bottleneck by bonding multiple network interfaces directly at the TCP/UDP socket layer (`IP_UNICAST_IF` / `IPV6_UNICAST_IF`), letting one download pull byte ranges across both connections simultaneously.

<p align="center">
  <img src="docs/media/speedforge_readme_preview.gif" alt="SpeedForge bonding Wi-Fi and 5G USB Tethering in real time" width="820" />
</p>

<p align="center">
  <strong>Demos:</strong>
  <a href="https://www.youtube.com/watch?v=xACxFnEM2vs">Desktop App (48s)</a> ·
  <a href="https://www.youtube.com/watch?v=xyy-07yCRFA">Browser Extension (36s)</a> ·
  <a href="https://youtube.com/shorts/pYU6v0X491Y">Desktop Short</a> ·
  <a href="https://youtube.com/shorts/SHnJIiozMY0">Extension Short</a>
</p>

---

## How It Works

```mermaid
flowchart LR
    Src["Browser Extension / Desktop GUI / CLI"] --> Core["SpeedForge Core Engine"]
    Core --> Queue["Shared Work-Stealing Byte-Range Queue"]
    Queue -->|"DNS + Socket Pinning"| Wifi["Wi-Fi Adapter (e.g. 150 Mbps)"]
    Queue -->|"DNS + Socket Pinning"| Cell["Phone 5G USB Tethering (e.g. 350 Mbps)"]
    Wifi -->|"Offset Writes"| Disk["NTFS Sparse .part File"]
    Cell -->|"Offset Writes"| Disk
```

1. **Connect both links** (e.g. home/office Wi-Fi + smartphone connected over USB Tethering).
2. **Preflight verification**: Probes file size, `ETag`, and `Accept-Ranges: bytes` per interface to filter captive portals or mismatched mirrors.
3. **Socket & DNS pinning**: Each adapter queries its own DNS server (`iphlpapi`) for nearest-edge CDN affinity and binds outgoing sockets directly to that interface.
4. **Work-stealing & BDP auto-scaling**: Workers pull byte chunks from a shared queue—faster adapters naturally take more chunks, BDP auto-scaling ramps concurrency per link, and stalled tail chunks get split across healthy links.

---

## Features

| Area | Capabilities |
| :--- | :--- |
| **Multi-Interface Bonding** | Simultaneous IPv4 + optional `--ipv6` bonding across Wi-Fi, Ethernet, and USB RNDIS/tethering adapters, speed-weighted initial workers with remembered adapter stats, metered byte caps (`--iface-cap`), global/per-adapter speed throttling (`--max-speed`, `--iface-limit`), and multi-mirror bonding (`--mirror`) |
| **Resilience & Disk Speed** | NTFS `FSCTL_SET_SPARSE` instant pre-allocation, crash-safe atomic `.part.meta.json` resume, RTT/TTFT-adaptive stall rescue, sleep/wake clock-jump recovery, mid-download backend failover (`aiohttp` → `curl_cffi` / `h2`), offline watchdog, and presigned-URL expiry refresh (`403`/`410`) |
| **HTTP Transports & Routing** | `aiohttp` (HTTP/1.1), `httpx` + `h2` (HTTP/2 with per-interface DNS pinning), and `curl_cffi` (browser TLS impersonation), plus opt-in DNS-over-HTTPS fallback (`--doh`) and `--proxy` support |
| **Desktop App & Tray** | Native Windows **Warm Editorial** WebView2 UI (`SpeedForgeGUI.exe` / `--tray`, Tkinter fallback) with jitter-free keyed updates, silent native Save-As dialog (keeps main window hidden in tray), 1-adapter USB Tethering tip, one-time tray minimize hint, scaled live throughput graph, ETA, per-adapter icons, Bonding Benchmark modal, History & "Time Saved" analytics, bulk URL / `.txt` drag-and-drop, `Max Concurrent Downloads` (`1–4`), live Global Speed Limit, custom unpacked Extension ID whitelist (Brave/Chrome), folder memory, clipboard link watcher, and start-with-Windows toggle in Settings |
| **Browser Extension & Web UI** | Official [Microsoft Edge Add-on](https://microsoftedge.microsoft.com/addons/detail/kleflgkjpejdnlpfolgieaendghjpncf), [Mozilla Firefox Add-on](https://addons.mozilla.org/en-US/firefox/addon/speedforgedownloadcombiner/), and Chromium MV3 with live toolbar speed badge (`alarms`), 1-click adapter mode pills (`Bonded (All)` / `<Adapter> only`), optional **Media Stream Sniffer**, **Batch Link Grabber**, per-job adapter selection, and localhost SSE dashboard at `http://127.0.0.1:9742` |
| **Streams, Media & Torrents** | Multi-interface HLS (`.m3u8`) and DASH (`.mpd`) downloader with pre-download disk-space check, cross-adapter AES-128 key retry, subtitle track (`.vtt`) downloads, and `ffmpeg` muxing; `yt-dlp` extraction (`--extract-media`); optional BitTorrent / `magnet:?` (`libtorrent`) with `.fastresume` persistence |
| **Benchmarking & Automation** | Built-in Bonding Benchmark (`--benchmark` / UI button), **Night-Mode Scheduler**, Zip-Slip-safe archive extraction (`--extract`), Windows notifications (`--notify`), `--power-action sleep\|shutdown`, SHA-256 verification (`--sha256`), and in-app / CLI GitHub release auto-updater (`--check-update`) |

---

## Quick Start

### 1. Connect Your Networks
Keep your laptop connected to **Wi-Fi** and plug in your phone with **USB Tethering** enabled (use a good USB data cable if your 5G link exceeds ~300 Mbps).

### 2. Choose How You Want to Use SpeedForge

#### Option A: Microsoft Store App + Browser Extension *(Recommended — Zero Warnings)*
1. Install **SpeedForge** from the [Microsoft Store](https://apps.microsoft.com/detail/9NGJZV3SFHX2) — free, signed by Microsoft, zero SmartScreen warnings, automatic updates, and auto-connects to your browser on first launch.
2. Add **SpeedForge — Wi-Fi + 5G Download Combiner** from [Microsoft Edge Add-ons](https://microsoftedge.microsoft.com/addons/detail/kleflgkjpejdnlpfolgieaendghjpncf) or [Mozilla Firefox Add-ons](https://addons.mozilla.org/en-US/firefox/addon/speedforgedownloadcombiner/) *(or unzip `SpeedForge-Extension-Chromium-*.zip` / `SpeedForge-Extension-Firefox-*.zip` from [GitHub Releases](https://github.com/nycure/SpeedForge/releases) — or build with `python packaging/build_extensions.py` — and load unpacked)*.
3. Open SpeedForge once — the Setup Guide (`setup.html`) connects automatically in seconds with no terminal windows or manual Bearer tokens needed.
4. For privacy, **incognito downloads** and **loopback/LAN/private IP URLs** (`127.*`, `::1`, `10.*`, `172.16–31.*`, `192.168.*`, `169.254.*`) are intentionally skipped by default.

> **Note:** **SpeedForge Companion has been retired** (archived at Git tag `companion-final`). The main SpeedForge app now handles all browser integration directly with no second install.

#### Option B: Standalone Windows Desktop App & CLI *(No Browser Extension Needed)*
Install via **Winget** (or download **`SpeedForge-Setup-*-win64.exe`** / Portable ZIP from [GitHub Releases](https://github.com/nycure/SpeedForge/releases)):

```powershell
winget install nycure.SpeedForge
```

- Launch **SpeedForge** (`SpeedForgeGUI.exe`) for the standalone Desktop Window + Save-As modal + System Tray, or
- Use `SpeedForge.exe` in PowerShell / Command Prompt for CLI downloads & scripting.
- Clicking **Open File** on high-risk executable/script types (`.exe`, `.msi`, `.bat`, `.ps1`, `.vbs`, etc.) safely opens the containing folder instead of auto-launching them.

#### Option C: Install via PyPI (`pip`)
```powershell
pip install speedforge
```
Then run `speedforge --list-interfaces` or launch the desktop app with `speedforge-gui`.

See [PRIVACY.md](PRIVACY.md) for extension permissions and local-only data handling details, and [SECURITY.md](SECURITY.md) for security design and vulnerability reporting.

---

## How the Local Bearer Token Works (FAQ)

SpeedForge runs a private HTTP/SSE server on `http://127.0.0.1:9742` so your browser extension and Web Dashboard can queue, pause, and monitor downloads. To block random websites from accessing that local API, SpeedForge automatically creates a 64-character secret **Bearer token** saved locally at:

```text
%USERPROFILE%\.dual_dl\server_token.json
```

**Do I need to enter it manually?**
- **No, under normal use:**
  - With **Native Messaging** installed, your Edge/Firefox/Chrome extension automatically retrieves the token (`com.dualdl.host`) and even wakes up the daemon if it isn't running.
  - Clicking **Dashboard** in the browser extension (or running `--tray --open-browser`) calls `POST /api/auth/exchange` to mint a **60-second single-use code** (`/?code=...`), which the daemon immediately exchanges for an **`HttpOnly; SameSite=Strict` session cookie** — long-lived bearer tokens are never placed in URLs (`#token=`), SSE query strings (`?token=`), or `localStorage`.
  - The Desktop app (`SpeedForgeGUI.exe`) embeds the live dashboard directly inside WebView2 using the same one-time code exchange.
- **If a browser or older extension ever prompts for a token:**
  1. **Easiest fix:** Microsoft Store installs auto-connect on first launch. You can also open `SpeedForgeGUI.exe` → **Settings** → **Connect Browser Extensions**, then reopen the extension popup *(for unpacked Chrome/Brave extensions, paste your extension ID under the collapsed helper right there)*.
  2. **Manual fallback:** Run `SpeedForge.exe --server` (which prints the token), or copy the `"token"` field from `%USERPROFILE%\.dual_dl\server_token.json` and paste it once into the dashboard banner (which exchanges it for an `HttpOnly` session cookie).

---

## Security Highlights (`v1.4.2+`)

- **Local API hardening:** Loopback-only default bind (`127.0.0.1`), 256-bit bearer token with constant-time comparison, single-use 60s code → `HttpOnly; SameSite=Strict` session cookie, `Host` header DNS-rebinding guard, port-pinned loopback CORS, `CSP` / `X-Frame-Options: DENY` / `nosniff`, SSE client cap, and `0o600` token file permissions (POSIX).
- **Safe file handling:** Strict `entry.output` containment for batch files, UNC/device/sensitive folder blocking (`Startup`, `~/.ssh`), atomic unique `.tmp` writes, archive member/size/compression-ratio limits, normalized tar symlink/hardlink checks, and folder-only open fallback for executables/scripts.
- **Credential & redirect safety:** `Cookie`/`Authorization`/`Proxy-Authorization` headers are redacted in REST/SSE output, removed from `queue.json` on completion/cancellation, and stripped across cross-origin manifest sub-resources, mirrors, and HTTPS→HTTP redirects.
- **Updater & CI supply chain:** Strict `https://` + GitHub host allowlist, private `~/.dual_dl/updates/` staging, SHA-256 re-verification before launch, pinned detached **Ed25519** signature verification active on `v1.4.5+` ([`packaging/sign_update.py`](packaging/sign_update.py)), and 40-char commit-SHA-pinned GitHub Actions workflows.

See [SECURITY.md](SECURITY.md) for full details and disclosure instructions.

---

## Run from Python Source

Requires **Python 3.11+**:

```powershell
git clone https://github.com/nycure/SpeedForge.git
cd SpeedForge
pip install -r requirements.txt
```

Verify active network adapters:

```powershell
python dual_dl.py --list-interfaces
```

Launch Desktop GUI + System Tray:

```powershell
python speedforge_gui.py
```

---

## Common CLI Examples

```powershell
# Basic multi-interface download (auto-detects Wi-Fi + USB Tethering)
python dual_dl.py https://fsn1-speed.hetzner.com/1GB.bin

# Launch Desktop GUI + Tray and open the local Web Dashboard in your browser
python dual_dl.py --tray --open-browser

# Run headless HTTP/SSE queue daemon for browser extension integration
python dual_dl.py --server

# Tune per-interface workers and use Chrome TLS impersonation (curl_cffi)
python dual_dl.py https://example.com/large.iso --iface-workers "Ethernet 2=8" "Wi-Fi=4" --backend curl_cffi

# Cap metered mobile data usage (stop using 5G after 2 GB, let Wi-Fi finish)
python dual_dl.py https://example.com/large.iso --iface-cap "Ethernet 2=2GB" "Wi-Fi=500MB"

# Benchmark each adapter solo vs combined bonding throughput
python dual_dl.py --benchmark
python dual_dl.py --benchmark --benchmark-url https://fsn1-speed.hetzner.com/100MB.bin

# Enable opt-in DNS-over-HTTPS fallback (1.1.1.1) or route via HTTP/SOCKS5 proxy
python dual_dl.py https://example.com/file.bin --doh
python dual_dl.py https://example.com/file.bin --proxy socks5://127.0.0.1:1080

# Bond across multiple mirror URLs simultaneously
python dual_dl.py https://mirror1.example.com/file.zip --mirror https://mirror2.example.com/file.zip

# Download & auto-extract an archive, verify SHA-256, and show Windows toast notification
python dual_dl.py https://example.com/bundle.zip --sha256 <HEX> --extract --notify

# Resolve a video page via yt-dlp and download across all adapters
python dual_dl.py "https://example.com/watch?v=..." --extract-media --quality 1080p

# Include IPv6-only mobile carriers
python dual_dl.py --list-interfaces --ipv6

# Batch download from a file (lines: `<url>` or `<url> | <output_name>`)
python dual_dl.py --input-file urls.txt --max-jobs 2

# Check GitHub Releases for a newer version
python dual_dl.py --check-update
```

> [!NOTE]
> - **HLS/DASH audio+video muxing** automatically merges tracks when `ffmpeg` is available on `PATH` (otherwise saves separate `.video` / `.audio` tracks).
> - **BitTorrent / `magnet:?` bonding** (`--torrent`) is optional and requires installing `libtorrent` separately for your Python version.

---

## Architecture

SpeedForge is structured into four cleanly separated layers so the core downloader has zero UI or terminal dependencies:

```text
speedforge_core/      Headless download engine (zero rich / tkinter / pystray imports)
  ├── interfaces.py    Adapter discovery, Win32 iphlpapi DNS & socket pinning (IP_UNICAST_IF)
  ├── adapter_stats.py Remembered per-adapter speed/TTFB stats, speed-weighted workers, byte caps
  ├── resolver.py      Per-interface UDP DNS resolver, opt-in DoH fallback & CDN IP rotation
  ├── backends.py      aiohttp, httpx (HTTP/2 + DNS pinning), and curl_cffi transport sessions
  ├── probe.py         Preflight Range/ETag checks & multi-mirror verification
  ├── scheduler.py     Adaptive chunk sizing, BDP worker scaling, ETA tail-splitting & cap reservations
  ├── storage.py       NTFS FSCTL_SET_SPARSE pre-allocation, RangeTracker, atomic checkpoints
  ├── engine.py        Work-stealing coordinator & presigned URL refresh
  ├── workers.py       Per-chunk worker loop, TTFT-adaptive stall rescue & backend failover
  ├── single_stream.py Non-Range fallback downloader with EMA speed smoothing
  ├── hotplug.py       Mid-download network adapter hot-plug discovery
  ├── streams.py       Parallel HLS (.m3u8) / DASH (.mpd) downloader, AES-128 key retry & subtitles
  ├── benchmark.py     Solo vs combined adapter bonding benchmark runner
  ├── history.py       Persistent completed-job history & "Time Saved" analytics
  ├── extractors.py    yt-dlp media resolver
  ├── torrents.py      Optional libtorrent session wrapper with .fastresume support
  ├── batch.py         Batch queue parser & multi-job runner
  ├── post_actions.py  Zip-Slip-safe extraction, notifications, sleep/shutdown
  ├── settings.py      Persistent settings & folder validation
  ├── time_schedule.py Night-mode download window scheduler
  ├── progress.py      Headless ProgressReporter / ProgressBar interfaces
  ├── rate_limit.py    Async token-bucket rate limiter (--max-speed / --iface-limit)
  ├── native_dialog.py Pure-Win32 topmost Save-As dialog (zero UI/toolkit deps)
  └── updater.py       GitHub Releases updater (HTTPS/host allowlist, SHA-256 & pinned Ed25519)

speedforge_bridge/    Local HTTP/SSE daemon & browser integration (no tkinter / rich)
  ├── server.py       Authenticated 127.0.0.1:9742 REST + SSE server
  ├── prompt_queue.py Serialized FIFO queue for standalone native Save-As prompts
  ├── native_host.py  Chrome/Edge/Firefox stdio Native Messaging host (com.dualdl.host)
  └── web_ui/         Single-page Web Dashboard (index.html)

speedforge_desktop/   Native Windows GUI & tray (WebView2/pywebview + tkinter fallback + pystray + Pillow)
  ├── app.py          Main SpeedForge Desktop window (WebView2 shell + Tkinter fallback)
  ├── dialogs.py      Save-As destination confirmation & Settings dialogs
  └── tray.py         Windows System Tray icon & clipboard URL monitor

speedforge_cli/       Terminal CLI & Rich progress bar adapter
  ├── main.py         Argument parser, single-instance launcher, CLI/GUI entrypoints
  └── reporter.py     RichProgressReporter adapter

dual_dl_core/         Backwards-compatible facade & module aliases
dual_dl.py            CLI / compatibility entrypoint
speedforge_gui.py     GUI / Tray entrypoint
extension/            Shared extension UI/logic (common/) + per-browser manifests (targets/chromium, targets/firefox)
packaging/            build_extensions.py, check_release_sync.py, sign_update.py, build_msix.ps1, msix/, specs, Inno Setup & winget manifests
```

---

## Development, Testing & Windows Packaging

Run the full test suite (`python -m pytest -v`) covering engine recovery, HTTP/2 & `curl_cffi`, HLS/DASH, daemon auth/SSE, desktop dialogs, legacy upgrade compatibility, and package isolation:

```powershell
pip install -r requirements.txt pytest
python -m pytest -v
```

Build **all standalone deliverables** (`SpeedForge.exe`, `SpeedForgeGUI.exe`, Portable ZIPs, Chromium & Firefox extension ZIPs, `SHA256SUMS.txt`, optional Inno Setup installers, and opt-in unsigned `.msix` with `-BuildMsix`):

```powershell
pip install pyinstaller
.\packaging\build_windows.ps1 -BuildMsix
```

Verify version consistency across all release-bound files (`pyproject.toml`, `models.py`, extension manifests, `.iss` scripts, and `AppxManifest.xml`):

```powershell
python packaging\check_release_sync.py --expected-tag v1.4.5
```

Outputs are written to `dist/`.

### Automated CI/CD & Release Pipeline
- **Every push / PR to `main`:** Runs `tests.yml` (Windows `pytest`), `ci-checks.yml` (version sync, PowerShell AST parse, wheel/sdist + `twine check`), and path-filtered `extension-lint.yml` (JS syntax + `addons-linter`).
- **Tag push (`vX.Y.Z`):** `release.yml` gates on all 3 verification workflows, builds & smoke-tests Windows installers/ZIPs/extensions + unsigned `.msix` (plus `.sig` when `SPEEDFORGE_UPDATE_SIGNING_KEY` is configured), and creates a **Draft** GitHub Release.
- **After human review → Publish release:** Automatically triggers **`pypi.yml`** (PyPI Trusted Publishing OIDC), **`publish-firefox-amo.yml`** (Mozilla AMO listed channel), and **`publish-edge-addons.yml`** (Microsoft Edge Add-ons API v1.1 via `edge-store` environment).

---

## Support SpeedForge

SpeedForge is free and open source. If it saves you time or boosts your downloads, consider supporting development:

- **GitHub Sponsors:** [github.com/sponsors/nycure](https://github.com/sponsors/nycure)
- **Buy Me a Coffee:** [buymeacoffee.com/nycure](https://buymeacoffee.com/nycure)

---

## License & Notice

Copyright (c) 2026 Nitin Yadav (`nycure`).  
The source code is licensed under the **MIT License** — see [LICENSE](LICENSE).

### Trademark & Official Builds
The **SpeedForge** name, logo, and official releases (GitHub Releases, PyPI, Winget, Microsoft Store, Microsoft Edge Add-ons, and Firefox AMO) are maintained solely by `nycure`. Unofficial builds or modified forks may not use the **SpeedForge** name or logo, publish packages under the official name, or imply endorsement by `nycure`.
