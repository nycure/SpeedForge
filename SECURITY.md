# Security Policy — SpeedForge

## Supported Versions

| Version | Supported |
| :--- | :--- |
| `1.4.x` (latest release) | Yes |
| `< 1.4.0` | No — please upgrade to the latest release |

## Reporting a Vulnerability

Please **do not** disclose security vulnerabilities in public issues.

1. Use **GitHub Private Vulnerability Reporting**: [Report a vulnerability](https://github.com/nycure/SpeedForge/security/advisories/new).
2. Include the affected version, component (`speedforge_core`, `speedforge_bridge`, `extension`, `speedforge_desktop`, `packaging`, or `.github/workflows`), steps to reproduce, and potential impact.
3. For non-sensitive hardening ideas or bugs, open a standard issue at [github.com/nycure/SpeedForge/issues](https://github.com/nycure/SpeedForge/issues).

We aim to acknowledge reports within a few days and ship fixes in the next patch release.

## Security Design Overview

- **Local daemon isolation:** The HTTP/SSE bridge binds to `127.0.0.1` by default, requires a 256-bit `secrets.token_hex(32)` bearer token compared with `hmac.compare_digest`, validates `Host` (DNS-rebinding protection) and loopback `Origin` ports, serves `CSP` / `X-Frame-Options: DENY` / `nosniff` headers on the dashboard, caps SSE clients, and applies `0o600` permissions on `server_token.json` (POSIX).
- **One-time dashboard auth:** Browser extension and desktop launches call `POST /api/auth/exchange` for a 60-second single-use code (`/?code=...`), which is immediately traded for an `HttpOnly; SameSite=Strict` session cookie for dashboard and SSE (`/api/events`) requests.
- **Credential & privacy hygiene:** `Cookie`, `Authorization`, and `Proxy-Authorization` headers are redacted in API/SSE output, stripped on cross-origin requests and HTTPS→HTTP redirects, and removed from `queue.json` on completion/cancellation. The browser extension skips incognito downloads and loopback/LAN/private IP URLs by default.
- **Filesystem & archive safety:** Batch outputs reject UNC/device/`..`/absolute overrides when `--output` is set; `validate_save_dir()` rejects UNC/device paths and sensitive OS persistence folders (`Startup`, `~/.ssh`); archives enforce member count, total size, and compression-ratio limits plus normalized symlink/hardlink checks; opening downloaded executables/scripts opens the containing folder instead of launching directly.
- **Stream & torrent safety:** Manifest and subtitle reads are size-capped (`10 MiB`), DASH segment expansion is bounded (`100,000`), `yt-dlp` and `.torrent` URLs/redirects enforce `http`/`https`, and DNS UDP queries use `secrets.randbelow(0x10000)` with source IP/port validation.
- **Update & CI integrity:** Self-updates enforce `https://` + GitHub host allowlist, stage in private `~/.dual_dl/updates/`, re-verify SHA-256 before launch, and enforce pinned detached **Ed25519** signature verification (`v1.4.5+`, [`packaging/sign_update.py`](packaging/sign_update.py)). Third-party GitHub Actions in all workflows are pinned to full 40-character commit SHAs.

## Verifying Release Integrity

**Microsoft Store** installs (`9NGJZV3SFHX2`) are signed and distributed directly by Microsoft. Each GitHub Release includes `SHA256SUMS.txt` (plus per-installer `.sha256` and detached Ed25519 `.sig` sidecars starting at `v1.4.5`). On PowerShell:

```powershell
Get-FileHash .\SpeedForge-Setup-1.4.5-win64.exe -Algorithm SHA256
```

Compare the output hash against `SHA256SUMS.txt` on the matching [GitHub Release](https://github.com/nycure/SpeedForge/releases).
