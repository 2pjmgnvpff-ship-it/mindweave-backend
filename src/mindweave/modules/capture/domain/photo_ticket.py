"""Pure domain ticket-stub photo/video back-of-card pairing & Silver Shield guard.

Zero framework, database, HTTP, or vendor SDK imports (enforced by `.importlinter`).
Enables the 「在目 / Frame」 photo card design:
- Photo/video fronts stay visually uncluttered (title + 3-column date stub + media badge).
- Any paired text/voice/chat note lives cleanly on the BACK of the card (`back_text`,
  `back_source`, `back_source_capture_ids`, `ticket_meta`).
- Silver Shield (`Tier.SILVER`) personas strictly refuse photo/video ticket creation.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from mindweave.shared.enums import Tier

DOCUMENTARY_EVIDENCE_KINDS: frozenset[str] = frozenset(
    {
        "transfer_receipt",
        "utility_bill",
        "chat_evidence",
        "contract",
        "documentary_receipt",
        "evidence",
    }
)

_ISO_DT_RE = re.compile(
    r"(?P<y>20\d{2})[-/.年](?P<m>\d{1,2})[-/.月](?P<d>\d{1,2})"
    r"(?:[T\s]+(?P<hh>\d{1,2}):(?P<mm>\d{2}))?"
)
_MD_RE = re.compile(r"(?<!\d)(?P<m>\d{1,2})[·\-/.月](?P<d>\d{1,2})")
_TIME_RE = re.compile(r"(?<!\d)(?P<hh>\d{1,2}):(?P<mm>\d{2})(?!\d)")


@dataclass(frozen=True, slots=True)
class DocumentaryEvidenceMetadata:
    """Cryptographic provenance metadata for Silver Shield documentary receipts (`FC-06`)."""

    evidence_sha256: str
    evidence_ingested_at: str
    evidence_kind: str = "documentary_receipt"
    mime_type: str | None = None
    width: int | None = None
    height: int | None = None

    def to_card_meta_dict(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "isEvidence": True,
            "recordKind": "evidence",
            "evidenceKind": self.evidence_kind,
            "evidenceSha256": self.evidence_sha256,
            "evidenceIngestedAt": self.evidence_ingested_at,
        }
        if self.mime_type:
            meta["evidenceMimeType"] = self.mime_type
        if self.width is not None:
            meta["evidenceWidth"] = self.width
        if self.height is not None:
            meta["evidenceHeight"] = self.height
        return meta


def is_documentary_evidence_flag(
    *,
    is_evidence: bool = False,
    record_kind: str | None = None,
    evidence_kind: str | None = None,
    card_meta: Mapping[str, Any] | None = None,
) -> bool:
    """Return True if explicit documentary boundary evidence metadata was supplied."""
    if is_evidence:
        return True
    if record_kind and record_kind.strip().lower() == "evidence":
        return True
    if evidence_kind and evidence_kind.strip().lower() in DOCUMENTARY_EVIDENCE_KINDS:
        return True
    if card_meta:
        if card_meta.get("isEvidence") is True or card_meta.get("is_evidence") is True:
            return True
        rk = str(card_meta.get("recordKind") or card_meta.get("record_kind") or "").strip().lower()
        if rk == "evidence":
            return True
        ek = (
            str(card_meta.get("evidenceKind") or card_meta.get("evidence_kind") or "")
            .strip()
            .lower()
        )
        if ek in DOCUMENTARY_EVIDENCE_KINDS:
            return True
    return False


def build_documentary_evidence_card_meta(
    raw_bytes: bytes,
    *,
    ingested_at: datetime,
    evidence_kind: str | None = None,
    mime_type: str | None = None,
    width: int | None = None,
    height: int | None = None,
) -> DocumentaryEvidenceMetadata:
    """Compute SHA-256 hex digest + UTC ISO-8601 `ingestedAt` for documentary boundary evidence."""
    digest = hashlib.sha256(raw_bytes).hexdigest()
    utc_dt = (
        ingested_at.astimezone(UTC)
        if ingested_at.tzinfo is not None
        else ingested_at.replace(tzinfo=UTC)
    )
    norm_kind = (evidence_kind or "").strip().lower()
    if norm_kind not in DOCUMENTARY_EVIDENCE_KINDS or norm_kind == "evidence":
        norm_kind = "documentary_receipt"
    return DocumentaryEvidenceMetadata(
        evidence_sha256=digest,
        evidence_ingested_at=utc_dt.isoformat(),
        evidence_kind=norm_kind,
        mime_type=mime_type,
        width=width,
        height=height,
    )


@dataclass(frozen=True, slots=True)
class TicketMeta:
    """3-column ticket-stub metadata for 「在目 / Frame」 photo & short-clip cards."""

    year: str
    month: str
    day: str
    location: str
    media_type: str = "photo"  # "photo" | "video_clip"
    duration: str | None = None  # e.g. "00:08" for video_clip, None for photo

    def to_dict(self) -> dict[str, Any]:
        return {
            "year": self.year,
            "month": self.month,
            "day": self.day,
            "location": self.location,
            "media_type": self.media_type,
            "duration": self.duration,
        }

    def to_camel_dict(self) -> dict[str, Any]:
        return {
            "year": self.year,
            "month": self.month,
            "day": self.day,
            "location": self.location,
            "mediaType": self.media_type,
            "duration": self.duration,
        }


@dataclass(frozen=True, slots=True)
class PhotoTicketMetadata:
    """Resolved photo/video back-of-card text, provenance, and ticket-stub date metadata."""

    back_text: str
    back_source: str
    back_source_capture_ids: tuple[str, ...]
    ticket_meta: TicketMeta
    media_type: str
    duration: str | None
    short_date: str
    time_label: str

    @property
    def has_back_text(self) -> bool:
        return bool(self.back_text.strip())

    def to_card_meta_dict(self) -> dict[str, Any]:
        """Return camelCase `cardMeta` fields safe for AES-256-GCM storage in `RecordRow`."""
        meta: dict[str, Any] = {
            "dateLabel": self.short_date,
            "timeLabel": self.time_label,
            "mediaType": self.media_type,
            "duration": self.duration,
            "ticketMeta": self.ticket_meta.to_camel_dict(),
        }
        if self.back_text:
            meta["backText"] = self.back_text
            meta["backSource"] = self.back_source
        if self.back_source_capture_ids:
            meta["backSourceCaptureIds"] = list(self.back_source_capture_ids)
        if self.ticket_meta.location:
            meta["sceneLabel"] = f"{self.short_date} · {self.ticket_meta.location}"
        return meta

    def to_seed_fields(self) -> dict[str, Any]:
        """Return snake_case fields for `seed_bundle.json` photo records."""
        return {
            "media_type": self.media_type,
            "duration": self.duration,
            "date": self.short_date,
            "time": self.time_label,
            "back_text": self.back_text,
            "back_source": self.back_source,
            "back_source_capture_ids": list(self.back_source_capture_ids),
            "ticket_meta": self.ticket_meta.to_dict(),
        }


def format_clip_duration(duration_val: int | float | str | None) -> str | None:
    """Normalize a video clip duration into `MM:SS` (e.g. `8` -> `'00:08'`)."""
    if duration_val is None:
        return None
    if isinstance(duration_val, str):
        cleaned = duration_val.strip()
        if not cleaned:
            return None
        m = re.match(r"^(\d{1,2}):(\d{2})$", cleaned)
        if m:
            return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
        try:
            total_sec = max(1, round(float(cleaned.rstrip("sS秒"))))
        except ValueError:
            return cleaned
    else:
        if duration_val <= 0:
            return None
        total_sec = max(1, round(float(duration_val)))
    minutes, seconds = divmod(total_sec, 60)
    return f"{minutes:02d}:{seconds:02d}"


def parse_ticket_date_parts(
    captured_at: str | datetime | date | None,
    *,
    fallback_year: str = "2026",
) -> tuple[str, str, str, str, str]:
    """Extract `(year, month_2d, day_2d, short_mm_dd, time_hh_mm)` deterministically."""
    if isinstance(captured_at, datetime):
        y = f"{captured_at.year:04d}"
        m = f"{captured_at.month:02d}"
        d = f"{captured_at.day:02d}"
        t = f"{captured_at.hour:02d}:{captured_at.minute:02d}"
        return y, m, d, f"{m}·{d}", t

    if isinstance(captured_at, date):
        y = f"{captured_at.year:04d}"
        m = f"{captured_at.month:02d}"
        d = f"{captured_at.day:02d}"
        return y, m, d, f"{m}·{d}", ""

    raw = str(captured_at or "").strip()
    if raw:
        iso_m = _ISO_DT_RE.search(raw)
        if iso_m is not None:
            y = iso_m.group("y")
            m = f"{int(iso_m.group('m')):02d}"
            d = f"{int(iso_m.group('d')):02d}"
            hh = iso_m.group("hh")
            mm = iso_m.group("mm")
            t = f"{int(hh):02d}:{mm}" if hh and mm else ""
            return y, m, d, f"{m}·{d}", t

        md_m = _MD_RE.search(raw)
        if md_m is not None:
            m = f"{int(md_m.group('m')):02d}"
            d = f"{int(md_m.group('d')):02d}"
            tm_m = _TIME_RE.search(raw)
            t = f"{int(tm_m.group('hh')):02d}:{tm_m.group('mm')}" if tm_m else ""
            yr_m = re.search(r"(20\d{2})", raw)
            y = yr_m.group(1) if yr_m else fallback_year
            return y, m, d, f"{m}·{d}", t

    return fallback_year, "11", "01", "11·01", ""


def resolve_back_source_label(
    input_modality: str,
    *,
    paired_modalities: Sequence[str] = (),
    media_type: str = "photo",
) -> str:
    """Derive a concise, non-jargon Chinese provenance label for the back of a photo card."""
    mod_set = {m.strip().lower() for m in paired_modalities if m and m.strip()}
    primary = (input_modality or "").strip().lower()
    if "voice_recording" in mod_set or "voice" in mod_set:
        return "语音+短视频归档" if media_type == "video_clip" else "语音+照片归档"
    if "wechat_chat_paste" in mod_set or "chat" in mod_set or "wechat" in primary:
        return "微信配图"
    if media_type == "video_clip" or "video" in primary:
        return "短视频配文"
    if "quick_text" in mod_set or "text" in mod_set:
        return "随手记+照片"
    return "随手拍配文"


def build_photo_ticket_metadata(
    *,
    tier: Tier,
    captured_at: str | datetime | date | None,
    location: str = "",
    media_type: str = "photo",
    duration_sec: int | float | str | None = None,
    paired_back_text: str = "",
    paired_capture_ids: Sequence[str] = (),
    source_capture_id: str | None = None,
    input_modality: str = "photo_upload",
    paired_modalities: Sequence[str] = (),
    explicit_back_source: str | None = None,
) -> PhotoTicketMetadata | None:
    """Build photo/video ticket-stub & back-of-card metadata, strictly blocking Silver Shield."""
    if tier is Tier.SILVER:
        return None

    normalized_media_type = (
        "video_clip"
        if str(media_type or "").strip().lower() in ("video", "video_clip", "clip", "live")
        else "photo"
    )
    formatted_duration = (
        format_clip_duration(duration_sec) if normalized_media_type == "video_clip" else None
    )
    year, month, day, short_date, time_label = parse_ticket_date_parts(captured_at)
    cleaned_location = location.strip()[:36]

    cleaned_back = paired_back_text.strip()
    source_ids: list[str] = []
    for cid in (source_capture_id, *paired_capture_ids):
        if cid and str(cid).strip() and str(cid).strip() not in source_ids:
            source_ids.append(str(cid).strip())

    back_source = (
        explicit_back_source.strip()
        if explicit_back_source and explicit_back_source.strip()
        else (
            resolve_back_source_label(
                input_modality,
                paired_modalities=paired_modalities,
                media_type=normalized_media_type,
            )
            if cleaned_back
            else ""
        )
    )

    return PhotoTicketMetadata(
        back_text=cleaned_back,
        back_source=back_source,
        back_source_capture_ids=tuple(source_ids),
        ticket_meta=TicketMeta(
            year=year,
            month=month,
            day=day,
            location=cleaned_location,
            media_type=normalized_media_type,
            duration=formatted_duration,
        ),
        media_type=normalized_media_type,
        duration=formatted_duration,
        short_date=short_date,
        time_label=time_label,
    )
