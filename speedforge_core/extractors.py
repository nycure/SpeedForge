from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import importlib.util
import re
from urllib.parse import urlparse

from .models import DownloadError
from .storage import sanitize_filename


@dataclass(frozen=True)
class ExtractedMedia:
    url: str
    filename: str
    headers: dict[str, str] = field(default_factory=dict)
    is_manifest: bool = False
    filesize: int | None = None


def is_ytdlp_available() -> bool:
    return importlib.util.find_spec("yt_dlp") is not None


def _select_format_string(quality: str) -> str:
    q = quality.strip().lower().rstrip("p")
    if q == "worst":
        return "worst[ext=mp4]/worst"
    if q.isdigit():
        return f"best[height<={int(q)}][protocol^=http]/best[height<={int(q)}]/best"
    return "best[protocol^=http][vcodec!=none][acodec!=none]/best[vcodec!=none][acodec!=none]/best"


def resolve_media_url_sync(
    page_url: str,
    *,
    quality: str = "best",
    headers: dict[str, str] | None = None,
) -> ExtractedMedia:
    """Resolve a direct downloadable stream URL + headers using yt-dlp (no download)."""
    if not is_ytdlp_available():
        raise DownloadError("Media extractor requires 'yt-dlp'. Run: pip install yt-dlp")

    import yt_dlp

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "format": _select_format_string(quality),
    }
    if headers:
        ydl_opts["http_headers"] = dict(headers)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(page_url, download=False)
    except Exception as exc:
        raise DownloadError(f"yt-dlp failed to resolve {page_url}: {exc}") from exc

    if not isinstance(info, dict):
        raise DownloadError("yt-dlp returned no media metadata")

    # Handle single-entry playlist wrappers cleanly
    if "entries" in info and isinstance(info["entries"], list) and info["entries"]:
        info = info["entries"][0]

    direct_url = info.get("url")
    if not direct_url and isinstance(info.get("requested_formats"), list):
        # Prefer first HTTP progressive/manifest URL if separate formats were selected
        for fmt in info["requested_formats"]:
            if isinstance(fmt, dict) and fmt.get("url"):
                direct_url = fmt["url"]
                break

    if not direct_url:
        raise DownloadError("yt-dlp could not find a direct downloadable stream URL")
    parsed_direct = urlparse(str(direct_url))
    if parsed_direct.scheme.lower() not in ("http", "https") or not parsed_direct.netloc:
        raise DownloadError(f"yt-dlp returned unsupported URL scheme: {direct_url!r}")

    title = str(info.get("title") or "media")
    ext = re.sub(r"[^a-zA-Z0-9]", "", str(info.get("ext") or "mp4")) or "mp4"
    filename = sanitize_filename(f"{title}.{ext}")

    extracted_headers: dict[str, str] = {}
    if isinstance(info.get("http_headers"), dict):
        extracted_headers.update({str(k): str(v) for k, v in info["http_headers"].items()})
    if headers:
        extracted_headers.update(headers)

    proto = str(info.get("protocol") or "").lower()
    is_manifest = "m3u8" in proto or "dash" in proto or str(direct_url).lower().endswith((".m3u8", ".mpd"))
    filesize = info.get("filesize") or info.get("filesize_approx")
    return ExtractedMedia(
        url=str(direct_url),
        filename=filename,
        headers=extracted_headers,
        is_manifest=is_manifest,
        filesize=int(filesize) if isinstance(filesize, int) else None,
    )


async def resolve_media_url(
    page_url: str,
    *,
    quality: str = "best",
    headers: dict[str, str] | None = None,
) -> ExtractedMedia:
    return await asyncio.to_thread(
        resolve_media_url_sync, page_url, quality=quality, headers=headers
    )
