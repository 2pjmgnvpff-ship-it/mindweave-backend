"""Shared bounded streaming upload readers (MW-034) and RFC 9110 HTTP Range responses (MW-046)."""

from __future__ import annotations

import re
from collections.abc import Iterator

from fastapi import Request
from fastapi.responses import StreamingResponse
from starlette.datastructures import UploadFile

from mindweave.core.errors import PayloadTooLargeError
from mindweave.modules.memory.infra.media_cache import (
    DecryptedMediaCache,
    clear_decrypted_media_cache,
    get_shared_decrypted_media_cache,
    invalidate_decrypted_media_cache,
)

__all__ = [
    "MEDIA_STREAM_CHUNK_BYTES",
    "MULTIPART_FORM_OVERHEAD_BYTES",
    "RANGE_206_CACHE_CONTROL",
    "UPLOAD_READ_CHUNK_BYTES",
    "DecryptedMediaCache",
    "build_range_media_response",
    "check_content_length_bounded",
    "clear_decrypted_media_cache",
    "get_shared_decrypted_media_cache",
    "invalidate_decrypted_media_cache",
    "parse_byte_ranges",
    "read_request_body_bounded",
    "read_upload_bounded",
]

UPLOAD_READ_CHUNK_BYTES = 64 * 1024
MEDIA_STREAM_CHUNK_BYTES = 64 * 1024
MULTIPART_FORM_OVERHEAD_BYTES = 512 * 1024
RANGE_206_CACHE_CONTROL = "private, max-age=60"

_SINGLE_BYTE_RANGE_RE = re.compile(r"^(\d*)-(\d*)$")


def _chunk_bytes(buf: bytes) -> Iterator[bytes]:
    for offset in range(0, len(buf), MEDIA_STREAM_CHUNK_BYTES):
        yield buf[offset : offset + MEDIA_STREAM_CHUNK_BYTES]


def check_content_length_bounded(
    request: Request,
    *,
    max_bytes: int,
    label: str = "Request body",
) -> None:
    """Fast-reject requests whose Content-Length header already exceeds `max_bytes` with HTTP 413."""
    raw_cl = request.headers.get("content-length")
    if not raw_cl:
        return
    try:
        content_length = int(raw_cl.strip())
    except ValueError:
        return
    if content_length > max_bytes:
        raise PayloadTooLargeError(f"{label} exceeds maximum allowed size ({max_bytes} bytes).")


async def read_upload_bounded(
    upload: UploadFile,
    *,
    max_bytes: int,
    label: str = "Uploaded file",
) -> bytes:
    """Read an UploadFile in 64 KiB chunks up to `max_bytes + 1`, aborting with HTTP 413 if exceeded."""
    try:
        if upload.size is not None and upload.size > max_bytes:
            raise PayloadTooLargeError(f"{label} exceeds maximum allowed size ({max_bytes} bytes).")

        buf = bytearray()
        hard_cap = max_bytes + 1
        while True:
            remaining = hard_cap - len(buf)
            if remaining <= 0:
                raise PayloadTooLargeError(
                    f"{label} exceeds maximum allowed size ({max_bytes} bytes)."
                )
            chunk = await upload.read(min(UPLOAD_READ_CHUNK_BYTES, remaining))
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise PayloadTooLargeError(
                    f"{label} exceeds maximum allowed size ({max_bytes} bytes)."
                )
        return bytes(buf)
    finally:
        await upload.close()


async def read_request_body_bounded(
    request: Request,
    *,
    max_bytes: int,
    label: str = "Request body",
) -> bytes:
    """Stream raw HTTP request body chunks up to `max_bytes`, aborting with HTTP 413 if exceeded."""
    check_content_length_bounded(request, max_bytes=max_bytes, label=label)
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise PayloadTooLargeError(f"{label} exceeds maximum allowed size ({max_bytes} bytes).")
    return bytes(buf)


def parse_byte_ranges(range_header: str, total_size: int) -> list[tuple[int, int]] | None:
    """Parse an RFC 9110 `Range: bytes=...` header into inclusive `(start, end)` byte tuples.

    Returns:
        - `list[tuple[int, int]]` (non-empty) when one or more satisfiable byte ranges are parsed.
        - `None` when the header is syntactically invalid or unsatisfiable (`416 Range Not Satisfiable`).
    """
    raw = range_header.strip()
    if not raw:
        return None
    eq_idx = raw.find("=")
    if eq_idx <= 0:
        return None
    unit = raw[:eq_idx].strip().lower()
    if unit != "bytes":
        return None
    specs_raw = raw[eq_idx + 1 :].strip()
    if not specs_raw:
        return None

    parsed: list[tuple[int, int]] = []
    for part in specs_raw.split(","):
        token = part.strip()
        match = _SINGLE_BYTE_RANGE_RE.match(token)
        if not match:
            return None
        start_str, end_str = match.group(1), match.group(2)
        if not start_str and not end_str:
            return None

        if total_size <= 0:
            continue

        if not start_str:
            # Suffix-byte-range-spec: `bytes=-N` -> last N bytes
            suffix_len = int(end_str)
            if suffix_len <= 0:
                continue
            start = max(0, total_size - suffix_len)
            end = total_size - 1
            parsed.append((start, end))
        elif not end_str:
            # Open-ended range: `bytes=start-`
            start = int(start_str)
            if start >= total_size:
                continue
            parsed.append((start, total_size - 1))
        else:
            start = int(start_str)
            end = int(end_str)
            if start > end:
                return None
            if start >= total_size:
                continue
            parsed.append((start, min(end, total_size - 1)))

    if not parsed:
        return None
    return parsed


def build_range_media_response(
    request: Request,
    *,
    data: bytes,
    content_type: str,
    range_cache_control: str = RANGE_206_CACHE_CONTROL,
) -> StreamingResponse:
    """Build an RFC 9110 StreamingResponse supporting `Accept-Ranges: bytes`, `206`, and `416`."""
    total = len(data)
    range_header = request.headers.get("range")
    base_headers = {
        "Cache-Control": "private, no-store",
        "Accept-Ranges": "bytes",
    }

    if not range_header:
        return StreamingResponse(
            _chunk_bytes(data),
            status_code=200,
            media_type=content_type,
            headers={
                **base_headers,
                "Content-Length": str(total),
            },
        )

    ranges = parse_byte_ranges(range_header, total)
    if ranges is None:
        return StreamingResponse(
            iter(()),
            status_code=416,
            headers={
                **base_headers,
                "Content-Range": f"bytes */{total}",
                "Content-Length": "0",
            },
        )

    if len(ranges) > 1:
        # Per RFC 9110 §14.2, a server may respond with 200 OK instead of multipart/byteranges
        return StreamingResponse(
            _chunk_bytes(data),
            status_code=200,
            media_type=content_type,
            headers={
                **base_headers,
                "Content-Length": str(total),
            },
        )

    start, end = ranges[0]
    chunk = data[start : end + 1]
    return StreamingResponse(
        _chunk_bytes(chunk),
        status_code=206,
        media_type=content_type,
        headers={
            "Cache-Control": range_cache_control,
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{total}",
            "Content-Length": str(len(chunk)),
        },
    )
