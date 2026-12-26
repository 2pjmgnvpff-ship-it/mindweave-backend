"""Pure domain 4-channel `ATEM` (`Muse Glimmer 1.5`) streaming parser & OpenAI tool normalizer.

Supports:
- `Muse Glimmer 1.5` 4-channel wire tokens: `<|channel|>self` / `to=self`,
  `<|channel|>commentary` / `to=commentary`, `<atem:function_calls>...</atem:function_calls>`,
  `<|channel|>user` / `to=user`, `<|message|>`, `<|end|>`, `<|im_end|>`, `<|im_start|>assistant`,
  and `<think>...</think>`.
- JSON array, single JSON object, JSONL, and XML `<invoke name="...">` payloads inside
  `<atem:function_calls>...</atem:function_calls>`.
- Incremental & complete OpenAI `tool_calls` dict normalization (`normalize_openai_tool_calls` /
  `AtemStreamingParser.ingest_openai_tool_calls`).
- Arbitrary 1-byte / 2-byte / 3-byte SSE chunk splits with zero protocol-tag leakage into
  `commentary_delta` or `user_delta`, plus zero-lag plain text/JSON fallback for legacy providers.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

_OPEN_TOOL_TAG: Final[str] = "<atem:function_calls>"
_CLOSE_TOOL_TAG: Final[str] = "</atem:function_calls>"
_OPEN_THINK_TAG: Final[str] = "<think>"
_CLOSE_THINK_TAG: Final[str] = "</think>"

_END_TAGS: Final[tuple[str, ...]] = (
    "<|end|>",
    "<|im_end|>",
    "<|eot_id|>",
    "<|endoftext|>",
)

_KNOWN_ANGLE_PREFIXES: Final[tuple[str, ...]] = (
    _OPEN_TOOL_TAG,
    _CLOSE_TOOL_TAG,
    _OPEN_THINK_TAG,
    _CLOSE_THINK_TAG,
    "<|channel|>",
    "<|message|>",
    "<|im_start|>",
    *_END_TAGS,
)

_TO_CHANNEL_HEADERS: Final[tuple[tuple[str, Literal["self", "commentary", "user"]], ...]] = (
    ("to=self", "self"),
    ("to=commentary", "commentary"),
    ("to=user", "user"),
)

_INVOKE_BLOCK_RE: Final[re.Pattern[str]] = re.compile(
    r"<(?P<tag>invoke|call|function_call)\b(?P<attrs>[^>]*)>(?P<body>.*?)</(?P=tag)>",
    re.DOTALL | re.IGNORECASE,
)
_XML_ATTR_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?P<key>[A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)')"""
)
_XML_PARAM_RE: Final[re.Pattern[str]] = re.compile(
    r"""<(?P<ptag>parameter|param|arg)\b(?P<attrs>[^>]*)>(?P<val>.*?)</(?P=ptag)>""",
    re.DOTALL | re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class AtemToolCall:
    """Normalized tool invocation emitted by an `ATEM` block or OpenAI `tool_calls` frame."""

    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ParsedAtemRound:
    """Finalized 4-channel output for a single assistant generation round."""

    self_thought: str
    commentary_text: str
    tool_calls: tuple[AtemToolCall, ...]
    user_text: str


@dataclass(frozen=True, slots=True)
class AtemStreamDelta:
    """Incremental safe-to-emit SSE delta produced by `AtemStreamingParser.feed`."""

    commentary_delta: str = ""
    user_delta: str = ""


def _longest_suffix_matching_prefix(text: str, targets: Sequence[str]) -> int:
    """Return length of longest proper prefix of any target in `targets` that is a suffix of `text`."""
    if not text:
        return 0
    max_check = min(len(text), max(len(t) for t in targets) - 1)
    for size in range(max_check, 0, -1):
        suffix = text[-size:]
        if any(t.startswith(suffix) for t in targets):
            return size
    return 0


def _coerce_arguments_dict(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, Mapping):
        return {str(k): v for k, v in raw_args.items()}
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if not stripped:
            return {}
        loaded = json.loads(stripped)
        if isinstance(loaded, Mapping):
            return {str(k): v for k, v in loaded.items()}
        raise ValueError("Tool call JSON arguments string did not decode to an object.")
    if raw_args is None:
        return {}
    raise ValueError(f"Unsupported tool arguments type: {type(raw_args).__name__}")


def _coerce_scalar_or_json(raw_value: str) -> Any:
    trimmed = raw_value.strip()
    if not trimmed:
        return ""
    if trimmed in ("true", "false", "null") or trimmed[0] in ('"', "[", "{", "-"):
        try:
            return json.loads(trimmed)
        except ValueError:
            return raw_value
    if trimmed[0].isdigit():
        try:
            loaded = json.loads(trimmed)
            if isinstance(loaded, int | float):
                return loaded
        except ValueError:
            return raw_value
    return raw_value


def _normalize_single_call_dict(
    item: Mapping[str, Any],
    *,
    fallback_id: str,
) -> AtemToolCall | None:
    fn_obj = item.get("function")
    if isinstance(fn_obj, Mapping):
        name = str(fn_obj.get("name") or item.get("name") or "").strip()
        raw_args = (
            fn_obj.get("arguments")
            if "arguments" in fn_obj
            else item.get("arguments", item.get("parameters"))
        )
    else:
        name = str(item.get("name") or "").strip()
        raw_args = item.get("arguments", item.get("parameters", item.get("args")))

    if not name:
        return None

    raw_id = str(item.get("id") or item.get("call_id") or fallback_id).strip()
    call_id = raw_id or fallback_id
    args = _coerce_arguments_dict(raw_args)
    return AtemToolCall(call_id=call_id, name=name, arguments=args)


def normalize_openai_tool_calls(
    raw_tool_calls: Sequence[Mapping[str, Any]],
    *,
    id_prefix: str = "call",
) -> tuple[AtemToolCall, ...]:
    """Normalize OpenAI-style or flat `tool_calls` dicts into `AtemToolCall` instances."""
    normalized: list[AtemToolCall] = []
    for idx, raw in enumerate(raw_tool_calls, start=1):
        call = _normalize_single_call_dict(raw, fallback_id=f"{id_prefix}_{idx}")
        if call is not None:
            normalized.append(call)
    return tuple(normalized)


def _parse_xml_invoke_calls(
    raw_block: str,
    *,
    starting_seq: int,
) -> tuple[list[AtemToolCall], bool]:
    matches = list(_INVOKE_BLOCK_RE.finditer(raw_block))
    if not matches:
        return [], False

    calls: list[AtemToolCall] = []
    seq = starting_seq
    for match in matches:
        attrs_raw = match.group("attrs")
        attrs = {
            m.group("key").lower(): (m.group("dq") if m.group("dq") is not None else m.group("sq"))
            for m in _XML_ATTR_RE.finditer(attrs_raw)
        }
        name = (attrs.get("name") or attrs.get("tool") or "").strip()
        if not name:
            return [], True
        call_id = (attrs.get("id") or attrs.get("call_id") or f"call_{seq}").strip()
        seq += 1

        body = match.group("body").strip()
        param_matches = list(_XML_PARAM_RE.finditer(body))
        if param_matches:
            arguments: dict[str, Any] = {}
            for pm in param_matches:
                pattrs = {
                    am.group("key").lower(): (
                        am.group("dq") if am.group("dq") is not None else am.group("sq")
                    )
                    for am in _XML_ATTR_RE.finditer(pm.group("attrs"))
                }
                pkey = (pattrs.get("name") or pattrs.get("key") or "").strip()
                if pkey:
                    arguments[pkey] = _coerce_scalar_or_json(pm.group("val"))
            calls.append(AtemToolCall(call_id=call_id, name=name, arguments=arguments))
        elif not body:
            calls.append(AtemToolCall(call_id=call_id, name=name, arguments={}))
        else:
            try:
                args_dict = _coerce_arguments_dict(body)
            except ValueError:
                return [], True
            calls.append(AtemToolCall(call_id=call_id, name=name, arguments=args_dict))

    return calls, False


def _parse_atem_function_calls_payload(
    raw_payload: str,
    *,
    starting_seq: int,
) -> tuple[list[AtemToolCall], bool]:
    cleaned = raw_payload.strip()
    if not cleaned:
        return [], False

    if cleaned.startswith("<"):
        xml_calls, malformed_xml = _parse_xml_invoke_calls(cleaned, starting_seq=starting_seq)
        if xml_calls or malformed_xml:
            return xml_calls, malformed_xml

    try:
        loaded = json.loads(cleaned)
    except ValueError:
        # Try JSONL (newline-separated JSON objects)
        lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
        if len(lines) > 1:
            jsonl_calls: list[AtemToolCall] = []
            seq = starting_seq
            for ln in lines:
                try:
                    obj = json.loads(ln)
                except ValueError:
                    return [], True
                if not isinstance(obj, Mapping):
                    return [], True
                try:
                    parsed_call = _normalize_single_call_dict(obj, fallback_id=f"call_{seq}")
                except ValueError:
                    return [], True
                if parsed_call is None:
                    return [], True
                jsonl_calls.append(parsed_call)
                seq += 1
            return jsonl_calls, False
        return [], True

    out: list[AtemToolCall] = []
    seq = starting_seq
    items: Sequence[Any]
    if isinstance(loaded, list):
        items = loaded
    elif isinstance(loaded, Mapping):
        items = [loaded]
    else:
        return [], True

    for elem in items:
        if not isinstance(elem, Mapping):
            return [], True
        try:
            call = _normalize_single_call_dict(elem, fallback_id=f"call_{seq}")
        except ValueError:
            return [], True
        if call is None:
            return [], True
        out.append(call)
        seq += 1
    return out, False


def format_atem_function_results(
    results: Sequence[tuple[AtemToolCall, dict[str, Any]]],
) -> str:
    """Render deterministic `<atem:function_results>...</atem:function_results>` wire block."""
    payload = [
        {
            "id": call.call_id,
            "name": call.name,
            "result": result,
        }
        for call, result in results
    ]
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"<atem:function_results>{serialized}</atem:function_results>"


def _map_channel_name(raw_name: str) -> Literal["self", "commentary", "user"]:
    cleaned = raw_name.strip().lower().removeprefix("to=")
    if cleaned in ("self", "thought", "thinking", "analysis"):
        return "self"
    if cleaned in ("commentary", "status", "progress"):
        return "commentary"
    return "user"


def _try_match_tag_at_start(
    buf: str,
    *,
    allow_bare_to_header: bool,
    is_eof: bool,
) -> tuple[
    Literal["matched", "need_more", "no_match"],
    Literal["open_tool_calls", "open_think", "close_segment", "switch_channel", "noop"],
    Literal["self", "commentary", "user", ""],
    int,
]:
    if not buf:
        return ("need_more", "noop", "", 0)

    first = buf[0]

    if first == "<":
        if buf.startswith(_OPEN_TOOL_TAG):
            return ("matched", "open_tool_calls", "", len(_OPEN_TOOL_TAG))
        if buf.startswith(_CLOSE_TOOL_TAG):
            return ("matched", "noop", "", len(_CLOSE_TOOL_TAG))
        if buf.startswith(_OPEN_THINK_TAG):
            return ("matched", "open_think", "", len(_OPEN_THINK_TAG))
        if buf.startswith(_CLOSE_THINK_TAG):
            return ("matched", "close_segment", "", len(_CLOSE_THINK_TAG))

        for end_tag in _END_TAGS:
            if buf.startswith(end_tag):
                return ("matched", "close_segment", "", len(end_tag))

        if buf.startswith("<|message|>"):
            pos = len("<|message|>")
            if pos == len(buf):
                return ("matched", "noop", "", pos) if is_eof else ("need_more", "noop", "", 0)
            if buf[pos] == "\n":
                return ("matched", "noop", "", pos + 1)
            if buf[pos] == "\r":
                if pos + 1 == len(buf) and not is_eof:
                    return ("need_more", "noop", "", 0)
                extra = 2 if (pos + 1 < len(buf) and buf[pos + 1] == "\n") else 1
                return ("matched", "noop", "", pos + extra)
            return ("matched", "noop", "", pos)

        if buf.startswith("<|im_start|>"):
            pos = len("<|im_start|>")
            while pos < len(buf) and (buf[pos].isalnum() or buf[pos] in "_-"):
                pos += 1
            if pos == len(buf):
                return ("matched", "noop", "", pos) if is_eof else ("need_more", "noop", "", 0)
            if buf[pos] == "\n":
                pos += 1
            elif buf[pos] == "\r":
                if pos + 1 == len(buf) and not is_eof:
                    return ("need_more", "noop", "", 0)
                pos += 2 if (pos + 1 < len(buf) and buf[pos + 1] == "\n") else 1
            elif buf[pos] == " ":
                pos += 1
            return ("matched", "noop", "", pos)

        if buf.startswith("<|channel|>"):
            pos = len("<|channel|>")
            while pos < len(buf) and buf[pos] in (" ", "\t"):
                pos += 1
            if pos == len(buf):
                return ("matched", "noop", "", pos) if is_eof else ("need_more", "noop", "", 0)

            tok_start = pos
            while pos < len(buf) and (buf[pos].isalnum() or buf[pos] in "_=-"):
                pos += 1
            if pos == len(buf) and not is_eof:
                return ("need_more", "noop", "", 0)

            chan_token = buf[tok_start:pos]
            if not chan_token:
                return ("no_match", "noop", "", 0)

            # Optional secondary ` to=<dest>` inside `<|channel|>commentary to=user\n`
            if pos < len(buf) and buf[pos] == " ":
                rest = buf[pos + 1 :]
                if not is_eof and len(rest) < 3 and "to=".startswith(rest):
                    return ("need_more", "noop", "", 0)
                if rest.startswith("to="):
                    pos2 = pos + 4
                    while pos2 < len(buf) and (buf[pos2].isalnum() or buf[pos2] in "_-"):
                        pos2 += 1
                    if pos2 == len(buf) and not is_eof:
                        return ("need_more", "noop", "", 0)
                    pos = pos2

            if pos < len(buf) and buf[pos] == ":":
                pos += 1
                if pos == len(buf) and not is_eof:
                    return ("need_more", "noop", "", 0)
                if pos < len(buf) and buf[pos] == " ":
                    pos += 1
                    if pos == len(buf) and not is_eof:
                        return ("need_more", "noop", "", 0)

            if pos < len(buf):
                if buf[pos] == "\n":
                    pos += 1
                elif buf[pos] == "\r":
                    if pos + 1 == len(buf) and not is_eof:
                        return ("need_more", "noop", "", 0)
                    pos += 2 if (pos + 1 < len(buf) and buf[pos + 1] == "\n") else 1
                elif buf[pos] == " ":
                    pos += 1
                    if pos == len(buf) and not is_eof:
                        return ("need_more", "noop", "", 0)
                    if pos < len(buf) and buf[pos] == "\n":
                        pos += 1
                    elif pos < len(buf) and buf[pos] == "\r":
                        if pos + 1 == len(buf) and not is_eof:
                            return ("need_more", "noop", "", 0)
                        pos += 2 if (pos + 1 < len(buf) and buf[pos + 1] == "\n") else 1

            return ("matched", "switch_channel", _map_channel_name(chan_token), pos)

        if any(prefix.startswith(buf) for prefix in _KNOWN_ANGLE_PREFIXES):
            if not is_eof:
                return ("need_more", "noop", "", 0)
            if buf.startswith(("<|", "<atem", "</atem", "<think", "</think")):
                return ("matched", "noop", "", len(buf))
            return ("no_match", "noop", "", 0)

        return ("no_match", "noop", "", 0)

    if allow_bare_to_header and first == "t":
        for hdr, target_chan in _TO_CHANNEL_HEADERS:
            if hdr.startswith(buf):
                if not is_eof:
                    return ("need_more", "noop", "", 0)
                if buf == hdr:
                    return ("matched", "switch_channel", target_chan, len(buf))
                return ("no_match", "noop", "", 0)
            if buf.startswith(hdr):
                pos = len(hdr)
                delim = buf[pos]
                if delim not in ("\n", "\r", ":", " ", "<"):
                    return ("no_match", "noop", "", 0)
                if delim == ":":
                    pos += 1
                    if pos == len(buf) and not is_eof:
                        return ("need_more", "noop", "", 0)
                    if pos < len(buf) and buf[pos] == " ":
                        pos += 1
                        if pos == len(buf) and not is_eof:
                            return ("need_more", "noop", "", 0)
                if pos < len(buf):
                    if buf[pos] == "\n":
                        pos += 1
                    elif buf[pos] == "\r":
                        if pos + 1 == len(buf) and not is_eof:
                            return ("need_more", "noop", "", 0)
                        pos += 2 if (pos + 1 < len(buf) and buf[pos + 1] == "\n") else 1
                    elif buf[pos] == " " and delim == " ":
                        pos += 1
                return ("matched", "switch_channel", target_chan, pos)

    return ("no_match", "noop", "", 0)


class AtemStreamingParser:
    """Chunk-split-immune 4-channel `ATEM` + `<think>` + OpenAI `tool_calls` streaming parser."""

    def __init__(self) -> None:
        self._buf: str = ""
        self._initial_ws: list[str] = []
        self._mode: Literal[
            "initial",
            "between",
            "self",
            "commentary",
            "user",
            "think",
            "tool_calls",
        ] = "initial"
        self._mode_before_think: Literal[
            "initial",
            "between",
            "self",
            "commentary",
            "user",
        ] = "initial"
        self._self_segments: list[str] = []
        self._cur_self: list[str] = []
        self._comm_segments: list[str] = []
        self._cur_comm: list[str] = []
        self._user_segments: list[str] = []
        self._cur_user: list[str] = []
        self._cur_think: list[str] = []
        self._cur_tool_block: list[str] = []
        self._tool_calls: list[AtemToolCall] = []
        self._openai_stream_slots: dict[int, dict[str, Any]] = {}
        self._openai_direct_calls: list[AtemToolCall] = []
        self.has_malformed_tool_call: bool = False

    def ingest_openai_tool_calls(
        self,
        raw_tool_calls: Sequence[Mapping[str, Any]],
    ) -> None:
        """Ingest complete or incremental (`index`-keyed) OpenAI `tool_calls` dicts."""
        for item in raw_tool_calls:
            if "index" in item and isinstance(item["index"], int):
                slot_idx = item["index"]
                slot = self._openai_stream_slots.setdefault(
                    slot_idx,
                    {"id": "", "name": "", "arguments_parts": [], "arguments_obj": None},
                )
                raw_id = item.get("id") or item.get("call_id")
                if isinstance(raw_id, str) and raw_id.strip():
                    slot["id"] = raw_id.strip()
                fn_obj = item.get("function")
                if isinstance(fn_obj, Mapping):
                    fn_name = fn_obj.get("name")
                    if isinstance(fn_name, str) and fn_name:
                        slot["name"] += fn_name
                    fn_args = fn_obj.get("arguments")
                    if isinstance(fn_args, str):
                        slot["arguments_parts"].append(fn_args)
                    elif isinstance(fn_args, Mapping):
                        slot["arguments_obj"] = dict(fn_args)
                else:
                    top_name = item.get("name")
                    if isinstance(top_name, str) and top_name:
                        slot["name"] += top_name
                    top_args = item.get("arguments")
                    if isinstance(top_args, str):
                        slot["arguments_parts"].append(top_args)
                    elif isinstance(top_args, Mapping):
                        slot["arguments_obj"] = dict(top_args)
            else:
                seq = len(self._tool_calls) + len(self._openai_direct_calls) + 1
                try:
                    normalized = _normalize_single_call_dict(item, fallback_id=f"call_{seq}")
                except ValueError:
                    self.has_malformed_tool_call = True
                    continue
                if normalized is not None:
                    self._openai_direct_calls.append(normalized)

    def feed(self, chunk: str) -> AtemStreamDelta:
        """Feed a string chunk of any length (`>= 0` chars) and return safe-to-emit deltas."""
        if not chunk:
            return AtemStreamDelta()
        self._buf += chunk
        comm_out: list[str] = []
        user_out: list[str] = []
        self._drain(is_eof=False, comm_out=comm_out, user_out=user_out)
        return AtemStreamDelta(
            commentary_delta="".join(comm_out),
            user_delta="".join(user_out),
        )

    def finalize(self) -> ParsedAtemRound:
        """Flush remaining buffered characters at stream end and return `ParsedAtemRound`."""
        comm_out: list[str] = []
        user_out: list[str] = []
        self._drain(is_eof=True, comm_out=comm_out, user_out=user_out)
        self._close_active_text_segment()

        if self._mode == "think" and self._cur_think:
            thought = "".join(self._cur_think).strip()
            if thought:
                self._self_segments.append(thought)
            self._cur_think.clear()
            self._mode = "between"
        elif self._mode == "tool_calls":
            # Unclosed `<atem:function_calls>` block at EOF
            self.has_malformed_tool_call = True
            raw_block = "".join(self._cur_tool_block) + self._buf
            self._cur_tool_block.clear()
            self._buf = ""
            parsed_calls, _ = _parse_atem_function_calls_payload(
                raw_block,
                starting_seq=len(self._tool_calls) + 1,
            )
            self._tool_calls.extend(parsed_calls)
            self._mode = "between"

        all_calls: list[AtemToolCall] = list(self._tool_calls)
        all_calls.extend(self._openai_direct_calls)
        for slot_idx in sorted(self._openai_stream_slots):
            slot = self._openai_stream_slots[slot_idx]
            name = str(slot["name"]).strip()
            if not name:
                continue
            call_id = str(slot["id"]).strip() or f"call_{len(all_calls) + 1}"
            raw_args = (
                slot["arguments_obj"]
                if slot["arguments_obj"] is not None
                else "".join(slot["arguments_parts"])
            )
            try:
                args_dict = _coerce_arguments_dict(raw_args)
            except ValueError:
                self.has_malformed_tool_call = True
                continue
            all_calls.append(AtemToolCall(call_id=call_id, name=name, arguments=args_dict))

        return ParsedAtemRound(
            self_thought="\n".join(s for s in self._self_segments if s),
            commentary_text="\n".join(s for s in self._comm_segments if s),
            tool_calls=tuple(all_calls),
            user_text="".join(self._user_segments),
        )

    def _close_active_text_segment(self) -> None:
        if self._cur_self:
            seg = "".join(self._cur_self).strip()
            if seg:
                self._self_segments.append(seg)
            self._cur_self.clear()
        if self._cur_comm:
            seg = "".join(self._cur_comm)
            if seg:
                self._comm_segments.append(seg)
            self._cur_comm.clear()
        if self._cur_user:
            seg = "".join(self._cur_user)
            if seg:
                self._user_segments.append(seg)
            self._cur_user.clear()

    def _emit_to_active_channel(
        self,
        text: str,
        *,
        comm_out: list[str],
        user_out: list[str],
    ) -> None:
        if not text:
            return
        if self._mode == "self":
            self._cur_self.append(text)
        elif self._mode == "commentary":
            self._cur_comm.append(text)
            comm_out.append(text)
        elif self._mode == "user":
            self._cur_user.append(text)
            user_out.append(text)

    def _apply_matched_tag(
        self,
        kind: str,
        target_channel: Literal["self", "commentary", "user", ""],
        consumed: int,
    ) -> None:
        self._buf = self._buf[consumed:]
        self._initial_ws.clear()
        self._close_active_text_segment()
        if kind == "open_tool_calls":
            self._mode = "tool_calls"
        elif kind == "open_think":
            if self._mode in ("self", "commentary", "user"):
                self._mode_before_think = self._mode
            else:
                self._mode_before_think = "between"
            self._mode = "think"
        elif kind == "close_segment":
            self._mode = "between"
        elif kind == "switch_channel" and target_channel:
            self._mode = target_channel
        elif self._mode == "initial":
            self._mode = "between"

    def _drain(
        self,
        *,
        is_eof: bool,
        comm_out: list[str],
        user_out: list[str],
    ) -> None:
        while self._buf or (is_eof and self._initial_ws):
            if self._mode == "tool_calls":
                close_idx = self._buf.find(_CLOSE_TOOL_TAG)
                if close_idx != -1:
                    self._cur_tool_block.append(self._buf[:close_idx])
                    self._buf = self._buf[close_idx + len(_CLOSE_TOOL_TAG) :]
                    raw_payload = "".join(self._cur_tool_block)
                    self._cur_tool_block.clear()
                    calls, malformed = _parse_atem_function_calls_payload(
                        raw_payload,
                        starting_seq=len(self._tool_calls) + 1,
                    )
                    if malformed:
                        self.has_malformed_tool_call = True
                    self._tool_calls.extend(calls)
                    self._mode = "between"
                    continue
                if is_eof:
                    break
                keep = _longest_suffix_matching_prefix(self._buf, (_CLOSE_TOOL_TAG,))
                flush_end = len(self._buf) - keep
                if flush_end > 0:
                    self._cur_tool_block.append(self._buf[:flush_end])
                    self._buf = self._buf[flush_end:]
                break

            if self._mode == "think":
                close_idx = self._buf.find(_CLOSE_THINK_TAG)
                if close_idx != -1:
                    self._cur_think.append(self._buf[:close_idx])
                    self._buf = self._buf[close_idx + len(_CLOSE_THINK_TAG) :]
                    thought = "".join(self._cur_think).strip()
                    if thought:
                        self._self_segments.append(thought)
                    self._cur_think.clear()
                    self._mode = self._mode_before_think
                    self._mode_before_think = "between"
                    continue
                if is_eof:
                    if self._buf:
                        self._cur_think.append(self._buf)
                        self._buf = ""
                    break
                keep = _longest_suffix_matching_prefix(self._buf, (_CLOSE_THINK_TAG,))
                flush_end = len(self._buf) - keep
                if flush_end > 0:
                    self._cur_think.append(self._buf[:flush_end])
                    self._buf = self._buf[flush_end:]
                break

            if self._mode == "initial":
                # Buffer leading whitespace until we see whether an ATEM tag or plain text follows
                ws_end = 0
                while ws_end < len(self._buf) and self._buf[ws_end] in (" ", "\t", "\r", "\n"):
                    ws_end += 1
                if ws_end > 0:
                    self._initial_ws.append(self._buf[:ws_end])
                    self._buf = self._buf[ws_end:]
                if not self._buf:
                    if is_eof and self._initial_ws:
                        ws_text = "".join(self._initial_ws)
                        self._initial_ws.clear()
                        self._mode = "user"
                        self._emit_to_active_channel(ws_text, comm_out=comm_out, user_out=user_out)
                    break

                status, kind, target_chan, consumed = _try_match_tag_at_start(
                    self._buf,
                    allow_bare_to_header=True,
                    is_eof=is_eof,
                )
                if status == "need_more":
                    break
                if status == "matched":
                    self._apply_matched_tag(kind, target_chan, consumed)
                    continue

                # Plain non-ATEM text/JSON fallback (e.g. FakeAdapter): preserve leading whitespace
                self._mode = "user"
                if self._initial_ws:
                    ws_text = "".join(self._initial_ws)
                    self._initial_ws.clear()
                    self._emit_to_active_channel(ws_text, comm_out=comm_out, user_out=user_out)
                continue

            if self._mode == "between":
                ws_end = 0
                while ws_end < len(self._buf) and self._buf[ws_end] in (" ", "\t", "\r", "\n"):
                    ws_end += 1
                if ws_end > 0:
                    self._buf = self._buf[ws_end:]
                if not self._buf:
                    break

                status, kind, target_chan, consumed = _try_match_tag_at_start(
                    self._buf,
                    allow_bare_to_header=True,
                    is_eof=is_eof,
                )
                if status == "need_more":
                    break
                if status == "matched":
                    self._apply_matched_tag(kind, target_chan, consumed)
                    continue

                # Content directly after `</think>` / `<|end|>` without explicit `to=user` header
                self._mode = "user"
                continue

            # Active channel modes: `"self"`, `"commentary"`, `"user"`
            first_ch = self._buf[0]
            if first_ch == "<":
                status, kind, target_chan, consumed = _try_match_tag_at_start(
                    self._buf,
                    allow_bare_to_header=False,
                    is_eof=is_eof,
                )
                if status == "need_more":
                    break
                if status == "matched":
                    self._apply_matched_tag(kind, target_chan, consumed)
                    continue
                # Literal `<` (e.g. `3 < 5` or `<3`)
                self._buf = self._buf[1:]
                self._emit_to_active_channel("<", comm_out=comm_out, user_out=user_out)
                continue

            if first_ch in ("\r", "\n"):
                if first_ch == "\r" and len(self._buf) == 1 and not is_eof:
                    break
                nl_len = 2 if self._buf.startswith("\r\n") else 1
                if len(self._buf) == nl_len:
                    if not is_eof:
                        break
                    nl_str = self._buf[:nl_len]
                    self._buf = ""
                    self._emit_to_active_channel(nl_str, comm_out=comm_out, user_out=user_out)
                    break

                after_nl = self._buf[nl_len:]
                if after_nl[0] in ("<", "t"):
                    status, kind, target_chan, sub_consumed = _try_match_tag_at_start(
                        after_nl,
                        allow_bare_to_header=(after_nl[0] == "t"),
                        is_eof=is_eof,
                    )
                    if status == "need_more":
                        break
                    if status == "matched":
                        self._apply_matched_tag(kind, target_chan, nl_len + sub_consumed)
                        continue

                nl_str = self._buf[:nl_len]
                self._buf = self._buf[nl_len:]
                self._emit_to_active_channel(nl_str, comm_out=comm_out, user_out=user_out)
                continue

            # Emit safe run up to next `<`, `\r`, or `\n` in one slice
            stop_idx = len(self._buf)
            for special in ("<", "\r", "\n"):
                pos = self._buf.find(special)
                if pos != -1 and pos < stop_idx:
                    stop_idx = pos
            chunk_text = self._buf[:stop_idx]
            self._buf = self._buf[stop_idx:]
            self._emit_to_active_channel(chunk_text, comm_out=comm_out, user_out=user_out)
