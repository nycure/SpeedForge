from __future__ import annotations

import asyncio
import base64
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
from urllib.parse import urlparse
import urllib.request

from .models import APP_VERSION, GITHUB_REPO, DownloadError, InterfaceInfo
from .storage import compute_sha256, safe_unlink, sanitize_filename


# Base64-encoded raw 32-byte Ed25519 public key for detached .sig verification.
# Populate once you generate a keypair via `packaging/sign_update.py --generate-keypair`
# and store the private key in GitHub Secret `SPEEDFORGE_UPDATE_SIGNING_KEY`.
PINNED_UPDATE_PUBLIC_KEY_B64 = "mP77WIjkxW+3qI/QF1iTle4IpYSFqnd3HMwGnMa2C+8="


@dataclass(frozen=True)
class UpdateInfo:
    current_version: str
    latest_version: str
    update_available: bool
    release_url: str
    asset_url: str | None = None
    asset_name: str | None = None
    expected_sha256: str | None = None
    notes: str = ""
    sha_asset_url: str | None = None
    sig_asset_url: str | None = None


def parse_semver(version: str) -> tuple[int, ...]:
    cleaned = version.strip().lstrip("vV")
    nums = [int(p) for p in re.findall(r"\d+", cleaned)]
    return tuple(nums) if nums else (0,)


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    a = list(parse_semver(latest))
    b = list(parse_semver(current))
    max_len = max(len(a), len(b))
    a.extend([0] * (max_len - len(a)))
    b.extend([0] * (max_len - len(b)))
    return tuple(a) > tuple(b)


def is_msix_package() -> bool:
    """Return True when running inside a packaged MSIX / Microsoft Store container."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        length = ctypes.c_uint32(0)
        rc = ctypes.windll.kernel32.GetCurrentPackageFullName(ctypes.byref(length), None)
        # APPMODEL_ERROR_NO_PACKAGE == 15700; ERROR_INSUFFICIENT_BUFFER == 122 means packaged
        return rc == 122 or rc == 0
    except Exception:
        return False


_ALLOWED_UPDATE_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)


def _is_trusted_update_url(url: str, *, allow_loopback_http: bool = False) -> bool:
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if allow_loopback_http and scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return True
    return scheme == "https" and host in _ALLOWED_UPDATE_HOSTS


def get_configured_repo() -> str:
    return os.environ.get("SPEEDFORGE_UPDATE_REPO", GITHUB_REPO).strip() or GITHUB_REPO


def parse_release_payload(
    payload: dict,
    current_version: str = APP_VERSION,
    *,
    allow_loopback_http: bool = False,
) -> UpdateInfo:
    tag = str(payload.get("tag_name") or current_version)
    latest = tag.lstrip("vV")
    release_url = str(payload.get("html_url") or f"https://github.com/{get_configured_repo()}/releases")
    if not _is_trusted_update_url(release_url, allow_loopback_http=allow_loopback_http):
        release_url = f"https://github.com/{get_configured_repo()}/releases"
    notes = str(payload.get("body") or "")

    asset_url: str | None = None
    asset_name: str | None = None
    sha_urls: dict[str, str] = {}
    sig_urls: dict[str, str] = {}
    checksums_url: str | None = None
    found_primary_setup = False
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        dl_url = str(asset.get("browser_download_url") or "")
        if dl_url and not _is_trusted_update_url(dl_url, allow_loopback_http=allow_loopback_http):
            continue
        low = name.lower()
        if low.endswith(".sha256") and dl_url:
            sha_urls[low] = dl_url
        elif low.endswith(".sig") and dl_url:
            sig_urls[low] = dl_url
        elif low == "sha256sums.txt" and dl_url:
            checksums_url = dl_url
        elif low.endswith((".exe", ".msi", ".zip")) and "setup" in low and dl_url:
            if "companion" not in low:
                asset_url = dl_url
                asset_name = name
                found_primary_setup = True
            elif not found_primary_setup and asset_url is None:
                asset_url = dl_url
                asset_name = name
        elif asset_url is None and low.endswith(".exe") and dl_url:
            asset_url = dl_url
            asset_name = name

    sha_asset_url: str | None = None
    sig_asset_url: str | None = None
    if asset_name:
        sha_asset_url = sha_urls.get(f"{asset_name.lower()}.sha256") or checksums_url
        sig_asset_url = sig_urls.get(f"{asset_name.lower()}.sig")

    expected_sha256: str | None = None
    # Match strictly on the asset-named line first; only accept a single bare hash when no sidecar exists
    if asset_name:
        expected_sha256 = parse_sha256_sidecar_text(notes, asset_name=asset_name, allow_bare_hash=False)
    if expected_sha256 is None and sha_asset_url is None:
        all_hashes = re.findall(r"\b([a-fA-F0-9]{64})\b", notes)
        if len(all_hashes) == 1:
            expected_sha256 = all_hashes[0].lower()

    return UpdateInfo(
        current_version=current_version,
        latest_version=latest,
        update_available=is_newer_version(latest, current_version),
        release_url=release_url,
        asset_url=asset_url,
        asset_name=asset_name,
        expected_sha256=expected_sha256,
        notes=notes[:600],
        sha_asset_url=sha_asset_url,
        sig_asset_url=sig_asset_url,
    )


def check_for_updates_sync(
    *,
    current_version: str = APP_VERSION,
    repo: str | None = None,
    timeout_sec: float = 8.0,
) -> UpdateInfo:
    target_repo = repo or get_configured_repo()
    api_url = f"https://api.github.com/repos/{target_repo}/releases/latest"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"SpeedForge/{current_version}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise DownloadError(f"No published GitHub releases found at {target_repo}") from exc
        raise DownloadError(f"GitHub update check failed: HTTP {exc.code}") from exc
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        raise DownloadError(f"Update check failed: {exc}") from exc

    return parse_release_payload(data, current_version=current_version)


async def check_for_updates(
    *,
    current_version: str = APP_VERSION,
    repo: str | None = None,
    timeout_sec: float = 8.0,
) -> UpdateInfo:
    return await asyncio.to_thread(
        check_for_updates_sync,
        current_version=current_version,
        repo=repo,
        timeout_sec=timeout_sec,
    )


def verify_update_sha256(file_path: Path, expected_sha256: str) -> bool:
    actual = compute_sha256(file_path)
    return actual.lower() == expected_sha256.strip().lower()


def verify_update_signature(
    file_path: Path,
    sig_b64: str,
    *,
    public_key_b64: str | None = None,
) -> bool:
    """Verify a detached base64 Ed25519 signature against the pinned public key."""
    pub_b64 = (public_key_b64 if public_key_b64 is not None else PINNED_UPDATE_PUBLIC_KEY_B64).strip()
    if not pub_b64 or not sig_b64 or not file_path.exists():
        return False
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        pub_bytes = base64.b64decode(pub_b64)
        sig_bytes = base64.b64decode(sig_b64.strip())
        pub_key = Ed25519PublicKey.from_public_bytes(pub_bytes)
        pub_key.verify(sig_bytes, file_path.read_bytes())
        return True
    except (InvalidSignature, ValueError, OSError):
        return False


def fetch_sidecar_signature_sync(
    sig_url: str,
    *,
    timeout_sec: float = 8.0,
) -> str | None:
    if not _is_trusted_update_url(sig_url, allow_loopback_http=True):
        return None
    req = urllib.request.Request(
        sig_url,
        headers={"User-Agent": f"SpeedForge/{APP_VERSION}"},
    )
    host = (urlparse(sig_url).hostname or "").lower()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if host in ("127.0.0.1", "localhost", "::1")
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            return resp.read(4096).decode("ascii", errors="replace").strip() or None
    except (OSError, urllib.error.URLError):
        return None


def parse_sha256_sidecar_text(
    text: str,
    asset_name: str | None = None,
    *,
    allow_bare_hash: bool = True,
) -> str | None:
    """Extract a 64-hex SHA-256 digest from a .sha256 or SHA256SUMS.txt payload."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if asset_name:
        low_target = asset_name.lower()
        for line in lines:
            if low_target in line.lower():
                m = re.search(r"\b([a-fA-F0-9]{64})\b", line)
                if m:
                    return m.group(1).lower()
        # A single bare hash line (no filename column) is accepted only for dedicated .sha256 files
        if allow_bare_hash and len(lines) == 1:
            m = re.fullmatch(r"([a-fA-F0-9]{64})", lines[0])
            if m:
                return m.group(1).lower()
        return None
    m = re.search(r"\b([a-fA-F0-9]{64})\b", text or "")
    if m:
        return m.group(1).lower()
    return None


def fetch_sidecar_sha256_sync(
    sha_url: str,
    *,
    asset_name: str | None = None,
    timeout_sec: float = 8.0,
    allow_bare_hash: bool = True,
) -> str | None:
    req = urllib.request.Request(
        sha_url,
        headers={"User-Agent": f"SpeedForge/{APP_VERSION}"},
    )
    host = (urlparse(sha_url).hostname or "").lower()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if host in ("127.0.0.1", "localhost", "::1")
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except (OSError, urllib.error.URLError):
        return None
    return parse_sha256_sidecar_text(raw, asset_name=asset_name, allow_bare_hash=allow_bare_hash)


async def resolve_update_sha256(info: UpdateInfo, *, timeout_sec: float = 8.0) -> str | None:
    if info.sha_asset_url:
        is_dedicated_sidecar = urlparse(info.sha_asset_url).path.lower().endswith(".sha256")
        sidecar = await asyncio.to_thread(
            fetch_sidecar_sha256_sync,
            info.sha_asset_url,
            asset_name=info.asset_name,
            timeout_sec=timeout_sec,
            allow_bare_hash=is_dedicated_sidecar,
        )
        if sidecar:
            return sidecar
    if info.expected_sha256:
        return info.expected_sha256.strip().lower()
    return None


async def download_and_verify_update(
    info: UpdateInfo,
    dest_dir: Path,
    candidates: list[InterfaceInfo],
    *,
    expected_sha256: str | None = None,
    public_key_b64: str | None = None,
    signature_b64: str | None = None,
    reporter=None,
    progress_callback=None,
    timeout_sec: float = 15.0,
) -> Path:
    """Download the release installer via SpeedForge and verify SHA-256 (and Ed25519 signature when pinned)."""
    if not info.asset_url:
        raise DownloadError("No downloadable installer asset found for this release.")
    if not _is_trusted_update_url(info.asset_url, allow_loopback_http=True):
        raise DownloadError(f"Refusing to download update from untrusted URL: {info.asset_url}")
    dest_root = dest_dir.expanduser().resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    target_name = sanitize_filename(info.asset_name or f"SpeedForge-Setup-{info.latest_version}-win64.exe")
    out_path = (dest_root / target_name).resolve()
    try:
        out_path.relative_to(dest_root)
    except ValueError as exc:
        raise DownloadError(f"Update target path escapes destination directory: {target_name}") from exc

    resolved_sha = (expected_sha256 or await resolve_update_sha256(info, timeout_sec=timeout_sec) or "").strip().lower() or None
    if not resolved_sha:
        raise DownloadError(
            f"Refusing to install unverified update: SHA-256 checksum unavailable for {target_name}"
        )

    from .engine import download_file

    final_path = await download_file(
        url=info.asset_url,
        output=str(out_path),
        candidates=candidates,
        overwrite=True,
        restart=True,
        expected_sha256=resolved_sha,
        reporter=reporter,
        progress_callback=progress_callback,
        quiet=reporter is None,
    )
    if not verify_update_sha256(final_path, resolved_sha):
        safe_unlink(final_path)
        raise DownloadError(f"Update installer SHA-256 verification failed for {final_path.name}")
    active_pub_key = (
        public_key_b64 if public_key_b64 is not None else PINNED_UPDATE_PUBLIC_KEY_B64
    ).strip()
    if active_pub_key:
        sig_text = (signature_b64 or "").strip() or None
        if not sig_text and info.sig_asset_url:
            sig_text = await asyncio.to_thread(
                fetch_sidecar_signature_sync,
                info.sig_asset_url,
                timeout_sec=timeout_sec,
            )
        if not sig_text or not verify_update_signature(
            final_path, sig_text, public_key_b64=active_pub_key
        ):
            safe_unlink(final_path)
            raise DownloadError(
                f"Update installer Ed25519 signature verification failed for {final_path.name}"
            )
    return final_path


def get_private_update_dir() -> Path:
    """Return a private per-user staging directory for downloaded update installers."""
    upd_dir = (Path.home() / ".dual_dl" / "updates").resolve()
    upd_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(upd_dir, 0o700)
    return upd_dir


def launch_installer(
    installer_path: Path,
    *,
    dry_run: bool = False,
    expected_sha256: str | None = None,
) -> list[str]:
    """Launch a downloaded Windows setup installer cleanly, re-verifying SHA-256 if provided."""
    if not installer_path.exists():
        raise DownloadError(f"Installer file not found: {installer_path}")
    if expected_sha256 and not verify_update_sha256(installer_path, expected_sha256):
        raise DownloadError(f"Installer integrity check failed before launch: {installer_path.name}")
    cmd = [str(installer_path)]
    if not dry_run and sys.platform == "win32":
        subprocess.Popen(cmd)
    return cmd
