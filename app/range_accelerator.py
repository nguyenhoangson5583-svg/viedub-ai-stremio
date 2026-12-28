"""
Multi-Connection Parallel HTTP Range Accelerator (IDM / TorBox style).

Many free/shared movie hosts (such as Cloudflare R2 buckets) throttle a single TCP stream
to ~3-4 Mbps (too slow for 1080p/4K playback). Fetching 1 MB chunks in parallel across
6 concurrent HTTP Range connections multiplies sustained throughput by 4x-8x (16-45+ Mbps)
while using only ~8 MB of RAM!
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from typing import AsyncIterator

import httpx

_ACCEL_HTTP: httpx.AsyncClient | None = None
_ACCEL_REGISTRY: dict[str, "AccelTarget"] = {}


@dataclass
class AccelTarget:
    accel_id: str
    url: str
    total_size: int | None = None
    supports_range: bool = False
    content_type: str = "application/octet-stream"
    created_at: float = 0.0


def _client() -> httpx.AsyncClient:
    global _ACCEL_HTTP
    if _ACCEL_HTTP is None or _ACCEL_HTTP.is_closed:
        _ACCEL_HTTP = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=6.0, read=12.0, write=8.0, pool=8.0),
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=32, max_connections=64),
            headers={"User-Agent": "Mozilla/5.0 (SmartTV; Linux; Tizen/webOS) VieDubAI/4.0"},
        )
    return _ACCEL_HTTP


def register_accel_url(url: str) -> str:
    aid = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    if aid not in _ACCEL_REGISTRY:
        if len(_ACCEL_REGISTRY) > 120:
            oldest = sorted(_ACCEL_REGISTRY.items(), key=lambda kv: kv[1].created_at)[:60]
            for k, _ in oldest:
                _ACCEL_REGISTRY.pop(k, None)
        _ACCEL_REGISTRY[aid] = AccelTarget(accel_id=aid, url=url, created_at=time.monotonic())
    else:
        _ACCEL_REGISTRY[aid].url = url
        _ACCEL_REGISTRY[aid].created_at = time.monotonic()
    return aid


def get_accel_target(aid: str) -> AccelTarget | None:
    return _ACCEL_REGISTRY.get(aid)


async def probe_accel_target(target: AccelTarget) -> AccelTarget:
    """Fast 1-byte Range probe (~0.3s) to confirm total file size & 206 Range support."""
    if target.total_size is not None:
        return target
    try:
        r = await _client().get(target.url, headers={"Range": "bytes=0-0"})
        if r.status_code == 206:
            cr = r.headers.get("content-range", "")
            if "/" in cr:
                total_str = cr.rsplit("/", 1)[-1].strip()
                if total_str.isdigit():
                    target.total_size = int(total_str)
            target.supports_range = True
            target.content_type = r.headers.get("content-type") or target.content_type
            return target
        if r.status_code == 200:
            cl = r.headers.get("content-length", "")
            if cl.isdigit():
                target.total_size = int(cl)
            target.supports_range = r.headers.get("accept-ranges", "").lower() == "bytes"
            target.content_type = r.headers.get("content-type") or target.content_type
    except Exception:
        pass
    return target


async def stream_accelerated_range(
    target: AccelTarget,
    start: int = 0,
    end: int | None = None,
    connections: int = 6,
    chunk_bytes: int = 1_048_576,  # 1 MB per parallel HTTP Range request
) -> AsyncIterator[bytes]:
    """
    Stream `[start, end]` from `target.url` using `connections` parallel HTTP Range workers
    bounded to at most `connections + 2` MB in RAM. Yields bytes in strict sequential order!
    """
    await probe_accel_target(target)
    total = target.total_size

    if not target.supports_range or total is None:
        req_headers = (
            {"Range": f"bytes={start}-{end if end is not None else ''}"}
            if start > 0 or end is not None
            else {}
        )
        async with _client().stream("GET", target.url, headers=req_headers) as resp:
            async for block in resp.aiter_bytes(65536):
                yield block
        return

    actual_end = min(total - 1, end) if end is not None else (total - 1)
    if start > actual_end:
        return

    remaining = actual_end - start + 1
    if remaining <= int(chunk_bytes * 1.5):
        async with _client().stream("GET", target.url, headers={"Range": f"bytes={start}-{actual_end}"}) as resp:
            async for block in resp.aiter_bytes(65536):
                yield block
        return

    client = _client()
    sem = asyncio.Semaphore(connections)
    window = connections + 2  # Max ~8 MB RAM in-flight!

    async def _fetch_block(b_start: int, b_end: int) -> bytes:
        async with sem:
            last_err: Exception | None = None
            for attempt in range(3):
                try:
                    resp = await client.get(
                        target.url,
                        headers={"Range": f"bytes={b_start}-{b_end}"},
                    )
                    if resp.status_code in (200, 206) and resp.content:
                        return resp.content
                except Exception as exc:
                    last_err = exc
                await asyncio.sleep(0.2 * (attempt + 1))
            if last_err:
                raise last_err
            return b""

    in_flight: list[tuple[int, int, asyncio.Task[bytes]]] = []
    next_pos = start

    def _fill_window() -> None:
        nonlocal next_pos
        while len(in_flight) < window and next_pos <= actual_end:
            sz = 262_144 if next_pos == start else chunk_bytes
            b_end = min(actual_end, next_pos + sz - 1)
            task = asyncio.create_task(_fetch_block(next_pos, b_end))
            in_flight.append((next_pos, b_end, task))
            next_pos = b_end + 1

    _fill_window()
    try:
        while in_flight:
            _, _, task = in_flight.pop(0)
            _fill_window()
            data = await task
            if not data:
                break
            for off in range(0, len(data), 65536):
                yield data[off : off + 65536]
    finally:
        for _, _, t in in_flight:
            if not t.done():
                t.cancel()
