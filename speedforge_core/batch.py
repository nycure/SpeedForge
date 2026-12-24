from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import re
from urllib.parse import urlparse

from .engine import download_file
from .models import DownloadError, InterfaceInfo
from .post_actions import run_post_actions
from .progress import ProgressReporter, resolve_reporter
from .storage import sanitize_filename
from .streams import download_stream, is_stream_manifest

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _validate_batch_output_common(raw: str) -> str:
    text = raw.strip()
    if "\x00" in text:
        raise DownloadError("Batch output path contains NUL byte")
    if text.startswith(("\\\\", "//")):
        raise DownloadError(f"Unsafe UNC/network path rejected in batch output: {text!r}")
    norm_parts = text.replace("\\", "/").split("/")
    if ".." in norm_parts:
        raise DownloadError(f"Path traversal ('..') rejected in batch output: {text!r}")
    return text


def _resolve_batch_output(entry_output: str | None, output_dir: str | None) -> str | None:
    if not entry_output:
        return output_dir
    text = _validate_batch_output_common(entry_output)
    if not output_dir:
        return text
    if text.startswith(("/", "\\")) or _WIN_DRIVE_RE.match(text) or Path(text).is_absolute():
        raise DownloadError(
            f"Batch entry output cannot override --output directory with an absolute path: {text!r}"
        )
    base_dir = Path(output_dir).expanduser().resolve()
    leaf = sanitize_filename(text.replace("\\", "/").split("/")[-1])
    candidate = (base_dir / leaf).resolve()
    try:
        candidate.relative_to(base_dir)
    except ValueError as exc:
        raise DownloadError(f"Batch output escapes output directory: {text!r}") from exc
    return str(candidate)


@dataclass(frozen=True)
class BatchEntry:
    url: str
    output: str | None = None


def parse_batch_file(path: Path) -> list[BatchEntry]:
    """Parse a batch URLs file supporting `<url>` or `<url> | <output>` lines."""
    if not path.exists():
        raise DownloadError(f"Batch input file not found: {path}")
    entries: list[BatchEntry] = []
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out_name: str | None = None
        if "|" in line:
            url_part, out_part = line.split("|", 1)
            url_str = url_part.strip()
            out_name = out_part.strip() or None
        elif "\t" in line:
            url_part, out_part = line.split("\t", 1)
            url_str = url_part.strip()
            out_name = out_part.strip() or None
        else:
            url_str = line
        parsed = urlparse(url_str)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise DownloadError(f"Invalid URL on line {line_no} of {path}: {url_str!r}")
        if out_name is not None:
            out_name = _validate_batch_output_common(out_name)
        entries.append(BatchEntry(url=url_str, output=out_name))
    if not entries:
        raise DownloadError(f"No URLs found in batch file: {path}")
    return entries


async def run_batch_downloads(
    entries: list[BatchEntry],
    candidates: list[InterfaceInfo],
    *,
    output_dir: str | None = None,
    max_jobs: int = 1,
    extract: bool = False,
    extract_dir: Path | None = None,
    notify: bool = False,
    power_action: str | None = None,
    stream_quality: str = "best",
    force_stream: bool = False,
    reporter: ProgressReporter | None = None,
    **download_kwargs,
) -> tuple[list[Path], list[tuple[str, str]]]:
    """Download a batch of URLs sequentially or with bounded job concurrency."""
    rep = resolve_reporter(reporter)
    sem = asyncio.Semaphore(max(1, max_jobs))
    succeeded: list[Path] = []
    failed: list[tuple[str, str]] = []
    shared_stop = download_kwargs.get("external_stop_event") or asyncio.Event()
    concurrent = max_jobs > 1
    from urllib.parse import urlparse

    async def _run_one(entry: BatchEntry, idx: int) -> None:
        async with sem:
            if shared_stop.is_set():
                return
            rep.log(f"\n[bold cyan][Job {idx}/{len(entries)}][/bold cyan] {entry.url}")
            try:
                target_out = _resolve_batch_output(entry.output, output_dir)
                detected_kind = is_stream_manifest(entry.url)
                path_low = urlparse(entry.url).path.lower()
                forced_mode = download_kwargs.get("stream_mode")
                if forced_mode in ("hls", "dash"):
                    stream_kind = forced_mode
                elif force_stream:
                    stream_kind = detected_kind or ("dash" if path_low.endswith(".mpd") else "hls")
                else:
                    stream_kind = detected_kind
                if stream_kind:
                    res_path = await download_stream(
                        url=entry.url,
                        output=target_out,
                        candidates=candidates,
                        stream_kind=stream_kind,
                        quality=stream_quality,
                        workers_per_iface=download_kwargs.get("workers_per_iface", 4),
                        overwrite=download_kwargs.get("overwrite", False),
                        restart=download_kwargs.get("restart", False),
                        custom_headers=download_kwargs.get("custom_headers"),
                        ssl_setting=download_kwargs.get("ssl_setting", True),
                        timeout_sec=download_kwargs.get("timeout_sec", 25.0),
                        max_retries=download_kwargs.get("max_retries", 5),
                        backend=download_kwargs.get("backend", "auto"),
                        per_iface_dns=download_kwargs.get("per_iface_dns", True),
                        reporter=rep,
                        external_stop_event=shared_stop,
                        progress_callback=download_kwargs.get("progress_callback"),
                        proxy=download_kwargs.get("proxy"),
                        use_doh=download_kwargs.get("use_doh", False),
                        quiet=True if concurrent else download_kwargs.get("quiet", False),
                    )
                else:
                    dl_kw = {
                        k: v
                        for k, v in download_kwargs.items()
                        if k not in ("external_stop_event", "stream_mode", "quiet")
                    }
                    res_path = await download_file(
                        url=entry.url,
                        output=target_out,
                        candidates=candidates,
                        reporter=rep,
                        external_stop_event=shared_stop,
                        quiet=True if concurrent else download_kwargs.get("quiet", False),
                        **dl_kw,
                    )
                if extract:
                    run_post_actions(res_path, extract=True, extract_dir=extract_dir)
                succeeded.append(res_path)
            except Exception as exc:
                rep.log(f"[red]Job {idx} failed:[/red] {exc}")
                failed.append((entry.url, str(exc)))

    await asyncio.gather(*(_run_one(e, i) for i, e in enumerate(entries, start=1)))

    if notify and succeeded:
        from .post_actions import send_windows_notification

        send_windows_notification(
            "SpeedForge Batch Complete",
            f"Completed {len(succeeded)}/{len(entries)} download(s).",
        )
    if power_action and power_action != "none" and not failed:
        from .post_actions import execute_power_action

        execute_power_action(power_action)

    return succeeded, failed
