"""Incremental JSON/XML/plain companion streaming reply extractor and structured parser (MW-017).

Pure Python + Pydantic contracts only — zero framework, DB, HTTP, or vendor SDK imports.
"""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import UUID

from mindweave.ai.schemas.contracts import CompanionChatOutput
from mindweave.ai.validators.json_repair import (
    StructuredOutputValidationError,
    extract_json_object,
)
from mindweave.shared.enums import SafetyCategory

_REPLY_JSON_KEYS: frozenset[str] = frozenset({"reply_text", "reply", "replyText"})

_SIMPLE_JSON_ESCAPES: dict[str, str] = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}

_HEX_DIGITS: frozenset[str] = frozenset("0123456789abcdefABCDEF")

_TAGGED_WHISPER_RE = re.compile(r"<whisper>(.*?)</whisper>", re.DOTALL | re.IGNORECASE)
_TAGGED_PERSPECTIVES_RE = re.compile(
    r"<perspectives>(.*?)</perspectives>", re.DOTALL | re.IGNORECASE
)
_TAGGED_SUGGESTIONS_RE = re.compile(r"<suggestions>(.*?)</suggestions>", re.DOTALL | re.IGNORECASE)


def _split_tag_items(raw_block: str) -> list[str]:
    lines = [
        line.strip().lstrip("-•*0123456789.、 ")
        for line in raw_block.strip().splitlines()
        if line.strip()
    ]
    return [item for item in lines if item]


def _coerce_str_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items: list[str] = []
        for x in raw:
            if isinstance(x, str):
                cleaned = x.strip()
                if cleaned:
                    items.append(cleaned)
        return items
    if isinstance(raw, str):
        cleaned = raw.strip()
        return [cleaned] if cleaned else []
    return []


def _parse_uuid_item(raw: Any) -> UUID | None:
    candidate: str | None = None
    if isinstance(raw, UUID):
        return raw
    if isinstance(raw, str):
        candidate = raw.strip()
    elif isinstance(raw, dict):
        for key in ("record_id", "recordId", "material_id", "materialId", "id"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                candidate = val.strip()
                break
    if not candidate:
        return None
    if candidate.lower().startswith("rec_"):
        candidate = candidate[4:].strip()
    try:
        return UUID(candidate)
    except ValueError:
        return None


def _coerce_uuid_list(raw: Any) -> list[UUID]:
    if not isinstance(raw, list):
        return []
    result: list[UUID] = []
    seen: set[UUID] = set()
    for item in raw:
        uid = _parse_uuid_item(item)
        if uid is not None and uid not in seen:
            seen.add(uid)
            result.append(uid)
    return result


def _coerce_safety_category(raw: Any, default: SafetyCategory) -> SafetyCategory:
    if isinstance(raw, SafetyCategory):
        return raw
    if isinstance(raw, str):
        normalized = raw.strip().lower()
        try:
            return SafetyCategory(normalized)
        except ValueError:
            return default
    return default


def _repair_and_loads_json(raw_text: str) -> dict[str, Any] | None:
    """Parse a JSON object from raw model output with fence-stripping and light truncation repair."""
    text = (raw_text or "").strip()
    if not text:
        return None

    # 1. Standard extraction (handles closed markdown fences & trailing commas)
    try:
        extracted = extract_json_object(text)
        parsed = json.loads(extracted)
        if isinstance(parsed, dict):
            return parsed
    except (StructuredOutputValidationError, json.JSONDecodeError):
        pass

    # 2. Strip leading unclosed markdown fence (` ```json\n{... `) and locate first `{`
    stripped = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    stripped = re.sub(r"\s*```$", "", stripped).strip()
    start = stripped.find("{")
    if start == -1:
        return None
    candidate = stripped[start:]
    candidate = re.sub(r",\s*([}\]])", r"\1", candidate)

    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 3. Best-effort closing of a truncated JSON object (missing trailing `]` / `}`)
    in_str = False
    esc = False
    stack: list[str] = []
    for ch in candidate:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                stack.append("}")
            elif ch == "[":
                stack.append("]")
            elif ch in ("}", "]") and stack and stack[-1] == ch:
                stack.pop()

    repaired = candidate
    if in_str:
        if esc:
            repaired = repaired[:-1]
        repaired += '"'
    repaired = re.sub(r",\s*$", "", repaired.rstrip())
    repaired += "".join(reversed(stack))
    repaired = re.sub(r",\s*([}\]])", r"\1", repaired)
    try:
        parsed = json.loads(repaired)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        return None
    return None


def parse_companion_json_output(
    raw_text: str,
    *,
    default_safety: SafetyCategory = SafetyCategory.NORMAL,
    fallback_reply: str | None = None,
) -> CompanionChatOutput | None:
    """Parse structured `CompanionChatOutput` from raw JSON (accepting canonical & short/camelCase keys)."""
    data = _repair_and_loads_json(raw_text)
    if data is None:
        return None

    reply_raw: Any = None
    for key in ("reply_text", "reply", "replyText"):
        if key in data and isinstance(data[key], str):
            reply_raw = data[key]
            break
    reply_text = reply_raw if isinstance(reply_raw, str) else (fallback_reply or "")
    if not reply_text and fallback_reply:
        reply_text = fallback_reply

    whisper_raw: Any = None
    for key in ("whisper_note", "whisper", "whisperNote"):
        if key in data:
            whisper_raw = data[key]
            break
    whisper_note = (
        whisper_raw.strip() if isinstance(whisper_raw, str) and whisper_raw.strip() else None
    )

    persp_raw: Any = None
    for key in ("alternative_perspectives", "perspectives", "alternativePerspectives"):
        if key in data:
            persp_raw = data[key]
            break
    perspectives = _coerce_str_list(persp_raw)

    sugg_raw: Any = None
    for key in ("actionable_suggestions", "suggestions", "actionableSuggestions"):
        if key in data:
            sugg_raw = data[key]
            break
    suggestions = _coerce_str_list(sugg_raw)

    cited_raw: Any = None
    for key in ("cited_record_ids", "citedRecordIds", "citations"):
        if key in data:
            cited_raw = data[key]
            break
    cited_ids = _coerce_uuid_list(cited_raw)

    has_gap = False
    for key in ("has_unrecorded_gap", "hasUnrecordedGap"):
        if key in data:
            has_gap = bool(data[key])
            break

    safety_raw = data.get("safety_flag") if "safety_flag" in data else data.get("safetyFlag")
    safety_flag = _coerce_safety_category(safety_raw, default_safety)

    disclaimer_raw = data.get("disclaimer")
    disclaimer = (
        disclaimer_raw.strip()
        if isinstance(disclaimer_raw, str) and disclaimer_raw.strip()
        else None
    )

    return CompanionChatOutput(
        safety_flag=safety_flag,
        reply_text=reply_text,
        whisper_note=whisper_note,
        cited_record_ids=cited_ids,
        has_unrecorded_gap=has_gap,
        alternative_perspectives=perspectives,
        actionable_suggestions=suggestions,
        disclaimer=disclaimer,
    )


class StreamingReplyExtractor:
    r"""Incrementally extracts reply prose from JSON objects, fenced JSON, `<reply>` XML, or plain text.

    - JSON mode (`{"reply_text": "..."}` / `{"reply": "..."}` / ```` ```json\n{...}\n``` ````):
      incrementally decodes JSON string escapes (`\"`, `\\`, `\n`, `\uXXXX`, UTF-16 surrogates)
      across arbitrary chunk boundaries so ZERO raw JSON braces/keys ever reach the user, while
      retaining the complete raw payload for structured `CompanionChatOutput` parsing on completion.
    - XML mode (`<reply>...</reply><whisper>...</whisper>...`):
      extracts body across chunk splits while capturing tail tags.
    - Plain-text fallback: passes non-JSON/non-XML streams through verbatim.
    """

    def __init__(self) -> None:
        self._state: str = "detect"
        self._buf: str = ""
        self._raw_buf: list[str] = []
        self._tail_buf: str = ""
        self._emitted_reply: list[str] = []
        self.used_xml_tags: bool = False
        self.used_json: bool = False
        self.reply_closed: bool = False

        # Incremental JSON object lexer state
        self._json_phase: str = "expect_open"
        self._key_chars: list[str] = []
        self._current_key: str = ""
        self._reply_done: bool = False
        self._str_escape: bool = False
        self._unicode_hex: str | None = None
        self._high_surrogate: int | None = None
        self._skip_depth: int = 0
        self._skip_in_str: bool = False
        self._skip_escape: bool = False

    @property
    def tail_text(self) -> str:
        return self._tail_buf

    @property
    def raw_text(self) -> str:
        return "".join(self._raw_buf)

    def _reset_str_decoder(self) -> None:
        self._str_escape = False
        self._unicode_hex = None
        self._high_surrogate = None

    def _flush_pending_surrogate(self) -> str:
        if self._high_surrogate is not None:
            self._high_surrogate = None
            return "\ufffd"
        return ""

    def _decode_json_str_char(self, ch: str) -> tuple[str, bool]:
        """Decode one raw character inside a JSON string; returns `(emitted_text, ended)`."""
        if self._unicode_hex is not None:
            if ch in _HEX_DIGITS:
                self._unicode_hex += ch
                if len(self._unicode_hex) < 4:
                    return "", False
                code = int(self._unicode_hex, 16)
                self._unicode_hex = None
                if 0xD800 <= code <= 0xDBFF:
                    prefix = self._flush_pending_surrogate()
                    self._high_surrogate = code
                    return prefix, False
                if 0xDC00 <= code <= 0xDFFF and self._high_surrogate is not None:
                    combined = 0x10000 + ((self._high_surrogate - 0xD800) << 10) + (code - 0xDC00)
                    self._high_surrogate = None
                    return chr(combined), False
                prefix = self._flush_pending_surrogate()
                if 0xDC00 <= code <= 0xDFFF:
                    return prefix + "\ufffd", False
                return prefix + chr(code), False
            # Malformed \u escape: flush safely and process current char normally
            self._unicode_hex = None
            prefix = self._flush_pending_surrogate() + "\ufffd"
            if ch == '"':
                return prefix, True
            if ch == "\\":
                self._str_escape = True
                return prefix, False
            return prefix + ch, False

        if self._str_escape:
            self._str_escape = False
            if ch == "u":
                self._unicode_hex = ""
                return "", False
            prefix = self._flush_pending_surrogate()
            mapped = _SIMPLE_JSON_ESCAPES.get(ch, ch)
            return prefix + mapped, False

        if ch == "\\":
            self._str_escape = True
            return "", False

        if ch == '"':
            return self._flush_pending_surrogate(), True

        prefix = self._flush_pending_surrogate()
        return prefix + ch, False

    def _feed_json_text(self, text: str) -> str:
        out: list[str] = []
        for ch in text:
            phase = self._json_phase

            if phase == "after_reply_tail" or phase == "done":
                self._tail_buf += ch
                continue

            if phase == "expect_open":
                if ch in " \t\r\n":
                    continue
                if ch == "{":
                    self._json_phase = "expect_key_or_end"
                continue

            if phase == "expect_key_or_end":
                if ch in " \t\r\n,":
                    continue
                if ch == "}":
                    self._json_phase = "done"
                    self.reply_closed = True
                    continue
                if ch == '"':
                    self._key_chars = []
                    self._reset_str_decoder()
                    self._json_phase = "read_key"
                continue

            if phase == "read_key":
                decoded, ended = self._decode_json_str_char(ch)
                if decoded:
                    self._key_chars.append(decoded)
                if ended:
                    self._current_key = "".join(self._key_chars)
                    self._json_phase = "expect_colon"
                continue

            if phase == "expect_colon":
                if ch in " \t\r\n":
                    continue
                if ch == ":":
                    self._json_phase = "expect_value"
                continue

            if phase == "expect_value":
                if ch in " \t\r\n":
                    continue
                if ch == '"':
                    self._reset_str_decoder()
                    if self._current_key in _REPLY_JSON_KEYS and not self._reply_done:
                        self._json_phase = "stream_reply"
                    else:
                        self._json_phase = "skip_string"
                elif ch in ("{", "["):
                    self._skip_depth = 1
                    self._skip_in_str = False
                    self._skip_escape = False
                    self._json_phase = "skip_compound"
                elif ch == "}":
                    self._json_phase = "done"
                    self.reply_closed = True
                elif ch == ",":
                    self._json_phase = "expect_key_or_end"
                else:
                    self._json_phase = "skip_primitive"
                continue

            if phase == "stream_reply":
                decoded, ended = self._decode_json_str_char(ch)
                if decoded:
                    out.append(decoded)
                    self._emitted_reply.append(decoded)
                if ended:
                    self._reply_done = True
                    self.reply_closed = True
                    self._json_phase = "after_reply_tail"
                continue

            if phase == "skip_string":
                if self._str_escape:
                    self._str_escape = False
                elif ch == "\\":
                    self._str_escape = True
                elif ch == '"':
                    self._json_phase = "expect_key_or_end"
                continue

            if phase == "skip_compound":
                if self._skip_in_str:
                    if self._skip_escape:
                        self._skip_escape = False
                    elif ch == "\\":
                        self._skip_escape = True
                    elif ch == '"':
                        self._skip_in_str = False
                else:
                    if ch == '"':
                        self._skip_in_str = True
                    elif ch in ("{", "["):
                        self._skip_depth += 1
                    elif ch in ("}", "]"):
                        self._skip_depth -= 1
                        if self._skip_depth == 0:
                            self._json_phase = "expect_key_or_end"
                continue

            if phase == "skip_primitive":
                if ch == ",":
                    self._json_phase = "expect_key_or_end"
                elif ch == "}":
                    self._json_phase = "done"
                    self.reply_closed = True
                elif ch in " \t\r\n":
                    self._json_phase = "expect_key_or_end"
                continue

        return "".join(out)

    def _enter_json_mode(self, json_start_text: str) -> str:
        self.used_json = True
        self._state = "json"
        self._buf = ""
        self._json_phase = "expect_open"
        return self._feed_json_text(json_start_text)

    def _switch_to_plain(self) -> str:
        self._state = "plain"
        emitted = self._buf
        self._buf = ""
        self._emitted_reply.append(emitted)
        return emitted

    def _drain_tagged_body(self) -> str:
        lower_buf = self._buf.lower()
        close_idx = lower_buf.find("</reply>")
        if close_idx != -1:
            body_part = self._buf[:close_idx]
            self._tail_buf += self._buf[close_idx + 8 :]
            self._buf = ""
            self._state = "tagged_tail"
            self.reply_closed = True
            if body_part:
                self._emitted_reply.append(body_part)
            return body_part

        # Hold back 1..7 character suffix if it matches a prefix of `"</reply>"`
        hold = 0
        for k in range(min(7, len(lower_buf)), 0, -1):
            if "</reply>".startswith(lower_buf[-k:]):
                hold = k
                break

        if hold == 0:
            emitted = self._buf
            self._buf = ""
            if emitted:
                self._emitted_reply.append(emitted)
            return emitted

        emit_len = len(self._buf) - hold
        if emit_len <= 0:
            return ""
        emitted = self._buf[:emit_len]
        self._buf = self._buf[emit_len:]
        self._emitted_reply.append(emitted)
        return emitted

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._raw_buf.append(chunk)

        if self._state == "plain":
            self._emitted_reply.append(chunk)
            return chunk

        if self._state == "json":
            return self._feed_json_text(chunk)

        if self._state == "tagged_tail":
            self._tail_buf += chunk
            return ""

        if self._state == "detect":
            self._buf += chunk
            lstripped = self._buf.lstrip()
            if not lstripped:
                return ""

            # 1. XML `<reply>` detection
            lower_start = lstripped.lower()
            if len(lower_start) < 7 and "<reply>".startswith(lower_start):
                return ""
            if lower_start.startswith("<reply>"):
                self.used_xml_tags = True
                self._state = "tagged_body"
                self._buf = lstripped[7:]
                return self._drain_tagged_body()

            # 2. Markdown JSON code fence (` ```json\n{...} ` or ` ```\n{...} `)
            if lstripped[0] == "`":
                bt_count = 0
                while bt_count < len(lstripped) and lstripped[bt_count] == "`":
                    bt_count += 1
                if bt_count == len(lstripped):
                    return ""
                if bt_count < 3:
                    return self._switch_to_plain()
                nl_idx = lstripped.find("\n", bt_count)
                if nl_idx == -1:
                    info = lstripped[bt_count:].strip().lower()
                    if len(info) > 16 or (info and not "json".startswith(info)):
                        return self._switch_to_plain()
                    return ""
                info = lstripped[bt_count:nl_idx].strip().lower()
                if info not in ("", "json"):
                    return self._switch_to_plain()
                after_nl = lstripped[nl_idx + 1 :].lstrip()
                if not after_nl:
                    return ""
                if after_nl[0] == "{":
                    return self._enter_json_mode(after_nl)
                return self._switch_to_plain()

            # 3. Direct JSON object (`{"...` or `{}` with optional whitespace)
            if lstripped[0] == "{":
                after_brace = lstripped[1:].lstrip()
                if not after_brace:
                    return ""
                if after_brace[0] in ('"', "}"):
                    return self._enter_json_mode(lstripped)
                return self._switch_to_plain()

            return self._switch_to_plain()

        # _state == "tagged_body"
        self._buf += chunk
        return self._drain_tagged_body()

    def finalize(self) -> str:
        if self._state == "detect":
            rem = self._buf
            self._buf = ""
            self._state = "plain"
            if rem:
                self._emitted_reply.append(rem)
            return rem
        if self._state == "json":
            self.reply_closed = True
            if self._json_phase == "stream_reply":
                flushed = self._flush_pending_surrogate()
                if flushed:
                    self._emitted_reply.append(flushed)
                return flushed
            return ""
        if self._state == "tagged_body":
            rem = self._buf
            self._buf = ""
            self.reply_closed = True
            if rem and "</reply>".startswith(rem.lower()):
                return ""
            if rem:
                self._emitted_reply.append(rem)
            return rem
        return ""

    def parse_structured_output(
        self,
        *,
        default_safety: SafetyCategory = SafetyCategory.NORMAL,
        fallback_reply: str | None = None,
    ) -> CompanionChatOutput | None:
        """Parse full structured `CompanionChatOutput` after stream completion (JSON or XML)."""
        effective_reply = (
            fallback_reply if fallback_reply is not None else "".join(self._emitted_reply).strip()
        )
        if self.used_json:
            return parse_companion_json_output(
                self.raw_text,
                default_safety=default_safety,
                fallback_reply=effective_reply,
            )

        if self.used_xml_tags:
            w_match = _TAGGED_WHISPER_RE.search(self._tail_buf)
            p_match = _TAGGED_PERSPECTIVES_RE.search(self._tail_buf)
            s_match = _TAGGED_SUGGESTIONS_RE.search(self._tail_buf)
            if w_match or p_match or s_match:
                return CompanionChatOutput(
                    safety_flag=default_safety,
                    reply_text=effective_reply,
                    whisper_note=w_match.group(1).strip() if w_match else None,
                    cited_record_ids=[],
                    has_unrecorded_gap=False,
                    alternative_perspectives=(
                        _split_tag_items(p_match.group(1)) if p_match else []
                    ),
                    actionable_suggestions=(_split_tag_items(s_match.group(1)) if s_match else []),
                )
        return None
