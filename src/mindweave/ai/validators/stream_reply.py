"""Incremental JSON/XML/plain companion streaming reply extractor powered by Rust `pydantic_core` + `json-repair`.

Replaces the ~280-LOC custom character JSON lexer with `.venv` built-in Rust `jiter`
(`pydantic_core.from_json(..., allow_partial="trailing-strings")`) and `json_repair.loads`
fallback while keeping 100% of public contracts and XML/plain-text compatibility.
Pure Python + Pydantic contracts only — zero framework, DB, HTTP, or vendor SDK imports.
"""

from __future__ import annotations

import codecs
import re
from typing import Any
from uuid import UUID

import pydantic_core

from mindweave.ai.schemas.contracts import CompanionChatOutput
from mindweave.ai.validators.json_repair import repair_json_object
from mindweave.shared.enums import SafetyCategory

_REPLY_JSON_KEYS: tuple[str, ...] = ("reply_text", "reply", "replyText")
_FALLBACK_REPLY_JSON_KEYS: tuple[str, ...] = ("text", "content", "message", "response", "answer")
_PARTIAL_REPLY_STRING_RE = re.compile(
    r'"(?:reply_text|reply|replyText)"\s*:\s*"((?:[^"\\]|\\.)*)',
    re.DOTALL,
)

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


def extract_partial_reply_delta(
    raw_utf8_buf: bytearray | bytes,
    emitted_chars: int,
) -> tuple[str, int, bool]:
    """Rust `jiter`-backed incremental JSON reply delta extractor safe across 1-byte UTF-8 splits."""
    view = bytes(raw_utf8_buf).lstrip()
    if view.startswith(b"```"):
        nl = view.find(b"\n")
        if nl == -1:
            return "", emitted_chars, False
        view = view[nl + 1 :].lstrip()
    if not view:
        return "", emitted_chars, False

    obj: Any = None
    try:
        obj = pydantic_core.from_json(view, allow_partial="trailing-strings")
    except ValueError:
        last_brace = view.rfind(b"}")
        if last_brace != -1 and view[last_brace + 1 :].strip(b" \t\r\n`") == b"":
            view = view[: last_brace + 1]
            try:
                obj = pydantic_core.from_json(view, allow_partial="trailing-strings")
            except ValueError:
                return "", emitted_chars, False
        else:
            return "", emitted_chars, False

    if not isinstance(obj, dict):
        return "", emitted_chars, False

    reply_key: str | None = None
    for k in _REPLY_JSON_KEYS:
        if k in obj:
            reply_key = k
            break
    if reply_key is None:
        return "", emitted_chars, False

    reply = obj[reply_key]
    delta = ""
    if isinstance(reply, str) and len(reply) > emitted_chars:
        delta = reply[emitted_chars:]
        emitted_chars = len(reply)

    keys = list(obj.keys())
    reply_idx = keys.index(reply_key)
    if reply_idx < len(keys) - 1:
        reply_closed = True
    elif view.rstrip().endswith(b"}"):
        try:
            strict_obj = pydantic_core.from_json(view)
            reply_closed = isinstance(strict_obj, dict) and reply_key in strict_obj
        except ValueError:
            reply_closed = False
    else:
        reply_closed = False

    return delta, emitted_chars, reply_closed


def parse_companion_json_output(
    raw_text: str,
    *,
    default_safety: SafetyCategory = SafetyCategory.NORMAL,
    fallback_reply: str | None = None,
) -> CompanionChatOutput | None:
    """Parse structured `CompanionChatOutput` from raw JSON (with `pydantic_core` + `json-repair` recovery)."""
    data = repair_json_object(raw_text)
    if data is None:
        return None

    reply_raw: Any = None
    for key in _REPLY_JSON_KEYS:
        if key in data and isinstance(data[key], str):
            reply_raw = data[key]
            break
    if reply_raw is None:
        for key in _FALLBACK_REPLY_JSON_KEYS:
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                reply_raw = val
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
      uses Rust `pydantic_core.from_json(..., allow_partial="trailing-strings")` across arbitrary
      `str` or 1-byte UTF-8 `bytes` chunk boundaries so ZERO raw JSON braces/keys ever reach the user,
      falling back to `json_repair` on completion if malformed quotes occurred.
    - XML mode (`<reply>...</reply><whisper>...</whisper>...`):
      extracts body across chunk splits while capturing tail tags.
    - Plain-text fallback: passes non-JSON/non-XML streams through verbatim.
    """

    def __init__(self) -> None:
        self._state: str = "detect"
        self._buf: str = ""
        self._detect_utf8_buf = bytearray()
        self._json_utf8_buf = bytearray()
        self._utf8_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._raw_buf: list[str] = []
        self._tail_buf: str = ""
        self._emitted_reply: list[str] = []
        self._emitted_chars: int = 0
        self.used_xml_tags: bool = False
        self.used_json: bool = False
        self.reply_closed: bool = False

    @property
    def tail_text(self) -> str:
        return self._tail_buf

    @property
    def raw_text(self) -> str:
        return "".join(self._raw_buf)

    def _feed_json_bytes(self, raw_bytes: bytes) -> str:
        if not raw_bytes:
            return ""
        self._json_utf8_buf.extend(raw_bytes)
        if self.reply_closed:
            return ""
        delta, self._emitted_chars, closed = extract_partial_reply_delta(
            self._json_utf8_buf,
            self._emitted_chars,
        )
        if closed:
            self.reply_closed = True
        if delta:
            self._emitted_reply.append(delta)
        return delta

    def _enter_json_mode(self, initial_bytes: bytes) -> str:
        self.used_json = True
        self._state = "json"
        self._buf = ""
        self._detect_utf8_buf.clear()
        self._json_utf8_buf.clear()
        return self._feed_json_bytes(initial_bytes)

    def _switch_to_plain(self) -> str:
        self._state = "plain"
        emitted = self._buf
        self._buf = ""
        self._detect_utf8_buf.clear()
        if emitted:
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

    def feed(self, chunk: str | bytes) -> str:
        if not chunk:
            return ""

        if isinstance(chunk, bytes):
            chunk_bytes = chunk
            chunk_str = self._utf8_decoder.decode(chunk, final=False)
        else:
            chunk_str = chunk
            chunk_bytes = chunk.encode("utf-8")

        if chunk_str:
            self._raw_buf.append(chunk_str)

        if self._state == "json":
            return self._feed_json_bytes(chunk_bytes)

        if not chunk_str:
            if self._state == "detect":
                self._detect_utf8_buf.extend(chunk_bytes)
            return ""

        if self._state == "plain":
            self._emitted_reply.append(chunk_str)
            return chunk_str

        if self._state == "tagged_tail":
            self._tail_buf += chunk_str
            return ""

        if self._state == "detect":
            self._detect_utf8_buf.extend(chunk_bytes)
            self._buf += chunk_str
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
                self._detect_utf8_buf.clear()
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
                    raw_lstripped = bytes(self._detect_utf8_buf).lstrip()
                    raw_nl = raw_lstripped.find(b"\n")
                    json_bytes = (
                        raw_lstripped[raw_nl + 1 :].lstrip()
                        if raw_nl != -1
                        else after_nl.encode("utf-8")
                    )
                    return self._enter_json_mode(json_bytes)
                return self._switch_to_plain()

            # 3. Direct JSON object (`{"...`, `{'...`, or `{}` with optional whitespace)
            if lstripped[0] == "{":
                after_brace = lstripped[1:].lstrip()
                if not after_brace:
                    return ""
                if after_brace[0] in ('"', "'", "}"):
                    return self._enter_json_mode(bytes(self._detect_utf8_buf).lstrip())
                return self._switch_to_plain()

            return self._switch_to_plain()

        # _state == "tagged_body"
        self._buf += chunk_str
        return self._drain_tagged_body()

    def finalize(self) -> str:
        flushed_utf8 = self._utf8_decoder.decode(b"", final=True)
        if flushed_utf8:
            self._raw_buf.append(flushed_utf8)
            if self._state in ("detect", "tagged_body"):
                self._buf += flushed_utf8

        if self._state == "detect":
            rem = self._buf
            self._buf = ""
            self._detect_utf8_buf.clear()
            self._state = "plain"
            if rem:
                self._emitted_reply.append(rem)
            return rem

        if self._state == "json":
            delta, self._emitted_chars, _ = extract_partial_reply_delta(
                self._json_utf8_buf,
                self._emitted_chars,
            )
            self.reply_closed = True
            if delta:
                self._emitted_reply.append(delta)
                return delta
            already = "".join(self._emitted_reply)
            repaired = repair_json_object(self.raw_text)
            if repaired is not None:
                recovered_val: str | None = None
                for k in (*_REPLY_JSON_KEYS, *_FALLBACK_REPLY_JSON_KEYS):
                    val = repaired.get(k)
                    if isinstance(val, str) and val.strip():
                        recovered_val = val
                        break
                if recovered_val is not None:
                    if not already:
                        self._emitted_chars = len(recovered_val)
                        self._emitted_reply.append(recovered_val)
                        return recovered_val
                    if len(recovered_val) > len(already) and recovered_val.startswith(already):
                        tail_delta = recovered_val[len(already) :]
                        self._emitted_chars = len(recovered_val)
                        self._emitted_reply.append(tail_delta)
                        return tail_delta
                    # Handle minor escape normalization by json-repair via longest common prefix
                    prefix_len = 0
                    limit = min(len(already), len(recovered_val))
                    while prefix_len < limit and already[prefix_len] == recovered_val[prefix_len]:
                        prefix_len += 1
                    if prefix_len >= max(4, len(already) - 4) and len(recovered_val) > len(already):
                        tail_delta = recovered_val[len(already) :]
                        self._emitted_chars = len(recovered_val)
                        self._emitted_reply.append(tail_delta)
                        return tail_delta
            if not already:
                m_partial = _PARTIAL_REPLY_STRING_RE.search(self.raw_text)
                if m_partial is not None:
                    raw_escaped = m_partial.group(1)
                    try:
                        salvaged = pydantic_core.from_json(f'"{raw_escaped}"')
                    except ValueError:
                        salvaged = (
                            raw_escaped.replace('\\"', '"')
                            .replace("\\n", "\n")
                            .replace("\\t", "\t")
                            .replace("\\\\", "\\")
                        )
                    if isinstance(salvaged, str) and salvaged.strip():
                        self._emitted_chars = len(salvaged)
                        self._emitted_reply.append(salvaged)
                        return salvaged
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
