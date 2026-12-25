"""Pure domain exports for the capture module."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mindweave.modules.capture.domain.gate_policy import (
    GateConfig,
    GateDecision,
    GateInput,
    HorvitzBand,
    classify_horvitz_band,
    decide,
    decide_gate,
    decide_horvitz_gate,
)
from mindweave.modules.capture.domain.photo_ticket import (
    DOCUMENTARY_EVIDENCE_KINDS,
    DocumentaryEvidenceMetadata,
    PhotoTicketMetadata,
    TicketMeta,
    build_documentary_evidence_card_meta,
    build_photo_ticket_metadata,
    format_clip_duration,
    is_documentary_evidence_flag,
    parse_ticket_date_parts,
    resolve_back_source_label,
)
from mindweave.modules.capture.domain.screenshot_rules import (
    ScreenshotFilterResult,
    extract_chat_card_messages,
    filter_screenshot_facts,
    format_chat_messages_as_bubbles,
    format_screenshot_bubbles,
    has_self_speaker_prefix,
    is_allowed_for_speaker,
    is_system_noise_bubble,
    partition_screenshot_facts,
    strip_control_chars,
)

if TYPE_CHECKING:
    from mindweave.modules.capture.domain.highlighter import (
        build_natural_slip_tag,
        build_transcript_html,
        format_duration_mmss,
    )
    from mindweave.modules.capture.domain.media_sniffer import (
        AudioFormatInfo,
        InvalidMediaFormatError,
        MediaTooLargeError,
        MediaValidationError,
        sniff_audio_magic,
        validate_and_sniff_audio,
    )
    from mindweave.modules.capture.domain.routing import (
        CandidateHint,
        KnownPersonProfile,
        MentionResolution,
        clause_mentions_multiple_known_people,
        derive_monogram,
        is_pronoun_or_empty_mention,
        normalize_mention,
        resolve_mention_for_fact,
    )

__all__ = [
    "DOCUMENTARY_EVIDENCE_KINDS",
    "AudioFormatInfo",
    "CandidateHint",
    "DocumentaryEvidenceMetadata",
    "GateConfig",
    "GateDecision",
    "GateInput",
    "HorvitzBand",
    "InvalidMediaFormatError",
    "KnownPersonProfile",
    "MediaTooLargeError",
    "MediaValidationError",
    "MentionResolution",
    "PhotoTicketMetadata",
    "ScreenshotFilterResult",
    "TicketMeta",
    "build_documentary_evidence_card_meta",
    "build_natural_slip_tag",
    "build_photo_ticket_metadata",
    "build_transcript_html",
    "classify_horvitz_band",
    "clause_mentions_multiple_known_people",
    "decide",
    "decide_gate",
    "decide_horvitz_gate",
    "derive_monogram",
    "extract_chat_card_messages",
    "filter_screenshot_facts",
    "format_chat_messages_as_bubbles",
    "format_clip_duration",
    "format_duration_mmss",
    "format_screenshot_bubbles",
    "has_self_speaker_prefix",
    "is_allowed_for_speaker",
    "is_documentary_evidence_flag",
    "is_pronoun_or_empty_mention",
    "is_system_noise_bubble",
    "normalize_mention",
    "parse_ticket_date_parts",
    "partition_screenshot_facts",
    "resolve_back_source_label",
    "resolve_mention_for_fact",
    "sniff_audio_magic",
    "strip_control_chars",
    "validate_and_sniff_audio",
]

_HIGHLIGHTER_EXPORTS = frozenset(
    {
        "build_natural_slip_tag",
        "build_transcript_html",
        "format_duration_mmss",
    }
)
_MEDIA_SNIFFER_EXPORTS = frozenset(
    {
        "AudioFormatInfo",
        "InvalidMediaFormatError",
        "MediaTooLargeError",
        "MediaValidationError",
        "sniff_audio_magic",
        "validate_and_sniff_audio",
    }
)
_ROUTING_EXPORTS = frozenset(
    {
        "CandidateHint",
        "KnownPersonProfile",
        "MentionResolution",
        "clause_mentions_multiple_known_people",
        "derive_monogram",
        "is_pronoun_or_empty_mention",
        "normalize_mention",
        "resolve_mention_for_fact",
    }
)


def __getattr__(name: str) -> Any:
    if name in _HIGHLIGHTER_EXPORTS:
        from mindweave.modules.capture.domain import highlighter

        return getattr(highlighter, name)
    if name in _MEDIA_SNIFFER_EXPORTS:
        from mindweave.modules.capture.domain import media_sniffer

        return getattr(media_sniffer, name)
    if name in _ROUTING_EXPORTS:
        from mindweave.modules.capture.domain import routing

        return getattr(routing, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
