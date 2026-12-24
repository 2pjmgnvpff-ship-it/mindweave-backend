"""Pure in-memory audio container duration probing (`tinytag` + `ebmlite`, zero disk I/O).

Covers `.m4a/.mp4` (ISO BMFF `mvhd`), `.wav`, `.ogg/.opus`, `.mp3` (CBR & Xing/VBRI VBR),
`.flac` (`STREAMINFO`) via `tinytag.TinyTag.get(file_obj=BytesIO(...))`, and `.webm`/Matroska
via `ebmlite.loadSchema("matroska.xml").loads(...)` (`Segment -> Info -> Duration * TimecodeScale`,
falling back to `max(Cluster.Timecode + SimpleBlock_offset)` for streaming WebM uploads).
"""

from __future__ import annotations

import contextlib
import io
from typing import Any

import ebmlite
import ebmlite.decoding
from tinytag import TinyTag

_EBML_MAGIC_HEADER = b"\x1a\x45\xdf\xa3"
_WEBM_MIME_TYPES: frozenset[str] = frozenset(
    {
        "audio/webm",
        "video/webm",
        "audio/x-matroska",
        "video/x-matroska",
    }
)
_DEFAULT_TIMECODE_SCALE_NS = 1_000_000  # 1,000,000 ns = 1.0 ms per tick
_MATROSKA_SCHEMA: Any | None = None


def _get_matroska_schema() -> Any:
    global _MATROSKA_SCHEMA
    if _MATROSKA_SCHEMA is None:
        _MATROSKA_SCHEMA = ebmlite.loadSchema("matroska.xml")
    return _MATROSKA_SCHEMA


def _extract_block_relative_timecode(raw_block: bytes) -> int:
    """Decode Matroska `SimpleBlock`/`Block` signed 16-bit relative timestamp via `ebmlite.decoding`."""
    if len(raw_block) < 4:
        return 0
    stream = io.BytesIO(raw_block)
    try:
        _, vint_len = ebmlite.decoding.readElementSize(stream)
        if len(raw_block) < vint_len + 2:
            return 0
        rel_tc = int(ebmlite.decoding.readInt(stream, 2))
        return max(0, rel_tc)
    except Exception:
        return 0


def _probe_webm_duration_ms(audio_bytes: bytes) -> int:
    schema = _get_matroska_schema()
    try:
        document = schema.loads(audio_bytes)
    except Exception:
        return 0

    timecode_scale_ns = _DEFAULT_TIMECODE_SCALE_NS
    header_duration_ticks: float | None = None
    max_cluster_ticks: int | None = None

    # Preserve any header duration or partial streaming clusters parsed prior to EOF
    with contextlib.suppress(Exception):
        for top_el in document:
            if getattr(top_el, "name", "") != "Segment":
                continue
            for seg_child in top_el:
                child_name = getattr(seg_child, "name", "")
                if child_name == "Info":
                    for info_sub in seg_child:
                        sub_name = getattr(info_sub, "name", "")
                        sub_val = getattr(info_sub, "value", None)
                        if sub_val is None:
                            continue
                        if sub_name in ("TimecodeScale", "TimestampScale"):
                            parsed_scale = int(sub_val)
                            if parsed_scale > 0:
                                timecode_scale_ns = parsed_scale
                        elif sub_name == "Duration":
                            parsed_dur = float(sub_val)
                            if parsed_dur > 0.0:
                                header_duration_ticks = parsed_dur
                elif child_name == "Cluster":
                    cluster_tc = 0
                    block_offsets: list[int] = []
                    for c_sub in seg_child:
                        c_name = getattr(c_sub, "name", "")
                        c_val = getattr(c_sub, "value", None)
                        if c_name in ("Timecode", "Timestamp") and c_val is not None:
                            cluster_tc = max(0, int(c_val))
                        elif c_name == "SimpleBlock" and c_val:
                            block_offsets.append(_extract_block_relative_timecode(bytes(c_val)))
                        elif c_name == "BlockGroup":
                            rel_offset = 0
                            block_dur = 0
                            for bg_sub in c_sub:
                                bg_name = getattr(bg_sub, "name", "")
                                bg_id = getattr(bg_sub, "id", 0)
                                bg_val = getattr(bg_sub, "value", None)
                                if (bg_name == "Block" or bg_id == 0xA1) and bg_val:
                                    rel_offset = _extract_block_relative_timecode(bytes(bg_val))
                                elif (
                                    bg_name == "BlockDuration" or bg_id == 0x9B
                                ) and bg_val is not None:
                                    block_dur = max(0, int(bg_val))
                            block_offsets.append(rel_offset + block_dur)

                    if block_offsets:
                        cand_tick = cluster_tc + max(block_offsets)
                        if max_cluster_ticks is None or cand_tick > max_cluster_ticks:
                            max_cluster_ticks = cand_tick
                    elif cluster_tc > 0 and (
                        max_cluster_ticks is None or cluster_tc > max_cluster_ticks
                    ):
                        max_cluster_ticks = cluster_tc

    scale_ms = timecode_scale_ns / 1_000_000.0
    if header_duration_ticks is not None and header_duration_ticks > 0.0:
        return max(0, round(header_duration_ticks * scale_ms))
    if max_cluster_ticks is not None and max_cluster_ticks > 0:
        return max(0, round(max_cluster_ticks * scale_ms))
    return 0


def probe_audio_duration_ms(audio_bytes: bytes, mime_type: str = "") -> int:
    """Probe real audio container duration in milliseconds wholly in memory (`io.BytesIO`)."""
    if not audio_bytes:
        return 0

    clean_mime = mime_type.split(";", 1)[0].strip().lower()
    if clean_mime in _WEBM_MIME_TYPES or audio_bytes[:4] == _EBML_MAGIC_HEADER:
        return _probe_webm_duration_ms(audio_bytes)

    try:
        tag = TinyTag.get(
            file_obj=io.BytesIO(audio_bytes),
            tags=False,
            duration=True,
            image=False,
        )
    except Exception:
        return 0

    if tag.duration is None or tag.duration <= 0.0:
        return 0
    return max(0, round(float(tag.duration) * 1000.0))
