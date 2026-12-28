# Privacy Policy — SpeedForge

**Last Updated:** December 28, 2026
**Applies to:** v1.1.0 and later *(updated for Microsoft Store distribution & Companion retirement).*

SpeedForge (including the **Windows Desktop App**, **CLI**, and **Browser Extension**) operates locally on your device.

## Data Collection & Network Activity
- **No external telemetry or analytics:** SpeedForge does not collect usage telemetry, analytics, crash reports, advertising identifiers, or personal data, and never sends your browsing history, download URLs, cookies, or files to any server operated by the author.
- **Direct transfers on your own interfaces:** Downloads, streams, and torrents initiated through the Desktop App or CLI connect directly between your local network adapters (such as Wi-Fi and USB tethering) and the destination URLs, mirrors, or peers you choose.
- **Localhost bridge (`http://127.0.0.1`):** When the Browser Extension intercepts a download or sends a URL from the popup/context menu, it transmits only the download URL, filename, `Referer`, `User-Agent`, and applicable site cookies exclusively over loopback (`http://127.0.0.1`, default port `9742`) to your local SpeedForge daemon, authenticated by a locally generated random bearer token.
  - **Incognito & private network protection:** Incognito downloads (`item.incognito`) and loopback/link-local/RFC1918 private IP URLs (`127.*`, `::1`, `10.*`, `172.16–31.*`, `192.168.*`, `169.254.*`) are skipped by default and never sent to SpeedForge.
  - **Scoped cookies & referers:** Forwarded cookies are scoped to the download's cookie store (`storeId`) and controlled by the `forwardCookies` setting; query strings and fragments are stripped from cross-origin `Referer` headers.
  - **Header redaction & stripping:** `Cookie`, `Authorization`, and `Proxy-Authorization` headers are redacted in REST/SSE responses, stripped on cross-origin requests and HTTPS→HTTP redirects, and removed from `queue.json` once a job completes or is cancelled.
  - **One-time dashboard auth:** Opening the dashboard uses a 60-second single-use exchange code (`/?code=...`) traded for an `HttpOnly; SameSite=Strict` session cookie rather than placing long-lived bearer tokens in URL fragments (`#token=`) or SSE query strings (`?token=`).
- **Native Messaging (`com.dualdl.host`):** Extension Native Messaging communicates strictly with the **SpeedForge** executable installed on your own computer (or the stable Microsoft Store `speedforge.exe` execution alias) to auto-start the local daemon and synchronize the local auth token.
- **User-triggered update checks, opt-in routing & Store links only:**
  - When you explicitly check for updates (`--check-update`, Check for Updates in the app, or `/api/updates`), SpeedForge queries `https://api.github.com/repos/nycure/SpeedForge/releases/latest` (sending only standard GitHub API `Accept` and `User-Agent: SpeedForge/<version>` headers). Update downloads enforce `https://` and a GitHub host allowlist, stage inside the private per-user `~/.dual_dl/updates/` folder, re-verify SHA-256 before launch, and support detached Ed25519 signature verification.
  - If you opt in to `--doh`, failed adapter UDP DNS lookups fall back to DNS-over-HTTPS queries sent to `https://1.1.1.1/dns-query`. This is disabled by default.
  - If you opt in to `--proxy`, SpeedForge routes your download traffic through the proxy URL you configure instead of binding sockets directly.
  - On initial extension setup (`setup.html`), clicking **Install from Microsoft Store** opens the official SpeedForge listing (`https://apps.microsoft.com/detail/9NGJZV3SFHX2`). Optional GitHub Releases installers are only downloaded if you manually click them. No background downloads or silent executions ever occur.
- **Local storage (`~/.dual_dl/` & browser storage):** Queue state, settings (download folder, adapter preferences, excluded domains/extensions), local bearer tokens (`server_token.json`), per-adapter speed/TTFB history (`adapter_stats.json`), completed download history (`history.json` for local Time Saved analytics), and Native Messaging configuration stay strictly on your device and are never synced to external servers.
- **Live speed badge (`alarms`):** The extension uses the local-only `alarms` permission to keep the toolbar icon's live download speed badge updated across browser service-worker sleep by polling your local `http://127.0.0.1` daemon.
- **Optional Media Sniffer (`webRequest`) & Batch Link Grabber (`scripting`):** If explicitly enabled by the user, these optional browser permissions inspect only active-tab media stream URLs (`.m3u8`/`.mpd`/`.mp4`) or page links (`<a href>`) locally inside your browser so you can queue them to your own `http://127.0.0.1` SpeedForge daemon. No page content is ever sent to any third party.

## Data Retention & Deletion
- SpeedForge retains no user data on external servers. All queues, download URLs, settings, `adapter_stats.json`, `history.json`, staged updates (`updates/`), and `server_token.json` remain strictly on your device in `~/.dual_dl/` and inside browser extension storage.
- Deleting `~/.dual_dl/` removes local queues, URLs, settings, `adapter_stats.json`, `history.json`, `~/.dual_dl/updates/`, and `server_token.json`.
- Uninstalling SpeedForge removes its `com.dualdl.host` Native Messaging registration.
- Uninstalling or clearing site/extension data for the browser extension removes its local browser storage.

## Contact
- Project repository: https://github.com/nycure/SpeedForge
- Issue tracker & privacy inquiries: https://github.com/nycure/SpeedForge/issues
