"""Internal adapter protocol and error types for AI Model Gateway providers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from mindweave.ai.schemas.radar import AudioTranscriptSegment

ThinkingLevel = Literal["minimal", "low", "medium", "high"]


class AdapterError(Exception):
    """Base error raised by an AI provider adapter (zero user PII allowed in messages)."""


class AdapterTransientError(AdapterError):
    """Retryable upstream error (rate limit 429, 5xx, network transport, or timeout)."""


class AdapterPermanentError(AdapterError):
    """Non-retryable upstream error (invalid API key, forbidden model, bad request)."""


@dataclass(frozen=True, slots=True)
class AdapterCallRequest:
    """Normalized outbound model invocation request (all text already hard-PII masked)."""

    task: str
    model: str
    prompt: str
    temperature: float = 0.2
    timeout_seconds: float = 18.0
    response_schema: type[BaseModel] | None = None
    media_bytes: bytes | None = None
    media_mime_type: str | None = None
    structured_context: dict[str, Any] | None = None
    system_instruction: str | None = None
    thinking_level: ThinkingLevel | None = None
    max_output_tokens: int = 16384
    fallback_models: tuple[str, ...] = ()
    custom_vocabulary: tuple[str, ...] = ()
    json_schema: dict[str, Any] | None = None
    messages: tuple[dict[str, Any], ...] = ()
    tools: tuple[dict[str, Any], ...] = ()
    raw_atem_passthrough: bool = False
    chat_template_kwargs: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class AdapterCallResponse:
    """Raw text/JSON output, token usage, and optional ASR segments returned by a provider adapter."""

    text: str
    model: str
    input_tokens: int
    output_tokens: int
    thinking_tokens: int = 0
    transcript_segments: tuple[AudioTranscriptSegment, ...] = ()
    tool_calls: tuple[dict[str, Any], ...] = ()


class ProviderAdapter(Protocol):
    """Uniform async provider adapter contract."""

    @property
    def provider_name(self) -> str: ...

    async def complete(self, request: AdapterCallRequest) -> AdapterCallResponse: ...

    def stream(self, request: AdapterCallRequest) -> AsyncIterator[str]: ...
