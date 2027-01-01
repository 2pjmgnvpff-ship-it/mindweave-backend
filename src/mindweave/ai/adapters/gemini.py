"""Async Google GenAI (`google.genai` + `/v1beta/openai` Bearer proxy route) 4-Organ multimodal,
4-bucket waterfall & structured output adapter.

Architectural Contract (`.importlinter`): `google.genai` MUST ONLY be imported inside
`mindweave.ai.adapters`.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import subprocess
import tempfile
import wave
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, ValidationError
from pypinyin import Style, lazy_pinyin

from mindweave.ai.adapters.base import (
    AdapterCallRequest,
    AdapterCallResponse,
    AdapterPermanentError,
    AdapterTransientError,
    ThinkingLevel,
)
from mindweave.ai.metering import estimate_token_count
from mindweave.ai.schemas.radar import AudioTranscriptSegment
from mindweave.ai.validators.json_repair import repair_json_object

_TRANSIENT_STATUS_CODES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})
_MIN_MODERN_OUTPUT_TOKENS: int = 16384
_MAX_CUSTOM_VOCAB_TERMS: int = 1000
_DEFAULT_GEMINI_OPENAI_BASE_URL: str = "https://generativelanguage.googleapis.com/v1beta/openai"

SYSTEM_RESERVED_ASR_TERMS: tuple[str, ...] = (
    "丘比特",
    "心络",
    "银箭",
    "金箭",
    "水晶箭",
)

_ASR_GUARDRAIL_INSTRUCTIONS: str = (
    "【语音转写铁律】\n"
    "1. 输出必须 100% 为中国大陆简体中文（简体中文 zh-Hans），严禁输出任何繁體中文（即使为台湾腔或男声合成音色）。\n"
    "2. 系统保留唤醒词保护（最高优先级）：丘比特、心络、银箭、金箭、水晶箭。"
    "当听到开头唤醒词如「诶丘比特」「嗨丘比特」「问问丘比特」时，必须准确转写为「丘比特」，"
    "绝对禁止将其强行替换为联系人热词（如陈默/陈墨）！\n"
    "3. 注意中文口语陈述语气词「嘛」与疑问词「吗？」的区分：当说话人是在陈述已知近况"
    "（如「她最近把冰饮戒了嘛」「本来就是这样嘛」）且语调平缓非发问时，应写为「嘛。」而非「吗？」，"
    "避免把陈述事实误写成疑问句；忠实保留常见英文借词（Livehouse、Bistro、Citywalk）与文化/专业名词"
    "（坂本龙一、首版黑胶、瑰夏手冲咖啡豆），严禁凭空捏造虚构地名（如归夏舍）或替换为其他歌手。"
)

_MODERN_GEMINI_MARKERS: tuple[str, ...] = (
    "helium",
    "hydrogen",
    "carbon",
    "neon",
    "argon",
    "transcribe",
    "decision",
    "gemini-4",
    "gemini-3",
    "gemma-4",
)
_NO_MINIMAL_THINKING_MARKERS: tuple[str, ...] = ("hydrogen", "3.8-flash")
_CODE_FENCE_WRAP_RE = re.compile(r"^\s*```(?:[a-zA-Z0-9_-]+)?\s*\n(.*?)\n?\s*```\s*$", re.DOTALL)

_TIMESTAMP_LINE_RE = re.compile(
    r"^\s*\[(?P<start>\d{1,2}:\d{2}(?:\.\d{1,3})?)\s*[-–>~]+\s*"
    r"(?P<end>\d{1,2}:\d{2}(?:\.\d{1,3})?)\]\s*"
    r"(?:(?P<speaker>[^:：\]]{1,24})[:：]\s*)?(?P<text>.+?)\s*$"
)


def _fuzzy_pinyin_signature(term: str) -> tuple[str, ...]:
    cjk_chars = "".join(ch for ch in term.strip() if "\u4e00" <= ch <= "\u9fff")
    if not cjk_chars:
        return ()
    norm: list[str] = []
    for syl in lazy_pinyin(cjk_chars, style=Style.NORMAL):
        s = syl.lower()
        for retro, flat in (("zh", "z"), ("ch", "c"), ("sh", "s")):
            if s.startswith(retro):
                s = flat + s[2:]
                break
        if s.endswith("ing"):
            s = s[:-3] + "in"
        elif s.endswith("eng"):
            s = s[:-3] + "en"
        elif s.endswith("ang"):
            s = s[:-3] + "an"
        norm.append(s)
    return tuple(norm)


_RESERVED_PINYIN_SIGNATURES: frozenset[tuple[str, ...]] = frozenset(
    sig for term in SYSTEM_RESERVED_ASR_TERMS if (sig := _fuzzy_pinyin_signature(term))
)
_RESERVED_EXACT_LOWER: frozenset[str] = frozenset(t.lower() for t in SYSTEM_RESERVED_ASR_TERMS)


def filter_safe_asr_contact_hotwords(candidates: Sequence[str]) -> list[str]:
    """Filter contact hotwords so none phonetically collide with system reserved wake-words."""
    seen: set[str] = set()
    safe: list[str] = []
    for raw in candidates:
        term = str(raw or "").strip()
        if not term or term in seen:
            continue
        if term.lower() in _RESERVED_EXACT_LOWER:
            continue
        sig = _fuzzy_pinyin_signature(term)
        if sig and sig in _RESERVED_PINYIN_SIGNATURES:
            continue
        seen.add(term)
        safe.append(term)
        if len(safe) >= _MAX_CUSTOM_VOCAB_TERMS:
            break
    return safe


def _is_transcribe_request(request: AdapterCallRequest) -> bool:
    return request.task == "transcribe"


def _is_modern_gemini_model(model: str) -> bool:
    lowered = model.strip().lower()
    return any(marker in lowered for marker in _MODERN_GEMINI_MARKERS)


def _resolve_thinking_level_for_model(model: str, level: ThinkingLevel) -> str:
    lowered = model.strip().lower()
    if level == "minimal" and any(m in lowered for m in _NO_MINIMAL_THINKING_MARKERS):
        return "low"
    return level


def _hop_timeout_seconds(
    request_timeout: float,
    *,
    model: str,
    has_next_hop: bool,
) -> float:
    timeout_val = float(request_timeout)
    normalized = model.removeprefix("models/").strip().lower()
    if (
        has_next_hop
        and normalized in ("gemini-helium", "gemini-3-flash-preview")
        and timeout_val > 11.0
    ):
        return 11.0
    return timeout_val


def _parse_time_to_ms(value: Any) -> int:
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, round(value * 1000.0))
    if isinstance(value, str):
        raw = value.strip().lower()
        if not raw:
            return 0
        if raw.endswith("ms"):
            try:
                return max(0, round(float(raw[:-2])))
            except ValueError:
                return 0
        if raw.endswith("s"):
            try:
                return max(0, round(float(raw[:-1]) * 1000.0))
            except ValueError:
                return 0
        if ":" in raw:
            parts = raw.split(":")
            try:
                if len(parts) == 2:
                    mins = int(parts[0])
                    secs = float(parts[1])
                    return max(0, round((mins * 60.0 + secs) * 1000.0))
                if len(parts) == 3:
                    hrs = int(parts[0])
                    mins = int(parts[1])
                    secs = float(parts[2])
                    return max(0, round((hrs * 3600.0 + mins * 60.0 + secs) * 1000.0))
            except ValueError:
                return 0
        try:
            return max(0, round(float(raw)))
        except ValueError:
            return 0
    return 0


def _extract_custom_vocabulary(request: AdapterCallRequest) -> list[str]:
    candidates: list[str] = list(request.custom_vocabulary)
    ctx = request.structured_context or {}
    for container in (ctx, ctx.get("payload") if isinstance(ctx.get("payload"), dict) else {}):
        if isinstance(container, dict):
            names = container.get("known_person_names")
            if isinstance(names, list | tuple):
                candidates.extend(str(n) for n in names)
    return filter_safe_asr_contact_hotwords(candidates)


def _build_transcribe_user_prompt(request: AdapterCallRequest) -> str:
    base_prompt = (request.prompt or "").strip()
    vocab = _extract_custom_vocabulary(request)
    has_guardrails = "诶丘比特" in base_prompt and "简体中文" in base_prompt
    sections: list[str] = []
    if base_prompt:
        sections.append(base_prompt)
    if not has_guardrails:
        sections.append(_ASR_GUARDRAIL_INSTRUCTIONS)
    if vocab:
        joined_so_far = "\n\n".join(sections)
        if not all(term in joined_so_far for term in vocab):
            sections.append(
                f"联系人与专有热词表（仅用于句中真实提及人物称呼的同音纠偏，严禁覆盖开头唤醒词「丘比特」）："
                f"{'、'.join(vocab)}。"
            )
    return "\n\n".join(sections).strip()


def _coerce_transcribe_schema_output(
    raw_text: str,
    response_schema: type[BaseModel] | None,
) -> str:
    """Coerce plain-text or JSON multimodal ASR output into `TranscribeOutput` JSON."""
    if response_schema is None:
        return raw_text
    cleaned = (raw_text or "").strip()
    m_fence = _CODE_FENCE_WRAP_RE.match(cleaned)
    if m_fence is not None:
        cleaned = m_fence.group(1).strip()
    if "{" in cleaned:
        repaired = repair_json_object(cleaned)
        if isinstance(repaired, dict):
            validated: BaseModel | None = None
            try:
                validated = response_schema.model_validate(repaired)
            except ValidationError:
                validated = None
            if validated is not None:
                return validated.model_dump_json()

    fields = getattr(response_schema, "model_fields", {})
    payload: dict[str, Any]
    if "raw_transcript" in fields and "corrected_transcript" in fields:
        payload = {
            "raw_transcript": cleaned,
            "corrected_transcript": cleaned,
        }
    else:
        payload = {"text": cleaned}
        if "language" in fields:
            payload["language"] = "zh-CN"
    return json.dumps(payload, ensure_ascii=False)


def _segment_from_dict(item: dict[str, Any]) -> AudioTranscriptSegment | None:
    text = str(item.get("text") or item.get("transcript") or "").strip()
    if not text:
        return None
    start_ms = (
        _parse_time_to_ms(item["start_ms"])
        if "start_ms" in item
        else _parse_time_to_ms(item.get("start") or item.get("start_offset") or 0)
    )
    end_ms = (
        _parse_time_to_ms(item["end_ms"])
        if "end_ms" in item
        else _parse_time_to_ms(item.get("end") or item.get("end_offset") or start_ms)
    )
    if end_ms < start_ms:
        end_ms = start_ms
    speaker_raw = item.get("speaker") or item.get("speaker_label")
    speaker = str(speaker_raw).strip() if speaker_raw else None
    emotion_raw = item.get("emotion")
    emotion = str(emotion_raw).strip().lower() if emotion_raw else None
    return AudioTranscriptSegment(
        start_ms=start_ms,
        end_ms=end_ms,
        speaker=speaker,
        text=text,
        emotion=emotion,
    )


def _parse_transcript_segments(response: Any, text: str) -> tuple[AudioTranscriptSegment, ...]:
    segments: list[AudioTranscriptSegment] = []

    # 1. Native SDK transcription objects if attached to response/candidates
    native_trans = getattr(response, "transcription", None)
    if isinstance(native_trans, list):
        for tr in native_trans:
            tr_text = str(getattr(tr, "text", "") or "").strip()
            if tr_text:
                start_ms = _parse_time_to_ms(getattr(tr, "start_offset", 0))
                end_ms = max(start_ms, _parse_time_to_ms(getattr(tr, "end_offset", start_ms)))
                spk = getattr(tr, "speaker_label", None)
                segments.append(
                    AudioTranscriptSegment(
                        start_ms=start_ms,
                        end_ms=end_ms,
                        speaker=str(spk).strip() if spk else None,
                        text=tr_text,
                    )
                )
    if segments:
        return tuple(segments)

    # 2. Structured JSON payload with `segments` / `transcript_segments` / `utterances`
    stripped = (text or "").strip()
    if "{" in stripped:
        parsed_obj = repair_json_object(stripped)
        if isinstance(parsed_obj, dict):
            raw_list = (
                parsed_obj.get("segments")
                or parsed_obj.get("transcript_segments")
                or parsed_obj.get("utterances")
            )
            if isinstance(raw_list, list):
                for entry in raw_list:
                    if isinstance(entry, dict):
                        seg = _segment_from_dict(entry)
                        if seg is not None:
                            segments.append(seg)
                if segments:
                    return tuple(segments)

    # 3. Timestamped transcript lines (`[00:01.200 - 00:04.500] Speaker 1: ...`)
    for line in stripped.splitlines():
        m = _TIMESTAMP_LINE_RE.match(line)
        if m is not None:
            s_ms = _parse_time_to_ms(m.group("start"))
            e_ms = max(s_ms, _parse_time_to_ms(m.group("end")))
            spk = m.group("speaker")
            segments.append(
                AudioTranscriptSegment(
                    start_ms=s_ms,
                    end_ms=e_ms,
                    speaker=spk.strip() if spk else None,
                    text=m.group("text").strip(),
                )
            )

    # 4. Plain-text single utterance fallback for `gemini-transcribe-*`
    if not segments and stripped and not stripped.startswith("{"):
        segments.append(
            AudioTranscriptSegment(
                start_ms=0,
                end_ms=0,
                speaker=None,
                text=stripped,
                emotion=None,
            )
        )
    return tuple(segments)


class GeminiAdapter:
    """Production async adapter for Google Gemini 4-Organ Free-Tier matrix with multi-bucket waterfall."""

    def __init__(
        self,
        *,
        api_key: str,
        client: Any | None = None,
        fallback_models: Sequence[str] = (),
        openai_base_url: str = _DEFAULT_GEMINI_OPENAI_BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._client = client
        self._fallback_models: tuple[str, ...] = tuple(
            m.strip() for m in fallback_models if m and m.strip()
        )
        self._openai_base_url = openai_base_url.rstrip("/")
        self._transport = transport

    @property
    def provider_name(self) -> str:
        return "gemini"

    def _use_openai_bearer_mode(self) -> bool:
        """Route via `/v1beta/openai/chat/completions` with `Authorization: Bearer` for proxy-swapped tokens."""
        return (
            self._client is None
            and bool(self._api_key)
            and not self._api_key.startswith("AIza")
            and len(self._api_key) > 80
        )

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not self._api_key:
            raise AdapterPermanentError("Gemini API key is not configured")
        self._client = genai.Client(api_key=self._api_key)
        return self._client

    def _candidate_models(self, request: AdapterCallRequest) -> list[str]:
        fallbacks = request.fallback_models if request.fallback_models else self._fallback_models
        chain: list[str] = []
        for raw_model in (request.model, *fallbacks):
            cleaned = raw_model.strip()
            if cleaned and cleaned not in chain:
                chain.append(cleaned)
        return chain or [request.model]

    def _build_contents(self, request: AdapterCallRequest, *, model: str) -> Any:
        del model
        is_transcribe = _is_transcribe_request(request)
        prompt_text = _build_transcribe_user_prompt(request) if is_transcribe else request.prompt
        if request.media_bytes is not None and request.media_mime_type:
            media_part = types.Part.from_bytes(
                data=request.media_bytes,
                mime_type=request.media_mime_type,
            )
            return [media_part, prompt_text]
        return prompt_text

    def _build_config(
        self,
        request: AdapterCallRequest,
        *,
        model: str,
    ) -> types.GenerateContentConfig:
        is_modern = _is_modern_gemini_model(model)
        is_dedicated_transcribe = "transcribe" in model.lower()
        is_transcribe = _is_transcribe_request(request)

        kwargs: dict[str, Any] = {}
        # Physical Contract: NEVER send temperature / top_p / top_k or google_search tools on Gemini 3.5+/4/Helium!
        if not is_modern:
            kwargs["temperature"] = request.temperature
        elif not is_transcribe:
            kwargs["max_output_tokens"] = max(
                _MIN_MODERN_OUTPUT_TOKENS,
                int(request.max_output_tokens),
            )

        # Transcribe requests pack all instructions in user prompt and coerce output via _coerce_transcribe_schema_output
        if not is_transcribe and request.system_instruction and request.system_instruction.strip():
            kwargs["system_instruction"] = request.system_instruction

        if request.thinking_level is not None and not is_transcribe:
            resolved_level = _resolve_thinking_level_for_model(model, request.thinking_level)
            kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=resolved_level,
            )

        if is_dedicated_transcribe:
            vocab = _extract_custom_vocabulary(request)
            kwargs["audio_transcription_config"] = types.AudioTranscriptionConfig(
                custom_vocabulary=vocab or None,
                diarization=True,
                word_timestamp=True,
            )

        if not is_transcribe:
            if request.response_schema is not None:
                kwargs["response_mime_type"] = "application/json"
                kwargs["response_schema"] = request.response_schema
            elif request.json_schema is not None:
                kwargs["response_mime_type"] = "application/json"
                kwargs["response_json_schema"] = request.json_schema

        return types.GenerateContentConfig(**kwargs)

    @staticmethod
    def _has_non_wav_mp3_magic(raw: bytes) -> bool:
        if len(raw) >= 12 and raw[4:8] == b"ftyp":
            return True
        return raw.startswith((b"\x1a\x45\xdf\xa3", b"OggS", b"fLaC", b"#!AMR"))

    @classmethod
    def _decode_audio_to_16khz_mono_wav(cls, raw_audio: bytes, *, mime_label: str) -> bytes:
        mem_fd: int | None = None
        tmp_path: Path | None = None
        pass_fds: tuple[int, ...] = ()
        try:
            if hasattr(os, "memfd_create"):
                mem_fd = os.memfd_create("mw_asr_in")
                view = memoryview(raw_audio)
                written = 0
                while written < len(view):
                    written += os.write(mem_fd, view[written:])
                os.lseek(mem_fd, 0, os.SEEK_SET)
                input_arg = f"/dev/fd/{mem_fd}"
                pass_fds = (mem_fd,)
            else:
                shm_dir = Path("/dev/shm")  # noqa: S108
                stage_dir = str(shm_dir) if shm_dir.is_dir() else None
                with tempfile.NamedTemporaryFile(
                    prefix="mw_asr_",
                    dir=stage_dir,
                    delete=False,
                ) as tf:
                    tf.write(raw_audio)
                    tmp_path = Path(tf.name)
                input_arg = str(tmp_path)

            proc = subprocess.run(  # noqa: S603
                [  # noqa: S607
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-xerror",
                    "-i",
                    input_arg,
                    "-vn",
                    "-f",
                    "s16le",
                    "-acodec",
                    "pcm_s16le",
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    "pipe:1",
                ],
                capture_output=True,
                check=True,
                timeout=15.0,
                pass_fds=pass_fds,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise AdapterPermanentError(
                f"Failed to normalize audio '{mime_label}' to WAV for Gemini OpenAI endpoint"
            ) from exc
        finally:
            if mem_fd is not None:
                try:
                    os.close(mem_fd)
                except OSError:
                    pass
            if tmp_path is not None:
                try:
                    size = tmp_path.stat().st_size
                    if size > 0:
                        tmp_path.write_bytes(b"\x00" * size)
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

        raw_pcm = proc.stdout
        if not raw_pcm:
            raise AdapterPermanentError(
                f"Decoded 0 PCM samples while normalizing '{mime_label}' to 16kHz WAV"
            )
        wav_buf = io.BytesIO()
        with wave.open(wav_buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(raw_pcm)
        return wav_buf.getvalue()

    @classmethod
    def _normalize_openai_audio_request(cls, request: AdapterCallRequest) -> AdapterCallRequest:
        """Normalize non-WAV/MP3 audio containers (e.g. iOS `.m4a` `audio/mp4`) to 16kHz mono PCM WAV.

        Google's `/v1beta/openai/chat/completions` rejects `input_audio.format` values outside
        `[wav, mp3]` with HTTP 400 `INVALID_ARGUMENT`. Uses seekable RAM-backed input so large
        non-faststart `.m4a` files (`mdat` before `moov`) never truncate on non-seekable `pipe:0`.
        """
        if request.media_bytes is None or not request.media_mime_type:
            return request
        mime = request.media_mime_type.strip().lower()
        if not (
            mime.startswith("audio/") or (mime == "video/mp4" and request.task == "transcribe")
        ):
            return request
        raw_fmt = mime.split("/", 1)[1].split(";", 1)[0].removeprefix("x-").strip()
        if not cls._has_non_wav_mp3_magic(request.media_bytes):
            if raw_fmt in ("wav", "wave"):
                return (
                    request
                    if request.media_mime_type == "audio/wav"
                    else replace(request, media_mime_type="audio/wav")
                )
            if raw_fmt in ("mp3", "mpeg"):
                return (
                    request
                    if request.media_mime_type == "audio/mp3"
                    else replace(request, media_mime_type="audio/mp3")
                )
        wav_bytes = cls._decode_audio_to_16khz_mono_wav(
            request.media_bytes,
            mime_label=request.media_mime_type,
        )
        return replace(request, media_bytes=wav_bytes, media_mime_type="audio/wav")

    def _build_openai_body(
        self,
        request: AdapterCallRequest,
        *,
        model: str,
        stream: bool,
    ) -> dict[str, Any]:
        clean_model = model.removeprefix("models/").strip()
        is_modern = _is_modern_gemini_model(clean_model)
        is_dedicated_transcribe = "transcribe" in clean_model.lower()
        is_transcribe = _is_transcribe_request(request)

        messages: list[dict[str, Any]] = []
        if not is_transcribe and request.system_instruction and request.system_instruction.strip():
            messages.append({"role": "system", "content": request.system_instruction.strip()})

        prompt_text = _build_transcribe_user_prompt(request) if is_transcribe else request.prompt

        if request.media_bytes is not None and request.media_mime_type:
            mime = request.media_mime_type.strip().lower()
            b64 = base64.b64encode(request.media_bytes).decode("ascii")
            if mime.startswith("image/"):
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:{request.media_mime_type};base64,{b64}"
                                },
                            },
                            {"type": "text", "text": prompt_text},
                        ],
                    }
                )
            elif mime.startswith("audio/"):
                raw_sub = mime.split("/", 1)[1].split(";", 1)[0].removeprefix("x-").strip()
                audio_fmt = "mp3" if raw_sub in ("mp3", "mpeg") else "wav"
                parts: list[dict[str, Any]] = [
                    {
                        "type": "input_audio",
                        "input_audio": {"data": b64, "format": audio_fmt},
                    }
                ]
                if prompt_text:
                    parts.append({"type": "text", "text": prompt_text})
                messages.append({"role": "user", "content": parts})
            else:
                raise AdapterPermanentError(
                    f"Gemini OpenAI endpoint only supports image/* or audio/* media; got '{request.media_mime_type}'"
                )
        else:
            messages.append({"role": "user", "content": prompt_text})

        body: dict[str, Any] = {
            "model": clean_model,
            "messages": messages,
            "stream": stream,
        }
        if is_modern:
            if not is_transcribe:
                body["max_tokens"] = max(_MIN_MODERN_OUTPUT_TOKENS, int(request.max_output_tokens))
            if request.thinking_level is not None and not is_transcribe:
                resolved_level = _resolve_thinking_level_for_model(
                    clean_model, request.thinking_level
                )
                body["reasoning_effort"] = "low" if resolved_level == "minimal" else resolved_level
            elif is_transcribe and not is_dedicated_transcribe:
                body["reasoning_effort"] = "low"
        else:
            body["temperature"] = request.temperature

        if not is_transcribe:
            if request.response_schema is not None:
                raw_schema = request.response_schema.model_json_schema()
                schema_name = str(raw_schema.get("title") or request.response_schema.__name__)
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema_name,
                        "schema": raw_schema,
                        "strict": True,
                    },
                }
            elif request.json_schema is not None:
                raw_schema = request.json_schema
                schema_name = str(raw_schema.get("title") or request.task or "mindweave_output")
                if "schema" in raw_schema and isinstance(raw_schema.get("schema"), dict):
                    spec = dict(raw_schema)
                    spec.setdefault("name", schema_name)
                    spec.setdefault("strict", True)
                else:
                    spec = {"name": schema_name, "schema": raw_schema, "strict": True}
                body["response_format"] = {"type": "json_schema", "json_schema": spec}

        return body

    @staticmethod
    def _map_exception(exc: Exception) -> Exception:
        if isinstance(exc, AdapterTransientError | AdapterPermanentError):
            return exc
        if isinstance(exc, TimeoutError | httpx.TimeoutException | httpx.TransportError):
            return AdapterTransientError(f"Gemini transport/timeout failure: {type(exc).__name__}")
        if isinstance(exc, genai_errors.APIError):
            code = int(getattr(exc, "code", 0) or 0)
            msg = str(getattr(exc, "message", "") or "").upper()
            if (
                code in _TRANSIENT_STATUS_CODES
                or "RESOURCE_EXHAUSTED" in msg
                or "QUOTA" in msg
                or "UNAVAILABLE" in msg
            ):
                return AdapterTransientError(f"Gemini transient HTTP {code}")
            return AdapterPermanentError(f"Gemini non-retryable HTTP {code}")
        return AdapterTransientError(f"Gemini unexpected upstream failure: {type(exc).__name__}")

    async def _complete_via_openai_bearer(
        self,
        request: AdapterCallRequest,
        candidates: list[str],
    ) -> AdapterCallResponse:
        normalized_req = await asyncio.to_thread(self._normalize_openai_audio_request, request)
        url = f"{self._openai_base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        last_err: Exception | None = None

        for idx, candidate_model in enumerate(candidates):
            has_next = idx < len(candidates) - 1
            hop_timeout = _hop_timeout_seconds(
                normalized_req.timeout_seconds,
                model=candidate_model,
                has_next_hop=has_next,
            )
            body = self._build_openai_body(normalized_req, model=candidate_model, stream=False)
            try:
                async with httpx.AsyncClient(
                    timeout=hop_timeout,
                    transport=self._transport,
                ) as http_client:
                    resp = await http_client.post(url, headers=headers, json=body)
            except Exception as exc:
                mapped = self._map_exception(exc)
                if isinstance(mapped, AdapterTransientError) and has_next:
                    last_err = mapped
                    continue
                raise mapped from exc

            if resp.status_code in _TRANSIENT_STATUS_CODES or (
                resp.status_code == 404 and has_next
            ):
                transient = AdapterTransientError(
                    f"Gemini OpenAI transient HTTP {resp.status_code}"
                )
                if has_next:
                    last_err = transient
                    continue
                raise transient
            if resp.status_code >= 400:
                raise AdapterPermanentError(f"Gemini OpenAI non-retryable HTTP {resp.status_code}")

            try:
                data = resp.json()
                choices = data.get("choices") or []
                message = (choices[0].get("message") if choices else None) or {}
                raw_text = str(message.get("content") or "")
                usage = data.get("usage") or {}
                in_tokens = int(usage.get("prompt_tokens") or 0) or estimate_token_count(
                    normalized_req.prompt
                )
                out_tokens = int(usage.get("completion_tokens") or 0) or estimate_token_count(
                    raw_text
                )
                details = usage.get("completion_tokens_details") or {}
                thinking_tokens = int(details.get("reasoning_tokens") or 0)
            except Exception as exc:
                raise AdapterPermanentError("Gemini OpenAI malformed response envelope") from exc

            clean_chosen = candidate_model.removeprefix("models/").strip()
            is_transcribe = _is_transcribe_request(normalized_req)
            is_audio = bool(
                normalized_req.media_mime_type
                and normalized_req.media_mime_type.startswith("audio/")
            )
            segments = (
                _parse_transcript_segments(None, raw_text) if (is_audio or is_transcribe) else ()
            )
            final_text = (
                _coerce_transcribe_schema_output(raw_text, normalized_req.response_schema)
                if is_transcribe
                else raw_text
            )
            return AdapterCallResponse(
                text=final_text,
                model=clean_chosen,
                input_tokens=in_tokens,
                output_tokens=out_tokens,
                thinking_tokens=thinking_tokens,
                transcript_segments=segments,
            )

        raise last_err or AdapterTransientError("Gemini OpenAI waterfall exhausted")

    async def complete(self, request: AdapterCallRequest) -> AdapterCallResponse:
        candidates = self._candidate_models(request)
        if self._use_openai_bearer_mode():
            return await self._complete_via_openai_bearer(request, candidates)

        client = self._get_client()
        last_err: Exception | None = None
        response: Any = None
        chosen_model = candidates[0]

        for idx, candidate_model in enumerate(candidates):
            has_next = idx < len(candidates) - 1
            hop_timeout = _hop_timeout_seconds(
                request.timeout_seconds,
                model=candidate_model,
                has_next_hop=has_next,
            )
            contents = self._build_contents(request, model=candidate_model)
            config = self._build_config(request, model=candidate_model)
            try:
                response = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=candidate_model,
                        contents=contents,
                        config=config,
                    ),
                    timeout=hop_timeout,
                )
                chosen_model = candidate_model
                last_err = None
                break
            except Exception as exc:
                mapped = self._map_exception(exc)
                if isinstance(mapped, AdapterTransientError) and has_next:
                    last_err = mapped
                    continue
                raise mapped from exc

        if last_err is not None or response is None:
            raise last_err or AdapterTransientError("Gemini waterfall exhausted without response")

        raw_text = getattr(response, "text", None) or ""
        usage = getattr(response, "usage_metadata", None)
        in_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
        thinking_tokens = int(getattr(usage, "thoughts_token_count", 0) or 0)
        if in_tokens <= 0:
            in_tokens = estimate_token_count(request.prompt)
        if out_tokens <= 0 and raw_text:
            out_tokens = estimate_token_count(raw_text)

        is_transcribe = _is_transcribe_request(request)
        is_audio = bool(request.media_mime_type and request.media_mime_type.startswith("audio/"))
        segments = (
            _parse_transcript_segments(response, raw_text) if (is_audio or is_transcribe) else ()
        )
        final_text = (
            _coerce_transcribe_schema_output(raw_text, request.response_schema)
            if is_transcribe
            else raw_text
        )

        return AdapterCallResponse(
            text=final_text,
            model=chosen_model,
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            thinking_tokens=thinking_tokens,
            transcript_segments=segments,
        )

    async def _stream_via_openai_bearer(
        self,
        request: AdapterCallRequest,
        candidates: list[str],
    ) -> AsyncIterator[str]:
        normalized_req = await asyncio.to_thread(self._normalize_openai_audio_request, request)
        url = f"{self._openai_base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        for idx, candidate_model in enumerate(candidates):
            has_next = idx < len(candidates) - 1
            hop_timeout = _hop_timeout_seconds(
                normalized_req.timeout_seconds,
                model=candidate_model,
                has_next_hop=has_next,
            )
            body = self._build_openai_body(normalized_req, model=candidate_model, stream=True)
            yielded_any = False
            try:
                async with (
                    httpx.AsyncClient(
                        timeout=hop_timeout,
                        transport=self._transport,
                    ) as http_client,
                    http_client.stream("POST", url, headers=headers, json=body) as resp,
                ):
                    if resp.status_code in _TRANSIENT_STATUS_CODES or (
                        resp.status_code == 404 and has_next
                    ):
                        raise AdapterTransientError(
                            f"Gemini OpenAI stream transient HTTP {resp.status_code}"
                        )
                    if resp.status_code >= 400:
                        raise AdapterPermanentError(
                            f"Gemini OpenAI stream non-retryable HTTP {resp.status_code}"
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
                        piece = delta.get("content")
                        if piece:
                            yielded_any = True
                            yield str(piece)
                    return
            except Exception as exc:
                mapped = self._map_exception(exc)
                if not yielded_any and isinstance(mapped, AdapterTransientError) and has_next:
                    continue
                raise mapped from exc

    async def stream(self, request: AdapterCallRequest) -> AsyncIterator[str]:
        candidates = self._candidate_models(request)
        if self._use_openai_bearer_mode():
            async for piece in self._stream_via_openai_bearer(request, candidates):
                yield piece
            return

        client = self._get_client()

        for idx, candidate_model in enumerate(candidates):
            has_next = idx < len(candidates) - 1
            hop_timeout = _hop_timeout_seconds(
                request.timeout_seconds,
                model=candidate_model,
                has_next_hop=has_next,
            )
            contents = self._build_contents(request, model=candidate_model)
            config = self._build_config(request, model=candidate_model)
            yielded_any = False
            try:
                stream_resp = await asyncio.wait_for(
                    client.aio.models.generate_content_stream(
                        model=candidate_model,
                        contents=contents,
                        config=config,
                    ),
                    timeout=hop_timeout,
                )
                async for chunk in stream_resp:
                    sdk_piece = getattr(chunk, "text", None)
                    if sdk_piece:
                        yielded_any = True
                        yield str(sdk_piece)
                return
            except Exception as exc:
                mapped = self._map_exception(exc)
                if not yielded_any and isinstance(mapped, AdapterTransientError) and has_next:
                    continue
                raise mapped from exc
