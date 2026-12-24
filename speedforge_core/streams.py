from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import importlib.util
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

from .backends import BackendSession, create_backend_session
from .models import DEFAULT_USER_AGENT, DownloadError, InterfaceInfo
from .progress import ProgressReporter, resolve_reporter
from .resolver import InterfaceAwareResolver
from .storage import resolve_output_paths, safe_replace, sanitize_filename

_STREAM_CTYPES = frozenset(
    {
        "application/vnd.apple.mpegurl",
        "application/x-mpegurl",
        "audio/mpegurl",
        "audio/x-mpegurl",
        "application/dash+xml",
    }
)


def is_stream_manifest(url: str, content_type: str = "") -> str | None:
    """Return 'hls' or 'dash' if URL/Content-Type looks like a streaming manifest."""
    path = urlparse(url).path.lower()
    ctype = content_type.split(";")[0].strip().lower()
    if path.endswith(".m3u8") or ctype in (
        "application/vnd.apple.mpegurl",
        "application/x-mpegurl",
        "audio/mpegurl",
        "audio/x-mpegurl",
    ):
        return "hls"
    if path.endswith(".mpd") or ctype == "application/dash+xml":
        return "dash"
    return None


@dataclass
class SegmentSpec:
    index: int
    url: str
    byte_range: tuple[int, int] | None = None
    key_uri: str | None = None
    key_iv: bytes | None = None
    is_init: bool = False


def _parse_attr_list(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in re.finditer(r'([A-Z0-9-]+)=("([^"]*)"|([^,]*))', raw):
        attrs[m.group(1)] = m.group(3) if m.group(3) is not None else m.group(4)
    return attrs


def _parse_byterange(spec: str, prev_end: int) -> tuple[int, int]:
    if "@" in spec:
        len_s, off_s = spec.split("@", 1)
        length = int(len_s)
        start = int(off_s)
    else:
        length = int(spec)
        start = prev_end + 1
    return (start, start + length - 1)


def _select_quality_item(items: list[tuple[int, int, object]], quality: str) -> object:
    """Pick from [(bandwidth, height, item), ...] by 'best', 'worst', or target height."""
    if not items:
        raise DownloadError("No media variants found in manifest")
    q = quality.strip().lower().rstrip("p")
    if q == "worst":
        return min(items, key=lambda x: (x[0], x[1]))[2]
    if q.isdigit():
        target_h = int(q)
        exact = [it for it in items if it[1] == target_h]
        if exact:
            return max(exact, key=lambda x: x[0])[2]
        # Closest height not exceeding target if possible
        under = [it for it in items if 0 < it[1] <= target_h]
        if under:
            return max(under, key=lambda x: (x[1], x[0]))[2]
    return max(items, key=lambda x: (x[1], x[0]))[2]


MAX_MANIFEST_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_DASH_SEGMENTS = 100_000


def _url_origin(url: str) -> tuple[str, str, int]:
    p = urlparse(url)
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    port = p.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def _strip_auth_headers_if_cross_origin(
    headers: dict[str, str] | None, origin_url: str | None, target_url: str
) -> dict[str, str] | None:
    if not headers or not origin_url:
        return headers
    if _url_origin(origin_url) == _url_origin(target_url):
        return headers
    sensitive = {"authorization", "proxy-authorization", "cookie"}
    return {k: v for k, v in headers.items() if k.lower() not in sensitive}


def _validate_stream_resource_url(target_url: str, *, origin_url: str | None = None, is_key: bool = False) -> None:
    parsed = urlparse(target_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        raise DownloadError(f"Blocked unsafe stream resource URL scheme: {target_url!r}")
    if is_key and origin_url:
        if urlparse(origin_url).scheme.lower() == "https" and scheme == "http":
            raise DownloadError(f"Blocked HTTPS-to-HTTP downgrade for stream key URI: {target_url!r}")


async def _fetch_bytes(
    session: BackendSession,
    url: str,
    byte_range: tuple[int, int] | None = None,
    *,
    max_bytes: int | None = None,
) -> bytes:
    headers = {"Range": f"bytes={byte_range[0]}-{byte_range[1]}"} if byte_range else None
    async with session.request("GET", url, headers=headers, allow_redirects=True) as resp:
        resp.raise_for_status()
        if max_bytes is None:
            return await resp.read()
        buf = bytearray()
        async for chunk in resp.iter_chunked(65536):
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise DownloadError(f"Response exceeds maximum allowed size ({max_bytes} bytes): {url}")
        return bytes(buf)


def parse_hls_master_extended(
    text: str, base_url: str, quality: str = "best"
) -> tuple[str, str | None, list[tuple[str, str]]]:
    """Return (video_playlist_url, optional_audio_playlist_url, [(lang_label, sub_playlist_url)])."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    audio_groups: dict[str, str] = {}
    subtitles: list[tuple[str, str]] = []
    seen_sub_urls: set[str] = set()
    variants: list[tuple[int, int, tuple[str, str | None]]] = []

    # Two-pass parse so #EXT-X-MEDIA:TYPE=AUDIO appearing after #EXT-X-STREAM-INF is still linked
    for ln in lines:
        if ln.startswith("#EXT-X-MEDIA:"):
            attrs = _parse_attr_list(ln.split(":", 1)[1])
            mtype = attrs.get("TYPE")
            if mtype == "AUDIO" and "URI" in attrs and "GROUP-ID" in attrs:
                gid = attrs["GROUP-ID"]
                if gid not in audio_groups or attrs.get("DEFAULT") == "YES":
                    audio_groups[gid] = urljoin(base_url, attrs["URI"])
            elif mtype == "SUBTITLES" and "URI" in attrs:
                sub_url = urljoin(base_url, attrs["URI"])
                if sub_url not in seen_sub_urls:
                    seen_sub_urls.add(sub_url)
                    label = attrs.get("LANGUAGE") or attrs.get("NAME") or f"sub{len(subtitles) + 1}"
                    subtitles.append((sanitize_filename(label, fallback="sub"), sub_url))

    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("#EXT-X-STREAM-INF:"):
            attrs = _parse_attr_list(ln.split(":", 1)[1])
            bw = int(attrs.get("BANDWIDTH", "0") or 0)
            res = attrs.get("RESOLUTION", "")
            height = int(res.split("x")[1]) if "x" in res else 0
            audio_gid = attrs.get("AUDIO")
            if i + 1 < len(lines) and not lines[i + 1].startswith("#"):
                v_url = urljoin(base_url, lines[i + 1])
                a_url = audio_groups.get(audio_gid) if audio_gid else None
                variants.append((bw, height, (v_url, a_url)))
                i += 1
        i += 1

    if not variants:
        return base_url, None, subtitles
    v_url, a_url = _select_quality_item(variants, quality)
    return v_url, a_url, subtitles


def parse_hls_master(text: str, base_url: str, quality: str = "best") -> tuple[str, str | None]:
    """Return (selected_video_playlist_url, optional_audio_playlist_url)."""
    v_url, a_url, _subs = parse_hls_master_extended(text, base_url, quality=quality)
    return v_url, a_url


def parse_hls_media_playlist(text: str, base_url: str) -> list[SegmentSpec]:
    """Parse an HLS media playlist into ordered SegmentSpec items."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    segments: list[SegmentSpec] = []
    cur_key_uri: str | None = None
    cur_key_iv: bytes | None = None
    next_byterange: tuple[int, int] | None = None
    prev_end = -1
    seq = 0

    for ln in lines:
        if ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            with contextlib.suppress(ValueError):
                seq = int(ln.split(":", 1)[1].strip())
        elif ln.startswith("#EXT-X-MAP:"):
            attrs = _parse_attr_list(ln.split(":", 1)[1])
            if "URI" in attrs:
                br = None
                if "BYTERANGE" in attrs:
                    br = _parse_byterange(attrs["BYTERANGE"], -1)
                segments.append(
                    SegmentSpec(
                        index=len(segments),
                        url=urljoin(base_url, attrs["URI"]),
                        byte_range=br,
                        is_init=True,
                    )
                )
        elif ln.startswith("#EXT-X-KEY:"):
            attrs = _parse_attr_list(ln.split(":", 1)[1])
            method = attrs.get("METHOD", "NONE").upper()
            if method == "NONE":
                cur_key_uri = None
                cur_key_iv = None
            elif method == "AES-128" and "URI" in attrs:
                cur_key_uri = urljoin(base_url, attrs["URI"])
                if "IV" in attrs:
                    iv_hex = attrs["IV"].lower().removeprefix("0x")
                    cur_key_iv = bytes.fromhex(iv_hex.zfill(32))
                else:
                    cur_key_iv = None
            else:
                raise DownloadError(f"Unsupported HLS encryption method: {method}")
        elif ln.startswith("#EXT-X-BYTERANGE:"):
            br = _parse_byterange(ln.split(":", 1)[1].strip(), prev_end)
            prev_end = br[1]
            next_byterange = br
        elif not ln.startswith("#"):
            iv = cur_key_iv
            if cur_key_uri and iv is None:
                iv = seq.to_bytes(16, "big")
            segments.append(
                SegmentSpec(
                    index=len(segments),
                    url=urljoin(base_url, ln),
                    byte_range=next_byterange,
                    key_uri=cur_key_uri,
                    key_iv=iv,
                )
            )
            next_byterange = None
            seq += 1

    return segments


def _expand_dash_template(
    tmpl: str,
    *,
    rep_id: str,
    bandwidth: int,
    number: int | None = None,
    time_val: int | None = None,
) -> str:
    out = tmpl.replace("$RepresentationID$", rep_id).replace("$Bandwidth$", str(bandwidth))
    if number is not None:
        out = re.sub(
            r"\$Number(?:%0(\d+)d)?\$",
            lambda m: str(number).zfill(int(m.group(1))) if m.group(1) else str(number),
            out,
        )
    if time_val is not None:
        out = re.sub(
            r"\$Time(?:%0(\d+)d)?\$",
            lambda m: str(time_val).zfill(int(m.group(1))) if m.group(1) else str(time_val),
            out,
        )
    return out


def parse_dash_mpd(xml_text: str, base_url: str, quality: str = "best") -> dict[str, list[SegmentSpec]]:
    """Parse a DASH MPD manifest into {'video': [...], 'audio': [...]} segment lists."""
    root = ET.fromstring(xml_text)

    def strip_ns(tag: str) -> str:
        return tag.split("}", 1)[-1]

    def find_child(el: ET.Element, name: str) -> ET.Element | None:
        for ch in el:
            if strip_ns(ch.tag) == name:
                return ch
        return None

    def find_children(el: ET.Element, name: str) -> list[ET.Element]:
        return [ch for ch in el if strip_ns(ch.tag) == name]

    mpd_base_el = find_child(root, "BaseURL")
    mpd_base = urljoin(base_url, mpd_base_el.text.strip()) if (mpd_base_el is not None and mpd_base_el.text) else base_url

    period = find_child(root, "Period")
    if period is None:
        raise DownloadError("Invalid DASH MPD: missing <Period>")

    # Parse mediaPresentationDuration if present (e.g. PT10.5S)
    total_duration_sec: float | None = None
    dur_attr = root.attrib.get("mediaPresentationDuration") or period.attrib.get("duration")
    if dur_attr:
        m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?$", dur_attr)
        if m:
            total_duration_sec = (
                int(m.group(1) or 0) * 3600
                + int(m.group(2) or 0) * 60
                + float(m.group(3) or 0)
            )

    period_base_el = find_child(period, "BaseURL")
    period_base = (
        urljoin(mpd_base, period_base_el.text.strip())
        if (period_base_el is not None and period_base_el.text)
        else mpd_base
    )

    tracks: dict[str, list[SegmentSpec]] = {}
    for aset in find_children(period, "AdaptationSet"):
        mime = (aset.attrib.get("mimeType") or aset.attrib.get("contentType") or "").lower()
        aset_base_el = find_child(aset, "BaseURL")
        aset_base = (
            urljoin(period_base, aset_base_el.text.strip())
            if (aset_base_el is not None and aset_base_el.text)
            else period_base
        )
        aset_tmpl = find_child(aset, "SegmentTemplate")

        reps = find_children(aset, "Representation")
        if not reps:
            continue

        candidates: list[tuple[int, int, ET.Element]] = []
        for rep in reps:
            bw = int(rep.attrib.get("bandwidth", "0") or 0)
            h = int(rep.attrib.get("height", "0") or 0)
            rep_mime = (rep.attrib.get("mimeType") or mime).lower()
            candidates.append((bw, h, rep))
            if not mime and rep_mime:
                mime = rep_mime

        if any(tok in mime for tok in ("text", "subtitle", "caption", "vtt", "ttml", "image")):
            continue
        kind = "audio" if "audio" in mime else "video"
        if kind in tracks:
            continue

        chosen_rep = _select_quality_item(candidates, quality if kind == "video" else "best")
        rep_id = chosen_rep.attrib.get("id", "0")
        rep_bw = int(chosen_rep.attrib.get("bandwidth", "0") or 0)
        rep_base_el = find_child(chosen_rep, "BaseURL")
        rep_base = (
            urljoin(aset_base, rep_base_el.text.strip())
            if (rep_base_el is not None and rep_base_el.text)
            else aset_base
        )

        segs: list[SegmentSpec] = []
        seg_list = find_child(chosen_rep, "SegmentList") or find_child(aset, "SegmentList")
        seg_tmpl = find_child(chosen_rep, "SegmentTemplate") or aset_tmpl

        if seg_list is not None:
            init_el = find_child(seg_list, "Initialization")
            if init_el is not None and "sourceURL" in init_el.attrib:
                segs.append(
                    SegmentSpec(
                        index=len(segs),
                        url=urljoin(rep_base, init_el.attrib["sourceURL"]),
                        is_init=True,
                    )
                )
            for su in find_children(seg_list, "SegmentURL"):
                media_attr = su.attrib.get("media", "")
                br = None
                if "mediaRange" in su.attrib:
                    s_b, e_b = su.attrib["mediaRange"].split("-", 1)
                    br = (int(s_b), int(e_b))
                segs.append(
                    SegmentSpec(
                        index=len(segs),
                        url=urljoin(rep_base, media_attr) if media_attr else rep_base,
                        byte_range=br,
                    )
                )
        elif seg_tmpl is not None:
            init_tmpl = seg_tmpl.attrib.get("initialization")
            if init_tmpl:
                init_rel = _expand_dash_template(init_tmpl, rep_id=rep_id, bandwidth=rep_bw)
                segs.append(
                    SegmentSpec(index=len(segs), url=urljoin(rep_base, init_rel), is_init=True)
                )
            media_tmpl = seg_tmpl.attrib.get("media", "")
            start_num = int(seg_tmpl.attrib.get("startNumber", "1") or 1)
            timescale = int(seg_tmpl.attrib.get("timescale", "1") or 1)
            timeline = find_child(seg_tmpl, "SegmentTimeline")
            if timeline is not None:
                cur_t = 0
                num = start_num
                for s_el in find_children(timeline, "S"):
                    if "t" in s_el.attrib:
                        cur_t = int(s_el.attrib["t"])
                    d = int(s_el.attrib["d"])
                    r = int(s_el.attrib.get("r", "0") or 0)
                    if r < 0:
                        raise DownloadError(f"Invalid negative DASH SegmentTimeline repeat count: {r}")
                    if len(segs) + r + 1 > MAX_DASH_SEGMENTS:
                        raise DownloadError(
                            f"DASH manifest exceeds maximum segment limit ({MAX_DASH_SEGMENTS})"
                        )
                    for _ in range(r + 1):
                        rel = _expand_dash_template(
                            media_tmpl,
                            rep_id=rep_id,
                            bandwidth=rep_bw,
                            number=num,
                            time_val=cur_t,
                        )
                        segs.append(SegmentSpec(index=len(segs), url=urljoin(rep_base, rel)))
                        cur_t += d
                        num += 1
            else:
                duration = int(seg_tmpl.attrib.get("duration", "0") or 0)
                if duration > 0 and total_duration_sec is not None:
                    count = max(1, int((total_duration_sec * timescale + duration - 1) // duration))
                    if count > MAX_DASH_SEGMENTS:
                        raise DownloadError(
                            f"DASH manifest exceeds maximum segment limit ({MAX_DASH_SEGMENTS})"
                        )
                    for idx in range(count):
                        num = start_num + idx
                        rel = _expand_dash_template(
                            media_tmpl,
                            rep_id=rep_id,
                            bandwidth=rep_bw,
                            number=num,
                            time_val=idx * duration,
                        )
                        segs.append(SegmentSpec(index=len(segs), url=urljoin(rep_base, rel)))
        elif rep_base_el is not None:
            segs.append(SegmentSpec(index=0, url=rep_base))

        if segs:
            tracks[kind] = segs

    if not tracks:
        raise DownloadError("No downloadable tracks found in DASH MPD manifest")
    return tracks


def _decrypt_aes128(data: bytes, key: bytes, iv: bytes) -> bytes:
    if importlib.util.find_spec("cryptography") is None:
        raise DownloadError(
            "HLS stream is AES-128 encrypted and requires 'cryptography'. Run: pip install cryptography"
        )
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    dec = cipher.decryptor()
    padded = dec.update(data) + dec.finalize()
    pad_len = padded[-1] if padded else 0
    if 1 <= pad_len <= 16 and padded.endswith(bytes([pad_len]) * pad_len):
        return padded[:-pad_len]
    return padded


async def _download_segment_track(
    segments: list[SegmentSpec],
    seg_dir: Path,
    ifaces: list[InterfaceInfo],
    headers: dict[str, str],
    ssl_setting: bool,
    timeout_sec: float,
    workers_per_iface: int,
    max_retries: int,
    backend: str,
    per_iface_dns: bool,
    label: str,
    reporter: ProgressReporter | None = None,
    external_stop_event: asyncio.Event | None = None,
    progress_callback: Callable[[dict], None] | None = None,
    proxy: str | None = None,
    use_doh: bool = False,
    quiet: bool = False,
    origin_url: str = "",
) -> list[Path]:
    seg_dir.mkdir(parents=True, exist_ok=True)
    queue: asyncio.Queue[tuple[SegmentSpec, int]] = asyncio.Queue()
    ordered_paths: list[Path] = []

    preexisting_bytes = 0
    for seg in segments:
        seg_path = seg_dir / f"seg_{seg.index:06d}.bin"
        ordered_paths.append(seg_path)
        if seg_path.exists():
            with contextlib.suppress(OSError):
                preexisting_bytes += seg_path.stat().st_size
        else:
            queue.put_nowait((seg, max_retries))

    if queue.empty():
        return ordered_paths

    key_cache: dict[str, bytes] = {}
    key_lock = asyncio.Lock()
    failures: list[str] = []
    sessions: list[BackendSession] = []
    cross_origin_sessions: dict[tuple[str, str, int], list[BackendSession]] = {}
    cross_origin_lock = asyncio.Lock()
    resolvers: list[InterfaceAwareResolver] = []
    primary_origin = _url_origin(origin_url) if origin_url else None
    has_sensitive_req_headers = any(
        k.lower() in ("authorization", "proxy-authorization", "cookie") for k in headers
    )
    iface_bytes: dict[str, int] = {i.name: 0 for i in ifaces}
    iface_last_bytes: dict[str, int] = {i.name: 0 for i in ifaces}
    iface_last_rate_t: dict[str, float] = {i.name: time.monotonic() for i in ifaces}
    iface_ema_bps: dict[str, float] = {i.name: 0.0 for i in ifaces}
    iface_errors: dict[str, int] = {i.name: 0 for i in ifaces}
    iface_quarantined_until: dict[str, float] = {i.name: 0.0 for i in ifaces}
    total_segs = len(segments)
    done_segs = total_segs - queue.qsize()
    total_bytes_done = preexisting_bytes
    track_t0 = time.monotonic()
    last_cb_time = 0.0

    def _update_iface_rates(now_t: float, force: bool = False) -> None:
        for i in ifaces:
            dt = now_t - iface_last_rate_t[i.name]
            if force and dt >= 0.05 or dt >= 0.5:
                delta = max(0, iface_bytes[i.name] - iface_last_bytes[i.name])
                inst = delta / max(dt, 0.001)
                prev = iface_ema_bps[i.name]
                iface_ema_bps[i.name] = inst if prev == 0.0 else (0.6 * prev + 0.4 * inst)
                iface_last_bytes[i.name] = iface_bytes[i.name]
                iface_last_rate_t[i.name] = now_t

    def _emit_progress(force: bool = False) -> None:
        nonlocal last_cb_time
        now_t = time.monotonic()
        _update_iface_rates(now_t, force=force)
        if progress_callback is None:
            return
        if not force and (now_t - last_cb_time) < 0.25:
            return
        last_cb_time = now_t
        combined_bps = sum(iface_ema_bps.values())
        if combined_bps <= 0.0 and total_bytes_done > preexisting_bytes:
            elapsed_t = max(now_t - track_t0, 0.001)
            combined_bps = (total_bytes_done - preexisting_bytes) / elapsed_t
        est_total = (
            int((total_bytes_done / done_segs) * total_segs)
            if done_segs > 0 and total_bytes_done > 0
            else None
        )
        with contextlib.suppress(Exception):
            progress_callback(
                {
                    "total_size": est_total,
                    "completed_bytes": total_bytes_done,
                    "speed_bps": round(combined_bps, 1),
                    "interfaces": {
                        i.name: {
                            "ip": i.ip,
                            "bytes": iface_bytes.get(i.name, 0),
                            "bps": round(iface_ema_bps.get(i.name, 0.0), 1),
                            "workers": workers_per_iface,
                            "available": now_t >= iface_quarantined_until.get(i.name, 0.0),
                        }
                        for i in ifaces
                    },
                }
            )

    req_headers = dict(headers)
    req_headers.setdefault("User-Agent", DEFAULT_USER_AGENT)
    req_headers.setdefault("Accept", "*/*")
    req_headers["Accept-Encoding"] = "identity"

    rep = resolve_reporter(reporter)
    progress = rep.create_progress(disabled=quiet, spinner_name="line")

    try:
        with progress:
            total_task = progress.add_task(
                f"[bold green]{label}", total=len(segments), completed=len(segments) - queue.qsize()
            )
            iface_tasks = []
            for iface in ifaces:
                res = (
                    InterfaceAwareResolver(iface, use_doh=use_doh)
                    if (per_iface_dns and not proxy and backend in ("auto", "aiohttp"))
                    else None
                )
                if res is not None:
                    resolvers.append(res)
                sess = create_backend_session(
                    backend,
                    iface=iface,
                    limit=workers_per_iface,
                    ssl_setting=ssl_setting,
                    timeout_sec=timeout_sec,
                    headers=req_headers,
                    resolver=res,
                    proxy=proxy,
                    per_iface_dns=per_iface_dns,
                    use_doh=use_doh,
                )
                sessions.append(sess)
                iface_tasks.append(
                    progress.add_task(f"[cyan]{iface.short_name} ({iface.ip})", total=None)
                )

            async def _get_sessions_for_url(target_url: str, primary_sess: BackendSession) -> list[BackendSession]:
                if not primary_origin or not has_sensitive_req_headers:
                    return [primary_sess] + [s for s in sessions if s is not primary_sess]
                tgt_origin = _url_origin(target_url)
                if tgt_origin == primary_origin:
                    return [primary_sess] + [s for s in sessions if s is not primary_sess]
                async with cross_origin_lock:
                    pool = cross_origin_sessions.get(tgt_origin)
                    if pool is None:
                        safe_hdrs = _strip_auth_headers_if_cross_origin(req_headers, origin_url, target_url) or {}
                        pool = []
                        for i_obj, r_obj in zip(ifaces, resolvers + [None] * max(0, len(ifaces) - len(resolvers))):
                            pool.append(
                                create_backend_session(
                                    backend,
                                    iface=i_obj,
                                    limit=workers_per_iface,
                                    ssl_setting=ssl_setting,
                                    timeout_sec=timeout_sec,
                                    headers=safe_hdrs,
                                    resolver=r_obj,
                                    proxy=proxy,
                                    per_iface_dns=per_iface_dns,
                                    use_doh=use_doh,
                                )
                            )
                        cross_origin_sessions[tgt_origin] = pool
                return pool

            async def seg_worker(sess: BackendSession, iface_obj: InterfaceInfo, iface_tid) -> None:
                nonlocal done_segs, total_bytes_done
                while not failures:
                    if external_stop_event is not None and external_stop_event.is_set():
                        return
                    now_t = time.monotonic()
                    if now_t < iface_quarantined_until.get(iface_obj.name, 0.0):
                        other_healthy = any(
                            other.name != iface_obj.name
                            and now_t >= iface_quarantined_until.get(other.name, 0.0)
                            for other in ifaces
                        )
                        if other_healthy and not queue.empty():
                            if external_stop_event is not None:
                                with contextlib.suppress(asyncio.TimeoutError):
                                    await asyncio.wait_for(external_stop_event.wait(), timeout=0.5)
                            else:
                                await asyncio.sleep(0.5)
                            continue
                    try:
                        seg, retries = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    try:
                        _validate_stream_resource_url(seg.url, origin_url=origin_url or None, is_key=False)
                        seg_pool = await _get_sessions_for_url(seg.url, sess)
                        raw = await _fetch_bytes(seg_pool[0], seg.url, seg.byte_range)
                        if seg.key_uri:
                            _validate_stream_resource_url(seg.key_uri, origin_url=origin_url or None, is_key=True)
                            async with key_lock:
                                if seg.key_uri not in key_cache:
                                    # Try primary session first, then fail over to alternate adapters
                                    ordered_sessions = await _get_sessions_for_url(seg.key_uri, sess)
                                    key_err: Exception | None = None
                                    for ks in ordered_sessions:
                                        try:
                                            key_cache[seg.key_uri] = await _fetch_bytes(
                                                ks, seg.key_uri, max_bytes=1024 * 1024
                                            )
                                            key_err = None
                                            break
                                        except Exception as exc_k:
                                            key_err = exc_k
                                    if key_err is not None:
                                        raise key_err
                                key_bytes = key_cache[seg.key_uri]
                            raw = _decrypt_aes128(raw, key_bytes, seg.key_iv or (b"\x00" * 16))
                        tmp_seg = seg_dir / f"seg_{seg.index:06d}.tmp"
                        tmp_seg.write_bytes(raw)
                        safe_replace(tmp_seg, seg_dir / f"seg_{seg.index:06d}.bin")
                        done_segs += 1
                        total_bytes_done += len(raw)
                        if done_segs == 1 or done_segs % 16 == 0:
                            try:
                                free_b = shutil.disk_usage(seg_dir).free
                                est_rem = max(0, int((total_bytes_done / max(done_segs, 1)) * (total_segs - done_segs)))
                                if free_b < est_rem:
                                    failures.append(
                                        f"Insufficient disk space: need ~{est_rem / (1024**2):.1f} MB, "
                                        f"only {free_b / (1024**2):.1f} MB free."
                                    )
                                    return
                            except OSError:
                                pass
                        iface_bytes[iface_obj.name] = iface_bytes.get(iface_obj.name, 0) + len(raw)
                        iface_errors[iface_obj.name] = 0
                        iface_quarantined_until[iface_obj.name] = 0.0
                        now_ok = time.monotonic()
                        _update_iface_rates(now_ok)
                        if_mbs = iface_ema_bps[iface_obj.name] / 1_000_000
                        if_mbps = (iface_ema_bps[iface_obj.name] * 8) / 1_000_000
                        progress.update(total_task, advance=1)
                        progress.update(
                            iface_tid,
                            advance=len(raw),
                            description=(
                                f"[cyan]{iface_obj.short_name} ({iface_obj.ip}) "
                                f"[w={workers_per_iface}][/cyan] "
                                f"[bold]{if_mbs:.1f} MB/s ({if_mbps:.1f} Mbps)[/bold]"
                            ),
                        )
                        _emit_progress()
                    except Exception as exc:
                        if external_stop_event is not None and external_stop_event.is_set():
                            return
                        iface_errors[iface_obj.name] = iface_errors.get(iface_obj.name, 0) + 1
                        err_cnt = iface_errors[iface_obj.name]
                        other_healthy = any(
                            other.name != iface_obj.name
                            and time.monotonic() >= iface_quarantined_until.get(other.name, 0.0)
                            for other in ifaces
                        )
                        if err_cnt >= 3 and other_healthy:
                            q_dur = min(2.0 * (err_cnt - 2), 15.0)
                            iface_quarantined_until[iface_obj.name] = time.monotonic() + q_dur
                            progress.update(
                                iface_tid,
                                description=f"[yellow]{iface_obj.short_name} ({iface_obj.ip}) [retrying]",
                            )
                        if retries > 0:
                            await queue.put((seg, retries - 1))
                            backoff = min(0.5 * (max_retries - retries + 1), 3.0)
                            if external_stop_event is not None:
                                with contextlib.suppress(asyncio.TimeoutError):
                                    await asyncio.wait_for(external_stop_event.wait(), timeout=backoff)
                            else:
                                await asyncio.sleep(backoff)
                        else:
                            failures.append(f"Segment {seg.index} ({seg.url}): {exc}")
                    finally:
                        queue.task_done()

            worker_tasks = [
                asyncio.create_task(seg_worker(sess, iface_obj, tid))
                for sess, iface_obj, tid in zip(sessions, ifaces, iface_tasks)
                for _ in range(workers_per_iface)
            ]
            await asyncio.gather(*worker_tasks)
            _emit_progress(force=True)
    finally:
        for s in sessions:
            await s.close()
        for pool in cross_origin_sessions.values():
            for s in pool:
                with contextlib.suppress(Exception):
                    await s.close()
        for r in resolvers:
            with contextlib.suppress(Exception):
                await r.close()

    if external_stop_event is not None and external_stop_event.is_set():
        raise KeyboardInterrupt()
    if failures:
        raise DownloadError(failures[0])
    return ordered_paths


def _concat_files(parts: list[Path], out_file: Path) -> None:
    with open(out_file, "wb") as dst:
        for p in parts:
            with open(p, "rb") as src:
                shutil.copyfileobj(src, dst, length=1024 * 1024)


async def download_stream(
    url: str,
    output: str | None,
    candidates: list[InterfaceInfo],
    *,
    stream_kind: str,
    quality: str = "best",
    workers_per_iface: int = 4,
    overwrite: bool = False,
    restart: bool = False,
    custom_headers: dict[str, str] | None = None,
    ssl_setting: bool = True,
    timeout_sec: float = 25.0,
    max_retries: int = 5,
    backend: str = "auto",
    per_iface_dns: bool = True,
    reporter: ProgressReporter | None = None,
    external_stop_event: asyncio.Event | None = None,
    progress_callback: Callable[[dict], None] | None = None,
    proxy: str | None = None,
    use_doh: bool = False,
    quiet: bool = False,
) -> Path:
    """Download HLS (.m3u8) or DASH (.mpd) streams in parallel across all active interfaces."""
    rep = resolve_reporter(reporter)
    req_headers = dict(custom_headers or {})
    req_headers.setdefault("User-Agent", DEFAULT_USER_AGENT)
    req_headers.setdefault("Accept", "*/*")
    req_headers["Accept-Encoding"] = "identity"

    # Fetch manifest using first working candidate interface
    manifest_text = ""
    manifest_final_url = url
    manifest_iface = candidates[0]
    last_err = ""
    for iface in candidates:
        sess = create_backend_session(
            backend,
            iface=iface,
            limit=2,
            ssl_setting=ssl_setting,
            timeout_sec=timeout_sec,
            headers=req_headers,
            proxy=proxy,
            per_iface_dns=per_iface_dns,
            use_doh=use_doh,
        )
        try:
            async with sess.request("GET", url, allow_redirects=True) as resp:
                resp.raise_for_status()
                manifest_final_url = resp.url
                buf = bytearray()
                async for part in resp.iter_chunked(65536):
                    buf.extend(part)
                    if len(buf) > MAX_MANIFEST_BYTES:
                        raise DownloadError(
                            f"Stream manifest exceeds maximum size ({MAX_MANIFEST_BYTES} bytes)"
                        )
                manifest_text = bytes(buf).decode("utf-8", errors="replace")
                manifest_iface = iface
                break
        except Exception as exc:
            last_err = f"{iface.name}: {exc}"
        finally:
            await sess.close()
    if not manifest_text:
        raise DownloadError(f"Failed to fetch stream manifest: {last_err}")

    tracks: dict[str, list[SegmentSpec]] = {}
    subtitle_playlists: list[tuple[str, str]] = []
    if stream_kind == "hls":
        v_url, a_url, subtitle_playlists = parse_hls_master_extended(
            manifest_text, manifest_final_url, quality=quality
        )
        sess = create_backend_session(
            backend,
            iface=manifest_iface,
            limit=2,
            ssl_setting=ssl_setting,
            timeout_sec=timeout_sec,
            headers=req_headers,
            proxy=proxy,
            per_iface_dns=per_iface_dns,
            use_doh=use_doh,
        )
        try:
            if v_url != manifest_final_url:
                _validate_stream_resource_url(v_url, origin_url=manifest_final_url)
                v_sess = sess
                close_v = False
                if _url_origin(v_url) != _url_origin(manifest_final_url):
                    v_sess = create_backend_session(
                        backend,
                        iface=manifest_iface,
                        limit=2,
                        ssl_setting=ssl_setting,
                        timeout_sec=timeout_sec,
                        headers=_strip_auth_headers_if_cross_origin(req_headers, manifest_final_url, v_url) or {},
                        proxy=proxy,
                        per_iface_dns=per_iface_dns,
                        use_doh=use_doh,
                    )
                    close_v = True
                try:
                    v_text = (
                        await _fetch_bytes(v_sess, v_url, max_bytes=MAX_MANIFEST_BYTES)
                    ).decode("utf-8", errors="replace")
                finally:
                    if close_v:
                        await v_sess.close()
            else:
                v_text = manifest_text
            tracks["video"] = parse_hls_media_playlist(v_text, v_url)
            if a_url:
                _validate_stream_resource_url(a_url, origin_url=manifest_final_url)
                a_sess = sess
                close_a = False
                if _url_origin(a_url) != _url_origin(manifest_final_url):
                    a_sess = create_backend_session(
                        backend,
                        iface=manifest_iface,
                        limit=2,
                        ssl_setting=ssl_setting,
                        timeout_sec=timeout_sec,
                        headers=_strip_auth_headers_if_cross_origin(req_headers, manifest_final_url, a_url) or {},
                        proxy=proxy,
                        per_iface_dns=per_iface_dns,
                        use_doh=use_doh,
                    )
                    close_a = True
                try:
                    a_text = (
                        await _fetch_bytes(a_sess, a_url, max_bytes=MAX_MANIFEST_BYTES)
                    ).decode("utf-8", errors="replace")
                finally:
                    if close_a:
                        await a_sess.close()
                tracks["audio"] = parse_hls_media_playlist(a_text, a_url)
        finally:
            await sess.close()
        default_ext = ".mp4" if ("audio" in tracks or any(s.is_init for s in tracks["video"])) else ".ts"
    else:
        tracks = parse_dash_mpd(manifest_text, manifest_final_url, quality=quality)
        default_ext = ".mp4"

    raw_name = Path(urlparse(manifest_final_url).path).stem or "stream"
    detected_name = sanitize_filename(raw_name + default_ext)
    final_path, part_path, _ = resolve_output_paths(
        output, detected_name, overwrite=overwrite, restart=restart
    )
    if final_path.parent and str(final_path.parent) != ".":
        final_path.parent.mkdir(parents=True, exist_ok=True)

    seg_root = final_path.with_name(final_path.name + ".segments")
    if restart and seg_root.exists():
        shutil.rmtree(seg_root, ignore_errors=True)

    t0 = time.monotonic()
    track_files: dict[str, Path] = {}
    for kind, segs in tracks.items():
        if not segs:
            continue
        rep.log(
            f"[cyan]Downloading {stream_kind.upper()} {kind} track:[/cyan] {len(segs)} segment(s) across {len(candidates)} interface(s)"
        )
        seg_paths = await _download_segment_track(
            segs,
            seg_root / kind,
            candidates,
            req_headers,
            ssl_setting,
            timeout_sec,
            workers_per_iface,
            max_retries,
            backend,
            per_iface_dns,
            label=f"{stream_kind.upper()} {kind.upper()}",
            reporter=rep,
            external_stop_event=external_stop_event,
            progress_callback=progress_callback,
            proxy=proxy,
            use_doh=use_doh,
            quiet=quiet,
            origin_url=manifest_final_url,
        )
        joined = seg_root / f"{kind}.joined.part"
        await asyncio.to_thread(_concat_files, seg_paths, joined)
        track_files[kind] = joined

    if not track_files:
        shutil.rmtree(seg_root, ignore_errors=True)
        raise DownloadError(f"No downloadable segments found in {stream_kind.upper()} manifest: {url}")

    if len(track_files) == 1:
        only_file = next(iter(track_files.values()))
        safe_replace(only_file, part_path)
        safe_replace(part_path, final_path)
    elif "video" in track_files and "audio" in track_files:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            ext_low = final_path.suffix.lower().lstrip(".")
            fmt_map = {"mp4": "mp4", "m4v": "mp4", "mkv": "matroska", "webm": "webm", "ts": "mpegts", "mov": "mov"}
            mux_fmt = fmt_map.get(ext_low, "mp4")
            mux_cmd = [
                ffmpeg,
                "-y",
                "-i",
                str(track_files["video"]),
                "-i",
                str(track_files["audio"]),
                "-c",
                "copy",
                "-f",
                mux_fmt,
                str(part_path),
            ]
            proc = await asyncio.to_thread(
                subprocess.run, mux_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
            if proc.returncode != 0:
                err_msg = proc.stderr.decode(errors="replace")[:300].strip()
                v_out = final_path.with_name(f"{final_path.stem}.video{final_path.suffix}")
                a_out = final_path.with_name(f"{final_path.stem}.audio{final_path.suffix}")
                safe_replace(track_files["video"], v_out)
                safe_replace(track_files["audio"], a_out)
                rep.log(
                    f"[yellow]ffmpeg mux failed ({err_msg}); saved separate tracks: {v_out} and {a_out}[/yellow]"
                )
                final_path = v_out
            else:
                safe_replace(part_path, final_path)
        else:
            v_out = final_path.with_name(f"{final_path.stem}.video{final_path.suffix}")
            a_out = final_path.with_name(f"{final_path.stem}.audio{final_path.suffix}")
            safe_replace(track_files["video"], v_out)
            safe_replace(track_files["audio"], a_out)
            rep.log(
                f"[yellow]ffmpeg not found; saved separate tracks: {v_out} and {a_out}[/yellow]"
            )
            final_path = v_out

    shutil.rmtree(seg_root, ignore_errors=True)

    # Save HLS subtitle sidecars (.vtt) when present
    if subtitle_playlists:
        sub_sessions: dict[tuple[str, str, int], BackendSession] = {}
        try:
            for lang_label, sub_url in subtitle_playlists:
                with contextlib.suppress(Exception):
                    _validate_stream_resource_url(sub_url, origin_url=manifest_final_url)
                    sub_origin = _url_origin(sub_url)
                    sub_sess = sub_sessions.get(sub_origin)
                    if sub_sess is None:
                        sub_sess = create_backend_session(
                            backend,
                            iface=manifest_iface,
                            limit=2,
                            ssl_setting=ssl_setting,
                            timeout_sec=timeout_sec,
                            headers=_strip_auth_headers_if_cross_origin(
                                req_headers, manifest_final_url, sub_url
                            ) or {},
                            proxy=proxy,
                            per_iface_dns=per_iface_dns,
                            use_doh=use_doh,
                        )
                        sub_sessions[sub_origin] = sub_sess
                    sub_raw = await _fetch_bytes(sub_sess, sub_url, max_bytes=MAX_MANIFEST_BYTES)
                    sub_text = sub_raw.decode("utf-8", errors="replace")
                    if "#EXTM3U" in sub_text:
                        sub_segs = parse_hls_media_playlist(sub_text, sub_url)
                        chunks_out: list[bytes] = []
                        for s_spec in sub_segs:
                            _validate_stream_resource_url(s_spec.url, origin_url=manifest_final_url)
                            seg_origin = _url_origin(s_spec.url)
                            seg_sess = sub_sessions.get(seg_origin)
                            if seg_sess is None:
                                seg_sess = create_backend_session(
                                    backend,
                                    iface=manifest_iface,
                                    limit=2,
                                    ssl_setting=ssl_setting,
                                    timeout_sec=timeout_sec,
                                    headers=_strip_auth_headers_if_cross_origin(
                                        req_headers, manifest_final_url, s_spec.url
                                    ) or {},
                                    proxy=proxy,
                                    per_iface_dns=per_iface_dns,
                                    use_doh=use_doh,
                                )
                                sub_sessions[seg_origin] = seg_sess
                            chunks_out.append(await _fetch_bytes(seg_sess, s_spec.url, s_spec.byte_range))
                        sub_raw = b"\n".join(chunks_out)
                    sub_path = final_path.with_name(f"{final_path.stem}.{lang_label}.vtt")
                    sub_path.write_bytes(sub_raw)
                    rep.log(f"[cyan]Saved subtitle track:[/cyan] {sub_path.name}")
        finally:
            for s in sub_sessions.values():
                with contextlib.suppress(Exception):
                    await s.close()

    elapsed = max(time.monotonic() - t0, 0.001)
    size_mb = final_path.stat().st_size / (1024 * 1024) if final_path.exists() else 0.0
    rep.log(
        f"[bold green]Stream complete:[/bold green] {final_path} ({size_mb:.2f} MB in {elapsed:.1f}s)"
    )
    return final_path
