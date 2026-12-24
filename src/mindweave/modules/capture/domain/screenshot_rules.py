"""Deterministic Screenshot Left/Right Bubble Rules (ADR-005 PRT-04, pure domain).

Prevents subject-object inversion in chat screenshots:
- Left bubbles (`SourceSpeaker.TARGET_PERSON`) represent the target person's own words.
- Right bubbles (`SourceSpeaker.USER_SELF`) represent the user's own words and ONLY
  allow `FactType.PROMISE`! Any `preference`, `taboo`, `wish`, `date`, `event`, or `note`
  from `USER_SELF` (e.g. user saying "我严重香菜过敏") MUST be deterministically stripped
  so the user's own traits are NEVER misattributed to the target person.
- Unknown bubbles (`SourceSpeaker.UNKNOWN`, e.g. group chat without clear attribution)
  are preserved with `SourceSpeaker.UNKNOWN` so `GatePolicy` routes them to `pending`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from mindweave.shared.enums import FactType, SourceSpeaker

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_DATE_PREFIX_PAT = (
    r"(?:(?:20\d{2}[-/.年])?\d{1,2}[-/.月]\d{1,2}日?\s+"
    r"|(?:昨天|前天|今天|星期[一二三四五六日天]|周[一二三四五六日天])\s*)"
)
_CLOCK_PAT = r"\d{1,2}:\d{2}(?::\d{2})?"
_TS_PAT = rf"(?:{_DATE_PREFIX_PAT})?{_CLOCK_PAT}"

_STANDALONE_TS_RE = re.compile(rf"^\[?(?P<ts>{_TS_PAT})\]?$")

_SYSTEM_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$"),
    re.compile(
        r"^(?:昨天|前天|今天|星期[一二三四五六日天]|周[一二三四五六日天])\s*\d{1,2}:\d{2}(?::\d{2})?$"
    ),
    re.compile(r"^(?:20\d{2}[-/.年])?\d{1,2}[-/.月]\d{1,2}日?\s+\d{1,2}:\d{2}(?::\d{2})?$"),
    re.compile(r"撤回了一条消息$"),
    re.compile(r"拍了拍"),
    re.compile(r"^以上是打招呼的内容$"),
)

_SELF_SPEAKER_LABELS = frozenset({"我", "本人", "自己", "me", "self"})
_SELF_CONTENT_PREFIX_RE = re.compile(r"^(?:我|本人|自己|me|self)\s*[：:]\s*", re.IGNORECASE)


def strip_control_chars(text: str) -> str:
    """Strip null bytes and non-printable ASCII control characters while keeping newlines/tabs."""
    return _CONTROL_CHARS_RE.sub("", text or "")


def is_self_speaker_label(label: str) -> bool:
    return (label or "").strip().lower() in _SELF_SPEAKER_LABELS


def has_self_speaker_prefix(content: str) -> bool:
    """Return True if a fact string starts with an explicit self-speaker dialogue prefix (`我: ...`)."""
    return bool(_SELF_CONTENT_PREFIX_RE.match((content or "").strip()))


class SpeakerFactLike(Protocol):
    @property
    def fact_type(self) -> FactType: ...

    @property
    def source_speaker(self) -> SourceSpeaker: ...

    @property
    def content(self) -> str: ...


class BubbleLike(Protocol):
    @property
    def speaker(self) -> SourceSpeaker: ...

    @property
    def speaker_label(self) -> str: ...

    @property
    def text(self) -> str: ...


@dataclass(frozen=True, slots=True)
class ScreenshotFilterResult[T]:
    kept: list[T]
    stripped: list[T]


def is_system_noise_bubble(text: str) -> bool:
    cleaned = strip_control_chars(text).strip()
    if not cleaned:
        return True
    return any(pattern.search(cleaned) is not None for pattern in _SYSTEM_NOISE_PATTERNS)


def is_allowed_for_speaker(
    source_speaker: SourceSpeaker,
    fact_type: FactType,
    *,
    content: str = "",
) -> bool:
    """Right bubble (`USER_SELF`) or `我:` line ONLY keeps `FactType.PROMISE`."""
    if source_speaker is SourceSpeaker.USER_SELF or has_self_speaker_prefix(content):
        return fact_type is FactType.PROMISE
    return True


def partition_screenshot_facts[F: SpeakerFactLike](facts: Sequence[F]) -> ScreenshotFilterResult[F]:
    """Deterministically partition extracted facts into `(kept, stripped)`."""
    kept: list[F] = []
    stripped: list[F] = []
    for item in facts:
        if is_allowed_for_speaker(item.source_speaker, item.fact_type, content=item.content):
            kept.append(item)
        else:
            stripped.append(item)
    return ScreenshotFilterResult(kept=kept, stripped=stripped)


def filter_screenshot_facts[F: SpeakerFactLike](facts: Sequence[F]) -> list[F]:
    """Return only facts permitted by the right-bubble / self-speaker rule."""
    return partition_screenshot_facts(facts).kept


def format_screenshot_bubbles(
    bubbles: Sequence[BubbleLike],
    *,
    default_target_label: str = "对方",
) -> str:
    """Format parsed screenshot bubbles with explicit `[LEFT_BUBBLE/...]` / `[RIGHT_BUBBLE/我]` tags."""
    lines: list[str] = []
    for bubble in bubbles:
        text = strip_control_chars(bubble.text).strip()
        if is_system_noise_bubble(text):
            continue
        label_clean = strip_control_chars(bubble.speaker_label).strip()
        if bubble.speaker is SourceSpeaker.USER_SELF or is_self_speaker_label(label_clean):
            lines.append(f"[RIGHT_BUBBLE/我]: {text}")
        elif bubble.speaker is SourceSpeaker.TARGET_PERSON:
            label = label_clean or default_target_label
            lines.append(f"[LEFT_BUBBLE/{label}]: {text}")
        else:
            label = label_clean or "群成员"
            lines.append(f"[UNKNOWN_BUBBLE/{label}]: {text}")
    return "\n".join(lines)


def format_chat_messages_as_bubbles(
    messages: Sequence[Mapping[str, Any]],
    *,
    default_target_label: str = "对方",
) -> str:
    """Convert `extract_chat_card_messages()` output into `[LEFT_BUBBLE/...]` / `[RIGHT_BUBBLE/我]` lines."""
    lines: list[str] = []
    for msg in messages:
        text = strip_control_chars(str(msg.get("text") or "")).strip()
        if not text or is_system_noise_bubble(text):
            continue
        sender = str(msg.get("sender") or "").strip()
        from_lbl = strip_control_chars(str(msg.get("from") or "")).strip()
        is_me = (
            sender == "me"
            or is_self_speaker_label(sender)
            or is_self_speaker_label(from_lbl)
            or msg.get("is_target") is False
        )
        if is_me:
            lines.append(f"[RIGHT_BUBBLE/我]: {text}")
        else:
            target_lbl = from_lbl or default_target_label
            lines.append(f"[LEFT_BUBBLE/{target_lbl}]: {text}")
    return "\n".join(lines)


_BUBBLE_LINE_RE = re.compile(
    r"^\[(?P<side>LEFT_BUBBLE|RIGHT_BUBBLE|UNKNOWN_BUBBLE|GROUP_BUBBLE)/(?P<label>[^\]]+)\]\s*[：:]\s*(?P<text>.+)$"
)
# Multi-select copy headers with message on next line(s):
# e.g. `满子 11-15 23:47:12`, `满子 2026-11-15 23:47`, `满子 23:47`, `[23:47] 满子`
_MULTISELECT_HEADER_TRAILING_TS_RE = re.compile(
    rf"^(?P<label>[^\s\[\]：:][^\[\]：:\n]{{0,22}}?)\s+(?P<ts>{_TS_PAT})\s*$"
)
_MULTISELECT_HEADER_LEADING_TS_RE = re.compile(
    rf"^\[(?P<ts>{_TS_PAT})\]\s*(?P<label>[^\[\]：:\n]{{1,22}}?)\s*[：:]?\s*$"
)
# Inline timestamp + speaker + colon + message on one line:
# e.g. `[19:05] 老周: 从今天起戒碳水` or `19:05 老周: ...` or `满子 23:47: ...`
_INLINE_LEADING_TS_DIALOGUE_RE = re.compile(
    rf"^\[?(?P<ts>{_TS_PAT})\]?\s*(?P<label>[^\[\]：:\d\n][^\[\]：:\n]{{0,17}}?)\s*[：:]\s*(?P<text>.+)$"
)
_INLINE_TRAILING_TS_DIALOGUE_RE = re.compile(
    rf"^(?P<label>[^\s\[\]：:][^\[\]：:\n]{{0,17}}?)\s+\[?(?P<ts>{_TS_PAT})\]?\s*[：:]\s*(?P<text>.+)$"
)
# Plain `满子: ...` / `我：...` (guarded against URL schemes and `HH:MM` clock colons)
_PLAIN_DIALOGUE_LINE_RE = re.compile(
    r"^(?!(?:https?|ftp|mailto|tel)\s*:)(?P<label>[^：:\n]{1,14}?)[：:](?!\d{2}\b)\s*(?P<text>.+)$",
    re.IGNORECASE,
)
_VOICE_SEG_SPLIT_RE = re.compile(r"(?<=[。！？!?；;\n])")


def _make_chat_message_dict(
    *,
    label: str,
    msg_text: str,
    time_str: str = "",
    force_me: bool | None = None,
    default_target_label: str = "对方",
) -> dict[str, Any]:
    clean_lbl = strip_control_chars(label).strip()
    is_me = force_me if force_me is not None else is_self_speaker_label(clean_lbl)
    resolved_from = "我" if is_me else (clean_lbl or default_target_label)
    return {
        "sender": "me" if is_me else "them",
        "from": resolved_from,
        "time": strip_control_chars(time_str).strip(),
        "text": strip_control_chars(msg_text).strip()[:240],
        "is_target": not is_me,
    }


def extract_chat_card_messages(
    text: str,
    *,
    default_target_label: str = "对方",
    max_messages: int = 24,
) -> list[dict[str, Any]]:
    """Parse structured WeChat dialogue (multi-select headers, bracketed OCR, or colon lines)."""
    cleaned_input = strip_control_chars(text or "")
    messages: list[dict[str, Any]] = []
    active_header: tuple[str, str] | None = None  # (speaker_label, timestamp_str)
    pending_standalone_ts = ""

    for raw_line in cleaned_input.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        m_standalone_ts = _STANDALONE_TS_RE.match(line)
        if m_standalone_ts is not None:
            pending_standalone_ts = m_standalone_ts.group("ts").strip()
            active_header = None
            continue

        if is_system_noise_bubble(line):
            continue

        # 1. Explicit `[LEFT_BUBBLE/label]: text` / `[RIGHT_BUBBLE/我]: text`
        m_bubble = _BUBBLE_LINE_RE.match(line)
        if m_bubble is not None:
            active_header = None
            side = m_bubble.group("side")
            label = m_bubble.group("label").strip() or default_target_label
            msg_text = m_bubble.group("text").strip()
            if not msg_text or is_system_noise_bubble(msg_text):
                continue
            messages.append(
                _make_chat_message_dict(
                    label=label,
                    msg_text=msg_text,
                    time_str=pending_standalone_ts,
                    force_me=(side == "RIGHT_BUBBLE" or is_self_speaker_label(label)),
                    default_target_label=default_target_label,
                )
            )
            pending_standalone_ts = ""
            if len(messages) >= max_messages:
                break
            continue

        # 2. WeChat Multi-Select Header lines (`满子 11-15 23:47:12`, `满子 23:47`, `[23:47] 满子`)
        m_hdr = _MULTISELECT_HEADER_TRAILING_TS_RE.match(
            line
        ) or _MULTISELECT_HEADER_LEADING_TS_RE.match(line)
        if m_hdr is not None:
            hdr_label = m_hdr.group("label").strip()
            hdr_ts = m_hdr.group("ts").strip()
            active_header = (hdr_label, hdr_ts)
            pending_standalone_ts = ""
            continue

        # 3. Inline timestamp + speaker + colon + message (`[19:05] 老周: ...`, `满子 23:47: ...`)
        m_inline_ts = _INLINE_LEADING_TS_DIALOGUE_RE.match(
            line
        ) or _INLINE_TRAILING_TS_DIALOGUE_RE.match(line)
        if m_inline_ts is not None:
            active_header = None
            label = m_inline_ts.group("label").strip()
            ts_val = m_inline_ts.group("ts").strip()
            msg_text = m_inline_ts.group("text").strip()
            if not msg_text or is_system_noise_bubble(msg_text):
                continue
            messages.append(
                _make_chat_message_dict(
                    label=label,
                    msg_text=msg_text,
                    time_str=ts_val,
                    default_target_label=default_target_label,
                )
            )
            pending_standalone_ts = ""
            if len(messages) >= max_messages:
                break
            continue

        # 4. If we are directly inside a WeChat Multi-Select header block, consume body lines!
        if active_header is not None:
            hdr_label, hdr_ts = active_header
            messages.append(
                _make_chat_message_dict(
                    label=hdr_label,
                    msg_text=line,
                    time_str=hdr_ts,
                    default_target_label=default_target_label,
                )
            )
            if len(messages) >= max_messages:
                break
            continue

        # 5. Classic plain `满子: ...` / `我：...`
        m_plain = _PLAIN_DIALOGUE_LINE_RE.match(line)
        if m_plain is not None:
            label = m_plain.group("label").strip()
            # Guard against false-positive header remnants with embedded digits/dates
            if re.search(r"\d{1,2}[-/.]\d{1,2}|\d{1,2}:\d{2}", label):
                continue
            msg_text = m_plain.group("text").strip()
            if not msg_text or is_system_noise_bubble(msg_text):
                continue
            messages.append(
                _make_chat_message_dict(
                    label=label,
                    msg_text=msg_text,
                    time_str=pending_standalone_ts,
                    default_target_label=default_target_label,
                )
            )
            pending_standalone_ts = ""
            if len(messages) >= max_messages:
                break

    return messages


def split_voice_segments(text: str, *, max_segments: int = 8) -> list[str]:
    """Split a voice transcript into concise natural clauses for acoustic playback highlighting."""
    cleaned = strip_control_chars(text or "").strip()
    if not cleaned:
        return []
    parts = [p.strip() for p in _VOICE_SEG_SPLIT_RE.split(cleaned) if p.strip()]
    if len(parts) <= 1 and len(cleaned) > 36:
        parts = [p.strip() for p in re.split(r"(?<=[，,])", cleaned) if p.strip()]
    return parts[:max_segments]
