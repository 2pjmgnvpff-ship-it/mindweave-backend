"""M6-ready async OpenAI-compatible adapter for Alibaba Bailian (`qwen3-asr-flash` / `qwen-vl-max` / `qwen-plus`),
Volcengine Ark, DeepSeek, and self-hosted `vLLM xgrammar` Qwen3 DPO/SFT LoRA endpoints.

Explicitly forbids DeepSeek-R1 / `*-reasoner` models per ADR-001 due to uncontrolled first-token latency,
while cleanly stripping bounded Qwen3 `<think>...</think>` blocks from self-hosted LoRA outputs.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx

from mindweave.ai.adapters.base import (
    AdapterCallRequest,
    AdapterCallResponse,
    AdapterPermanentError,
    AdapterTransientError,
)
from mindweave.ai.metering import estimate_token_count
from mindweave.ai.schemas.radar import AudioTranscriptSegment

_TRANSIENT_HTTP_CODES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})
# Muse-Glimmer-1.5-30B tokenizes `<|im_end|>` as 5 BPE tokens (not in eos_token_id); explicit
# stop sequences + bounded max_tokens prevent runaway loops & timeouts on self-hosted vLLM.
_LORA_DEFAULT_STOP_SEQUENCES: tuple[str, ...] = (
    "<|im_end|>",
    "<|im_start|>",
    "<|end_of_text|>",
    "<|eot|>",
)
_LORA_DEFAULT_MAX_TOKENS: int = 1024
_LORA_EXTRACT_DEFAULT_MAX_TOKENS: int = 2048
_ORGAN1_LORA_EXTRACT_TASKS: frozenset[str] = frozenset(
    {
        "parse_screenshot",
        "extract_record",
        "consolidate_memory",
        "safety_classify",
        "summarize_thread",
    }
)
_LEADING_THINK_BLOCK_RE = re.compile(r"^\s*<think>([\s\S]*?)</think>\s*", re.IGNORECASE)
_INLINE_EMOTION_TAG_RE = re.compile(
    r"<\|(?P<tag>HAPPY|SAD|ANGRY|NEUTRAL|FEARFUL|DISGUSTED|SURPRISED|Cry|Laughter|Breath)\|>",
    re.IGNORECASE,
)


def validate_non_reasoning_model(model: str) -> None:
    """Enforce ADR-001 ban on DeepSeek-R1 / reasoning models."""
    lowered = model.strip().lower()
    if "reasoner" in lowered or "-r1" in lowered or "_r1" in lowered or lowered.endswith("r1"):
        raise AdapterPermanentError(
            f"Model '{model}' is forbidden by ADR-001 (reasoning models violate first-token latency)."
        )


def _extract_hotwords(request: AdapterCallRequest) -> list[str]:
    seen: set[str] = set()
    vocab: list[str] = []
    candidates: list[str] = list(request.custom_vocabulary)
    ctx = request.structured_context or {}
    for container in (ctx, ctx.get("payload") if isinstance(ctx.get("payload"), dict) else {}):
        if isinstance(container, dict):
            names = container.get("known_person_names")
            if isinstance(names, list | tuple):
                candidates.extend(str(n) for n in names)
    for raw in candidates:
        term = raw.strip()
        if term and term not in seen:
            seen.add(term)
            vocab.append(term)
            if len(vocab) >= 1000:
                break
    return vocab


def _strip_leading_think_block(content: str) -> tuple[str, str]:
    """Strip leading `<think>...</think>` block(s) from Qwen3 output; returns `(clean_text, think_text)`."""
    think_parts: list[str] = []
    remaining = content
    while True:
        match = _LEADING_THINK_BLOCK_RE.match(remaining)
        if match is None:
            break
        think_parts.append(match.group(1).strip())
        remaining = remaining[match.end() :]
    return remaining, "\n".join(p for p in think_parts if p)


def _build_response_format(request: AdapterCallRequest) -> dict[str, Any] | None:
    if request.raw_atem_passthrough or request.tools:
        return None
    if request.json_schema is not None:
        raw_schema = request.json_schema
        schema_name = str(raw_schema.get("title") or request.task or "mindweave_output")
        if "schema" in raw_schema and isinstance(raw_schema.get("schema"), dict):
            spec = dict(raw_schema)
            spec.setdefault("name", schema_name)
            spec.setdefault("strict", True)
        else:
            spec = {
                "name": schema_name,
                "schema": raw_schema,
                "strict": True,
            }
        return {"type": "json_schema", "json_schema": spec}
    if request.response_schema is not None:
        return {"type": "json_object"}
    return None


def _parse_oai_audio_segments(
    *,
    message: dict[str, Any],
    data: dict[str, Any],
    clean_text: str,
    is_audio_request: bool,
) -> tuple[AudioTranscriptSegment, ...]:
    annotations = message.get("annotations")
    segments: list[AudioTranscriptSegment] = []
    top_emotion: str | None = None

    if isinstance(annotations, list):
        for ann in annotations:
            if not isinstance(ann, dict):
                continue
            emo_val = ann.get("emotion")
            if emo_val is None and isinstance(ann.get("audio_info"), dict):
                emo_val = ann["audio_info"].get("emotion")
            if emo_val is None and isinstance(ann.get("audio_emotion"), dict):
                emo_val = ann["audio_emotion"].get("emotion")
            emo = str(emo_val).strip().lower() if emo_val else None
            if emo and top_emotion is None:
                top_emotion = emo

            if any(k in ann for k in ("start_ms", "end_ms", "text", "transcript")):
                s_ms = max(0, int(ann.get("start_ms") or 0))
                e_ms = max(s_ms, int(ann.get("end_ms") or s_ms))
                seg_text = str(ann.get("text") or ann.get("transcript") or clean_text).strip()
                spk = ann.get("speaker")
                if seg_text:
                    segments.append(
                        AudioTranscriptSegment(
                            start_ms=s_ms,
                            end_ms=e_ms,
                            speaker=str(spk).strip() if spk else None,
                            text=seg_text,
                            emotion=emo or top_emotion,
                        )
                    )

    if segments:
        return tuple(segments)

    raw_segs = data.get("segments")
    if isinstance(raw_segs, list):
        for item in raw_segs:
            if isinstance(item, dict):
                seg_text = str(item.get("text") or "").strip()
                if seg_text:
                    s_ms = max(0, round(float(item.get("start_ms", item.get("start", 0) * 1000))))
                    e_ms = max(s_ms, round(float(item.get("end_ms", item.get("end", 0) * 1000))))
                    emo_raw = item.get("emotion")
                    segments.append(
                        AudioTranscriptSegment(
                            start_ms=s_ms,
                            end_ms=e_ms,
                            speaker=str(item["speaker"]).strip() if item.get("speaker") else None,
                            text=seg_text,
                            emotion=str(emo_raw).strip().lower() if emo_raw else top_emotion,
                        )
                    )
        if segments:
            return tuple(segments)

    if top_emotion is None:
        tag_match = _INLINE_EMOTION_TAG_RE.search(clean_text)
        if tag_match is not None:
            top_emotion = tag_match.group("tag").lower()

    if (is_audio_request or top_emotion is not None) and clean_text.strip():
        stripped_text = _INLINE_EMOTION_TAG_RE.sub("", clean_text).strip()
        if stripped_text:
            return (
                AudioTranscriptSegment(
                    start_ms=0,
                    end_ms=0,
                    speaker=None,
                    text=stripped_text,
                    emotion=top_emotion,
                ),
            )
    return ()


class OpenAICompatibleAdapter:
    """Async `httpx` OpenAI-compatible chat/vision/audio/LoRA adapter for domestic M6 providers."""

    def __init__(
        self,
        *,
        provider_name: str,
        api_key: str,
        base_url: str,
        default_model: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if default_model:
            validate_non_reasoning_model(default_model)
        self._provider_name = provider_name.strip().lower()
        self._api_key = api_key.strip()
        self._base_url = base_url.rstrip("/")
        self._default_model = default_model
        self._transport = transport

    @property
    def provider_name(self) -> str:
        return self._provider_name

    def _is_lora_provider(self) -> bool:
        return self._provider_name in ("lora", "lora_extract")

    def _is_organ1_extract_lora(self, request: AdapterCallRequest) -> bool:
        return self._provider_name == "lora_extract" or (
            self._provider_name == "lora" and request.task in _ORGAN1_LORA_EXTRACT_TASKS
        )

    def _build_messages(self, request: AdapterCallRequest) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        system_parts: list[str] = []

        if request.system_instruction and request.system_instruction.strip():
            system_parts.append(request.system_instruction.strip())

        is_audio = bool(request.media_mime_type and request.media_mime_type.startswith("audio/"))
        if is_audio:
            hotwords = _extract_hotwords(request)
            if hotwords:
                system_parts.append(
                    f"语音识别联系人与专有热词表（请优先匹配，严防同音字误写）：{'、'.join(hotwords)}"
                )

        if (
            request.response_schema is not None
            and request.json_schema is None
            and not request.raw_atem_passthrough
        ):
            schema_str = json.dumps(
                request.response_schema.model_json_schema(),
                ensure_ascii=False,
            )
            system_parts.append(
                f"请严格输出符合以下 JSON Schema 的合法 JSON 对象，严禁输出额外文字：\n{schema_str}"
            )

        if request.messages:
            first_is_system = request.messages[0].get("role") == "system"
            if system_parts and not first_is_system:
                messages.append({"role": "system", "content": "\n\n".join(system_parts)})
            prev_had_oai_tool_calls = False
            for raw_msg in request.messages:
                msg_copy = dict(raw_msg)
                role = str(msg_copy.get("role") or "user")
                if role == "assistant":
                    prev_had_oai_tool_calls = bool(msg_copy.get("tool_calls"))
                    messages.append(msg_copy)
                elif (
                    role == "tool" and not self._is_lora_provider() and not prev_had_oai_tool_calls
                ):
                    # Commercial OpenAI endpoints require `assistant.tool_calls` for `role: "tool"`;
                    # pass `<atem:function_results>` as a user continuation message on non-LoRA fallbacks.
                    messages.append({"role": "user", "content": str(msg_copy.get("content") or "")})
                else:
                    messages.append(msg_copy)
            return messages

        if system_parts:
            messages.append({"role": "system", "content": "\n\n".join(system_parts)})

        if request.media_bytes is not None and request.media_mime_type:
            mime = request.media_mime_type.strip().lower()
            if mime.startswith("image/"):
                b64 = base64.b64encode(request.media_bytes).decode("ascii")
                data_uri = f"data:{request.media_mime_type};base64,{b64}"
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": data_uri}},
                            {"type": "text", "text": request.prompt},
                        ],
                    }
                )
            elif mime.startswith("audio/"):
                # ADR-009: 100% in-memory Base64 Data URI — ZERO public audio URLs!
                b64 = base64.b64encode(request.media_bytes).decode("ascii")
                data_uri = f"data:{request.media_mime_type};base64,{b64}"
                audio_fmt = mime.split("/", 1)[1].split(";", 1)[0].strip() or "webm"
                content_parts: list[dict[str, Any]] = [
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": data_uri,
                            "format": audio_fmt,
                        },
                    }
                ]
                if request.prompt:
                    content_parts.append({"type": "text", "text": request.prompt})
                messages.append({"role": "user", "content": content_parts})
            else:
                raise AdapterPermanentError(
                    f"Provider '{self._provider_name}' chat endpoint only accepts image/* or audio/* media; "
                    f"got '{request.media_mime_type}'"
                )
        else:
            messages.append({"role": "user", "content": request.prompt})

        return messages

    def _headers(self) -> dict[str, str]:
        if not self._api_key and not self._is_lora_provider():
            raise AdapterPermanentError(f"API key for provider '{self._provider_name}' is missing")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _build_chat_template_kwargs(self, request: AdapterCallRequest) -> dict[str, Any] | None:
        if not self._is_lora_provider() and request.chat_template_kwargs is None:
            return None
        if not self._is_lora_provider():
            return dict(request.chat_template_kwargs or {})

        # Organ-1 Pre-Archive Qwen3-VL-8B (`lora_extract` / extraction tasks): pure non-thinking JSON!
        if self._is_organ1_extract_lora(request):
            merged_extract = dict(request.chat_template_kwargs or {})
            merged_extract.setdefault("enable_thinking", False)
            return merged_extract

        # Organ-2 Cupid Muse-Glimmer-1.5-30B (`lora` `:8009`): 4-channel ATEM template kwargs
        explicit: dict[str, Any] = dict(request.chat_template_kwargs or {})
        effort_map: dict[str, str] = {
            "minimal": "minimal",
            "low": "low",
            "medium": "medium",
            "high": "high",
        }
        if explicit.get("reasoning_effort"):
            reasoning_effort = str(explicit["reasoning_effort"]).strip().lower()
        else:
            raw_level = (request.thinking_level or "medium").strip().lower()
            reasoning_effort = effort_map.get(raw_level, "medium")

        ctx = request.structured_context or {}
        payload_ctx = ctx.get("payload") if isinstance(ctx.get("payload"), dict) else {}

        current_local_date = str(explicit.get("current_local_date") or "").strip()
        if not current_local_date:
            for container in (ctx, payload_ctx):
                if not isinstance(container, dict):
                    continue
                cand_date = container.get("current_local_date") or container.get("current_date")
                if not cand_date and isinstance(container.get("current_timestamp"), str):
                    cand_date = container["current_timestamp"][:10]
                if isinstance(cand_date, str) and cand_date.strip():
                    current_local_date = cand_date.strip()
                    break
        if not current_local_date:
            from datetime import UTC, datetime

            current_local_date = datetime.now(UTC).date().isoformat()

        soul_prefs_hint = str(explicit.get("soul_prefs_hint") or "").strip()
        if not soul_prefs_hint:
            for container in (ctx, payload_ctx):
                if isinstance(container, dict) and isinstance(
                    container.get("soul_prefs_hint"), str
                ):
                    cand_hint = container["soul_prefs_hint"].strip()
                    if cand_hint:
                        soul_prefs_hint = cand_hint
                        break

        if "tools" in explicit and isinstance(explicit["tools"], list | tuple):
            lora_tools = [dict(t) for t in explicit["tools"] if isinstance(t, dict)]
        elif request.tools:
            lora_tools = [dict(t) for t in request.tools]
        else:
            lora_tools = []

        if "force_user_channel_prefill" in explicit:
            force_prefill = bool(explicit["force_user_channel_prefill"])
        else:
            force_prefill = bool(
                request.json_schema is not None and not request.raw_atem_passthrough
            )

        merged = dict(explicit)
        merged.update(
            {
                "tools": lora_tools,
                "reasoning_effort": reasoning_effort,
                "current_local_date": current_local_date,
                "soul_prefs_hint": soul_prefs_hint,
                "force_user_channel_prefill": force_prefill,
            }
        )
        return merged

    async def complete(self, request: AdapterCallRequest) -> AdapterCallResponse:
        model = request.model or self._default_model or ""
        if not model:
            raise AdapterPermanentError(f"No model configured for '{self._provider_name}'")
        validate_non_reasoning_model(model)

        headers = self._headers()
        body: dict[str, Any] = {
            "model": model,
            "messages": self._build_messages(request),
            "temperature": request.temperature,
            "stream": False,
        }
        if request.tools and not self._is_lora_provider():
            body["tools"] = [
                {"type": "function", "function": dict(t["function"])}
                if "function" in t
                else dict(t)
                for t in request.tools
            ]
        if self._is_organ1_extract_lora(request):
            body["temperature"] = 0.0
            body.setdefault("max_tokens", _LORA_EXTRACT_DEFAULT_MAX_TOKENS)
        elif self._is_lora_provider():
            body.setdefault("stop", list(_LORA_DEFAULT_STOP_SEQUENCES))
            body.setdefault("max_tokens", _LORA_DEFAULT_MAX_TOKENS)
        tpl_kwargs = self._build_chat_template_kwargs(request)
        if tpl_kwargs is not None:
            body["chat_template_kwargs"] = tpl_kwargs
        resp_fmt = _build_response_format(request)
        if resp_fmt is not None:
            body["response_format"] = resp_fmt

        url = f"{self._base_url}/chat/completions"
        try:
            async with httpx.AsyncClient(
                timeout=request.timeout_seconds,
                transport=self._transport,
            ) as client:
                resp = await client.post(url, headers=headers, json=body)
        except (TimeoutError, httpx.TimeoutException, httpx.TransportError) as exc:
            raise AdapterTransientError(
                f"{self._provider_name} transport/timeout error: {type(exc).__name__}"
            ) from exc

        if resp.status_code in _TRANSIENT_HTTP_CODES:
            raise AdapterTransientError(f"{self._provider_name} transient HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise AdapterPermanentError(f"{self._provider_name} permanent HTTP {resp.status_code}")

        try:
            data = resp.json()
            choices = data.get("choices") or []
            message = (choices[0].get("message") if choices else None) or {}
            raw_content = str(message.get("content") or "")
            reasoning_content = str(message.get("reasoning_content") or "")
            stripped_content, inline_think = _strip_leading_think_block(raw_content)
            inline_atem_tool_calls: tuple[dict[str, Any], ...] = ()
            if not request.raw_atem_passthrough and (
                "<|channel|>" in stripped_content
                or "<|end|>" in stripped_content
                or "<|im_end|>" in stripped_content
                or "<atem:function_calls>" in stripped_content
            ):
                from mindweave.modules.companion.domain.atem_protocol import AtemStreamingParser

                atem_input = (
                    stripped_content
                    if "<|channel|>" in stripped_content
                    else f"<|channel|>user\n{stripped_content}"
                )
                atem_parser = AtemStreamingParser()
                atem_parser.feed(atem_input)
                atem_parsed = atem_parser.finalize()
                stripped_content = atem_parsed.user_text.strip()
                if atem_parsed.self_thought.strip():
                    inline_think = "\n".join(
                        p for p in (inline_think, atem_parsed.self_thought.strip()) if p
                    )
                if atem_parsed.tool_calls:
                    inline_atem_tool_calls = tuple(
                        {
                            "id": tc.call_id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                            },
                        }
                        for tc in atem_parsed.tool_calls
                    )
            clean_content = raw_content if request.raw_atem_passthrough else stripped_content

            raw_tcs = message.get("tool_calls")
            tool_calls = (
                tuple(dict(tc) for tc in raw_tcs if isinstance(tc, dict))
                if isinstance(raw_tcs, list)
                else ()
            )
            if not tool_calls and inline_atem_tool_calls:
                tool_calls = inline_atem_tool_calls

            usage = data.get("usage") or {}
            in_tok = int(usage.get("prompt_tokens") or 0) or estimate_token_count(request.prompt)
            out_tok = int(usage.get("completion_tokens") or 0) or estimate_token_count(
                clean_content
            )
            details = usage.get("completion_tokens_details") or {}
            reasoning_tok = int(details.get("reasoning_tokens") or 0)
            if reasoning_tok <= 0:
                combined_think = "\n".join(
                    part for part in (reasoning_content.strip(), inline_think) if part
                )
                reasoning_tok = estimate_token_count(combined_think) if combined_think else 0

            is_audio = bool(
                request.media_mime_type and request.media_mime_type.startswith("audio/")
            )
            segments = _parse_oai_audio_segments(
                message=message,
                data=data,
                clean_text=stripped_content,
                is_audio_request=is_audio,
            )
        except Exception as exc:
            raise AdapterPermanentError(
                f"{self._provider_name} malformed response envelope"
            ) from exc

        return AdapterCallResponse(
            text=clean_content,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            thinking_tokens=reasoning_tok,
            transcript_segments=segments,
            tool_calls=tool_calls,
        )

    async def stream(self, request: AdapterCallRequest) -> AsyncIterator[str]:
        model = request.model or self._default_model or ""
        if not model:
            raise AdapterPermanentError(f"No model configured for '{self._provider_name}'")
        validate_non_reasoning_model(model)

        headers = self._headers()
        body: dict[str, Any] = {
            "model": model,
            "messages": self._build_messages(request),
            "temperature": request.temperature,
            "stream": True,
        }
        if request.tools and not self._is_lora_provider():
            body["tools"] = [
                {"type": "function", "function": dict(t["function"])}
                if "function" in t
                else dict(t)
                for t in request.tools
            ]
        if self._is_organ1_extract_lora(request):
            body["temperature"] = 0.0
            body.setdefault("max_tokens", _LORA_EXTRACT_DEFAULT_MAX_TOKENS)
        elif self._is_lora_provider():
            body.setdefault("stop", list(_LORA_DEFAULT_STOP_SEQUENCES))
            body.setdefault("max_tokens", _LORA_DEFAULT_MAX_TOKENS)
        tpl_kwargs = self._build_chat_template_kwargs(request)
        if tpl_kwargs is not None:
            body["chat_template_kwargs"] = tpl_kwargs
        resp_fmt = _build_response_format(request)
        if resp_fmt is not None:
            body["response_format"] = resp_fmt
        url = f"{self._base_url}/chat/completions"

        # State machine to suppress leading `<think>...</think>` blocks unless ATEM parser owns stream
        think_state = "passthrough" if request.raw_atem_passthrough else "detect"
        think_buf = ""
        streamed_tool_slots: dict[int, dict[str, Any]] = {}

        try:
            async with (
                httpx.AsyncClient(
                    timeout=request.timeout_seconds,
                    transport=self._transport,
                ) as client,
                client.stream("POST", url, headers=headers, json=body) as resp,
            ):
                if resp.status_code in _TRANSIENT_HTTP_CODES:
                    raise AdapterTransientError(
                        f"{self._provider_name} stream transient HTTP {resp.status_code}"
                    )
                if resp.status_code >= 400:
                    raise AdapterPermanentError(
                        f"{self._provider_name} stream permanent HTTP {resp.status_code}"
                    )

                async for raw_line in resp.aiter_lines():
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    payload_str = line[5:].strip()
                    if payload_str == "[DONE]":
                        break
                    try:
                        chunk_obj = json.loads(payload_str)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk_obj.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}

                    raw_delta_tcs = delta.get("tool_calls")
                    if isinstance(raw_delta_tcs, list):
                        for idx_pos, tc_item in enumerate(raw_delta_tcs):
                            if not isinstance(tc_item, dict):
                                continue
                            slot_idx = int(tc_item.get("index", idx_pos))
                            slot = streamed_tool_slots.setdefault(
                                slot_idx,
                                {"id": "", "name": "", "arguments_parts": []},
                            )
                            if isinstance(tc_item.get("id"), str) and tc_item["id"].strip():
                                slot["id"] = tc_item["id"].strip()
                            fn_part = tc_item.get("function")
                            if isinstance(fn_part, dict):
                                if isinstance(fn_part.get("name"), str):
                                    slot["name"] += fn_part["name"]
                                if isinstance(fn_part.get("arguments"), str):
                                    slot["arguments_parts"].append(fn_part["arguments"])

                    piece = delta.get("content")
                    if not piece:
                        continue
                    text_piece = str(piece)

                    if think_state == "passthrough":
                        yield text_piece
                        continue

                    think_buf += text_piece
                    if think_state == "detect":
                        lstripped = think_buf.lstrip()
                        if not lstripped:
                            continue
                        lower_head = lstripped.lower()
                        if len(lower_head) < 7 and "<think>".startswith(lower_head):
                            continue
                        if lower_head.startswith("<think>"):
                            think_state = "in_think"
                            think_buf = lstripped[7:]
                        else:
                            think_state = "passthrough"
                            out_piece = think_buf
                            think_buf = ""
                            yield out_piece
                            continue

                    if think_state == "in_think":
                        close_idx = think_buf.lower().find("</think>")
                        if close_idx != -1:
                            after_think = think_buf[close_idx + 8 :].lstrip()
                            think_buf = ""
                            think_state = "passthrough"
                            if after_think:
                                yield after_think

                if streamed_tool_slots:
                    assembled_calls: list[dict[str, Any]] = []
                    for slot_idx in sorted(streamed_tool_slots):
                        slot = streamed_tool_slots[slot_idx]
                        name = str(slot["name"]).strip()
                        if not name:
                            continue
                        raw_arg_str = "".join(slot["arguments_parts"]).strip()
                        try:
                            parsed_args = json.loads(raw_arg_str) if raw_arg_str else {}
                        except json.JSONDecodeError:
                            parsed_args = {}
                        assembled_calls.append(
                            {
                                "id": str(slot["id"]).strip() or f"call_{slot_idx + 1}",
                                "name": name,
                                "arguments": parsed_args,
                            }
                        )
                    if assembled_calls:
                        serialized_calls = json.dumps(assembled_calls, ensure_ascii=False)
                        yield f"<atem:function_calls>{serialized_calls}</atem:function_calls>"
        except (TimeoutError, httpx.TimeoutException, httpx.TransportError) as exc:
            raise AdapterTransientError(
                f"{self._provider_name} stream transport/timeout error: {type(exc).__name__}"
            ) from exc
