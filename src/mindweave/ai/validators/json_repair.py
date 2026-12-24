"""Structured JSON extraction, local `json-repair` recovery, and 1-shot schema repair prompt builder."""

from __future__ import annotations

import json
import re
from typing import Any

import pydantic_core
from json_repair import loads as repair_json_loads
from pydantic import BaseModel, ValidationError

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_LEADING_FENCE_RE = re.compile(r"^```(?:json)?\s*", re.IGNORECASE)
_TRAILING_FENCE_RE = re.compile(r"\s*```$")
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


class StructuredOutputValidationError(ValueError):
    """Raised when provider JSON output cannot be parsed or fails Pydantic validation."""


def repair_json_object(raw_text: str) -> dict[str, Any] | None:
    """Parse or locally repair a JSON object via Rust `pydantic_core` fast path + `json-repair` fallback."""
    text = (raw_text or "").strip()
    if not text:
        return None

    fence_match = _CODE_FENCE_RE.search(text)
    if fence_match is not None:
        candidate = fence_match.group(1).strip()
    else:
        stripped = _LEADING_FENCE_RE.sub("", text)
        stripped = _TRAILING_FENCE_RE.sub("", stripped).strip()
        candidate = stripped

    start = candidate.find("{")
    if start == -1:
        return None
    end = candidate.rfind("}")
    sliced = candidate[start : end + 1] if end > start else candidate[start:]
    cleaned = _TRAILING_COMMA_RE.sub(r"\1", sliced)

    try:
        fast_obj = pydantic_core.from_json(cleaned)
        if isinstance(fast_obj, dict):
            return fast_obj
    except ValueError:
        pass

    # Local <1ms malformed JSON recovery (unescaped Chinese inner quotes, trailing commas, truncated brackets)
    try:
        repaired = repair_json_loads(candidate[start:])
        if isinstance(repaired, dict) and repaired:
            return repaired
    except Exception:  # noqa: S110
        pass

    try:
        partial_obj = pydantic_core.from_json(candidate[start:], allow_partial="trailing-strings")
        if isinstance(partial_obj, dict):
            return partial_obj
    except ValueError:
        return None
    return None


def extract_json_object(raw_text: str) -> str:
    """Extract a JSON object payload from raw LLM text (stripping code fences & repairing malformed quotes)."""
    text = (raw_text or "").strip()
    if not text:
        raise StructuredOutputValidationError("Empty structured output from provider")

    fence_match = _CODE_FENCE_RE.search(text)
    if fence_match is not None:
        text = fence_match.group(1).strip()

    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]

    text = _TRAILING_COMMA_RE.sub(r"\1", text)
    try:
        parsed = pydantic_core.from_json(text)
        if isinstance(parsed, dict):
            return text
    except ValueError:
        repaired = repair_json_object(raw_text)
        if repaired is not None:
            return json.dumps(repaired, ensure_ascii=False)
    return text


def parse_and_validate_json[ModelT: BaseModel](raw_text: str, schema_cls: type[ModelT]) -> ModelT:
    """Parse raw JSON string (with Rust `pydantic_core` + `json-repair` fallback) and validate against `schema_cls`."""
    extracted = extract_json_object(raw_text)
    parsed: Any = None
    try:
        parsed = pydantic_core.from_json(extracted)
    except ValueError:
        parsed = repair_json_object(raw_text)
        if parsed is None:
            raise StructuredOutputValidationError(
                "Invalid JSON syntax: unable to parse or repair JSON object"
            ) from None

    if not isinstance(parsed, dict):
        raise StructuredOutputValidationError(
            "Invalid JSON syntax: root value must be a JSON object"
        )

    try:
        return schema_cls.model_validate(parsed)
    except ValidationError as exc:
        sanitized = [
            {
                "loc": [str(p) for p in err.get("loc", ())],
                "msg": str(err.get("msg", "invalid")),
                "type": str(err.get("type", "value_error")),
            }
            for err in exc.errors()
        ]
        raise StructuredOutputValidationError(
            f"Schema validation failed for {schema_cls.__name__}: {json.dumps(sanitized, ensure_ascii=False)}"
        ) from exc


def build_json_repair_prompt(
    *,
    broken_output: str,
    schema_cls: type[BaseModel],
    validation_error: Exception,
) -> str:
    """Build a 1-shot JSON repair prompt instructing the model to emit strictly valid JSON."""
    schema_json = json.dumps(schema_cls.model_json_schema(), ensure_ascii=False)
    return (
        "你上一次返回的 JSON 无法通过 Schema 校验。请仅输出修复后的合法 JSON 对象，"
        "严禁包含 Markdown 代码块或任何解释文字。\n"
        f"<validation_error>{validation_error}</validation_error>\n"
        f"<target_json_schema>{schema_json}</target_json_schema>\n"
        f"<previous_invalid_output>{broken_output}</previous_invalid_output>"
    )
