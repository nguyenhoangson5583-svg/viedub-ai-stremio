"""
Adaptive C-Accelerated aiohttp Multi-Connection HTTP Range Accelerator (v5.1).

Many free/shared movie hosts (such as Cloudflare R2 buckets) throttle a single TCP stream
to ~3.4 Mbps even inside Singapore datacenters. Using compiled C `aiohttp` (`llhttp`) with:
- Adaptive ramp-up: single 256 KB initial chunk (zero wasted bandwidth on MKV header/Cues probes)
- 6 parallel 1.5 MB HTTP Range connections once sequential streaming starts (~10.5 MB max RAM)
multiplies sustained throughput to 16-30+ Mbps with minimal Python CPU on Render 0.1 vCPU.
"""
from __future__ import annotations

import asyncio
import hashlib
import socket
import time
from dataclasses import dataclass
from typing import AsyncIterator

import aiohttp

_ACCEL_SESSION: aiohttp.ClientSession | None = None
_ACCEL_REGISTRY: dict[str, "AccelTarget"] = {}
_UA = "Mozilla/5.0 (SmartTV; Linux; Tizen/webOS) VieDubAI/5.1"


@dataclass
class AccelTarget:
    accel_id: str
    url: str
    total_size: int | None = None
    supports_range: bool = False
    content_type: str = "application/octet-stream"
    created_at: float = 0.0


def _session() -> aiohttp.ClientSession:
    global _ACCEL_SESSION
    if _ACCEL_SESSION is None or _ACCEL_SESSION.closed:
        connector = aiohttp.TCPConnector(
            family=socket.AF_INET,
            limit=48,
            ttl_dns_cache=300,
            keepalive_timeout=45,
        )
        timeout = aiohttp.ClientTimeout(total=24, sock_connect=6, sock_read=12)
        _ACCEL_SESSION = aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            headers={"User-Agent": _UA},
        )
    return _ACCEL_SESSION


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
    """Fast 1-byte Range probe (~0.25s) to confirm total file size & 206 Range support."""
    if target.total_size is not None:
        return target
    try:
        async with _session().get(target.url, headers={"Range": "bytes=0-0"}) as r:
            if r.status == 206:
                cr = r.headers.get("Content-Range", "")
                if "/" in cr:
                    total_str = cr.rsplit("/", 1)[-1].strip()
                    if total_str.isdigit():
                        target.total_size = int(total_str)
                target.supports_range = True
                target.content_type = r.headers.get("Content-Type") or target.content_type
                await r.read()
                return target
            if r.status == 200:
                cl = r.headers.get("Content-Length", "")
                if cl.isdigit():
                    target.total_size = int(cl)
                target.supports_range = r.headers.get("Accept-Ranges", "").lower() == "bytes"
                target.content_type = r.headers.get("Content-Type") or target.content_type
                return target
    except Exception:
        pass
    return target


async def stream_accelerated_range(
    target: AccelTarget,
    start: int = 0,
    end: int | None = None,
    connections: int = 6,
    chunk_bytes: int = 1_572_864,  # 1.5 MB per parallel HTTP Range request
) -> AsyncIterator[bytes]:
    """
    Adaptive parallel HTTP Range streamer backed by compiled C `aiohttp`.
    1. Fetches a single 256 KB first chunk (zero wasted parallel requests on MKV probes/seeks).
    2. Once consumed, ramps up to `connections` parallel 1.5 MB workers (window = connections + 1).
    Yields bytes in strict sequential order in 256 KB slices!
    """
    await probe_accel_target(target)
    total = target.total_size
    slice_bytes = 262_144

    if not target.supports_range or total is None:
        req_headers = (
            {"Range": f"bytes={start}-{end if end is not None else ''}"}
            if start > 0 or end is not None
            else {}
        )
        async with _session().get(target.url, headers=req_headers) as resp:
            async for block in resp.content.iter_chunked(slice_bytes):
                yield block
        return

    actual_end = min(total - 1, end) if end is not None else (total - 1)
    if start > actual_end:
        return

    session = _session()

    async def _fetch_block(b_start: int, b_end: int) -> bytes:
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                async with session.get(
                    target.url,
                    headers={"Range": f"bytes={b_start}-{b_end}"},
                ) as resp:
                    if resp.status in (200, 206):
                        data = await resp.read()
                        if data:
                            return data
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_err = exc
            await asyncio.sleep(0.18 * (attempt + 1))
        if last_err:
            raise last_err
        return b""

    # Phase 1: Single 256 KB ramp-up chunk (zero overhead for header/Cues probes!)
    first_end = min(actual_end, start + slice_bytes - 1)
    first_data = await _fetch_block(start, first_end)
    if not first_data:
        return
    for off in range(0, len(first_data), slice_bytes):
        yield first_data[off : off + slice_bytes]

    next_pos = first_end + 1
    if next_pos > actual_end:
        return

    # Small remaining tail? Fetch directly with 1 request
    if (actual_end - next_pos + 1) <= int(chunk_bytes * 1.25):
        async with session.get(target.url, headers={"Range": f"bytes={next_pos}-{actual_end}"}) as resp:
            async for block in resp.content.iter_chunked(slice_bytes):
                yield block
        return

    # Phase 2: Ramp up to `connections` parallel 1.5 MB workers!
    sem = asyncio.Semaphore(connections)
    window = connections + 1  # Max ~10.5 MB RAM in-flight

    async def _fetch_parallel(b_start: int, b_end: int) -> bytes:
        async with sem:
            return await _fetch_block(b_start, b_end)

    in_flight: list[tuple[int, int, asyncio.Task[bytes]]] = []

    def _fill_window() -> None:
        nonlocal next_pos
        while len(in_flight) < window and next_pos <= actual_end:
            b_end = min(actual_end, next_pos + chunk_bytes - 1)
            task = asyncio.create_task(_fetch_parallel(next_pos, b_end))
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
            for off in range(0, len(data), slice_bytes):
                yield data[off : off + slice_bytes]
    finally:
        for _, _, t in in_flight:
            if not t.done():
                t.cancel()
