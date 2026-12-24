"""TC260 `GB 45438-2025` Appendix E AIGC Provenance Envelope, Validator, HTTP Headers, and C2PA Hook.

Clean-room port of `bde-labs/aigc-label-check` (`MIT`) enforcing mandatory national standard
`GB 45438-2025` (《网络安全技术 人工智能生成合成内容标识方法》) Appendix E implicit metadata rules:
- Top-level `"AIGC"` object containing the exact 7 string fields:
  `Label`, `ContentProducer`, `ProduceID`, `ReservedCode1`, `ContentPropagator`, `PropagateID`, `ReservedCode2`.
- Every value MUST be a Python `str` consisting strictly of printable non-space ASCII `0x21..0x7E`
  (excluding JSON-unsafe `"` `0x22` and `\\` `0x5C`; ZERO spaces `0x20`, ZERO Chinese characters).
- Never mutates user-uploaded documentary evidence bytes (preserving original SHA-256 digests).

Shared foundation module: zero imports from `mindweave.modules`, `mindweave.ai`, or `mindweave.workers`.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from collections.abc import Mapping
from typing import Any, Literal

GB45438_STANDARD_ID = "GB45438-2025"
GB45438_REQUIRED_KEYS: tuple[str, ...] = (
    "Label",
    "ContentProducer",
    "ProduceID",
    "ReservedCode1",
    "ContentPropagator",
    "PropagateID",
    "ReservedCode2",
)
GB45438_VALID_LABELS: frozenset[str] = frozenset({"1", "2", "3"})
CONTENT_USAGE_NO_TRAIN = "train-ai=n, ai-use=n"

_NON_SAFE_ASCII_RE = re.compile(r"[^\x21\x23-\x5b\x5d-\x7e]+")


def _sanitize_gb45438_ascii_token(raw: str, *, fallback_prefix: str) -> str:
    """Coerce arbitrary string input into non-empty printable ASCII `0x21..0x7E` (no `\"`, `\\`, or space)."""
    cleaned = _NON_SAFE_ASCII_RE.sub("-", raw.strip()).strip("-")
    if cleaned:
        return cleaned[:128]
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"{fallback_prefix}-{digest}"


def _is_strict_gb45438_ascii(value: str) -> bool:
    """Return True iff `value` is non-empty and every character is printable ASCII `0x21..0x7E` (no `\"` or `\\`)."""
    if not value:
        return False
    return all(0x21 <= ord(ch) <= 0x7E and ch not in ('"', "\\") for ch in value)


def build_gb45438_aigc_envelope(
    *,
    content_id: str,
    label: Literal["1", "2", "3"] = "1",
    provider_code: str = "MindWeave-CN",
    propagator_code: str | None = None,
    content_sha256: str | None = None,
    reserved_code_1: str | None = None,
    reserved_code_2: str | None = None,
) -> dict[str, str]:
    """Build strict 7-field `GB 45438-2025` Appendix E implicit AIGC metadata dictionary."""
    if label not in GB45438_VALID_LABELS:
        raise ValueError(f"GB 45438-2025 Label must be '1', '2', or '3', got {label!r}")

    safe_producer = _sanitize_gb45438_ascii_token(provider_code, fallback_prefix="MindWeave-CN")
    safe_propagator = _sanitize_gb45438_ascii_token(
        propagator_code if propagator_code is not None else safe_producer,
        fallback_prefix=safe_producer,
    )
    safe_produce_id = _sanitize_gb45438_ascii_token(content_id, fallback_prefix="mw-cid")

    raw_res1 = (
        reserved_code_1
        or content_sha256
        or hashlib.sha256(f"{safe_producer}:{safe_produce_id}".encode("ascii")).hexdigest()[:32]
    )
    safe_res1 = _sanitize_gb45438_ascii_token(raw_res1, fallback_prefix="sha256")
    safe_res2 = _sanitize_gb45438_ascii_token(
        reserved_code_2 or GB45438_STANDARD_ID,
        fallback_prefix=GB45438_STANDARD_ID,
    )

    return {
        "Label": label,
        "ContentProducer": safe_producer,
        "ProduceID": safe_produce_id,
        "ReservedCode1": safe_res1,
        "ContentPropagator": safe_propagator,
        "PropagateID": safe_produce_id,
        "ReservedCode2": safe_res2,
    }


def validate_gb45438_aigc_label(aigc_obj: Mapping[str, Any]) -> list[str]:
    """Validate a `GB 45438-2025` Appendix E 7-field dictionary (or `{\"AIGC\": {...}}` wrapper).

    Returns `[]` when 100% compliant, or a list of human-readable violation messages.
    """
    if not isinstance(aigc_obj, Mapping):
        return ["AIGC metadata payload must be a mapping"]

    target: Mapping[str, Any] = aigc_obj
    if "AIGC" in aigc_obj and "Label" not in aigc_obj:
        inner = aigc_obj.get("AIGC")
        if not isinstance(inner, Mapping):
            return ["Top-level 'AIGC' field must be a JSON object mapping"]
        target = inner

    errors: list[str] = []
    for key in GB45438_REQUIRED_KEYS:
        if key not in target:
            errors.append(f"Missing mandatory GB 45438-2025 Appendix E key: '{key}'")

    extra_keys = [k for k in target if k not in GB45438_REQUIRED_KEYS]
    if extra_keys:
        errors.append(f"Unexpected non-Appendix-E keys present: {extra_keys}")

    for key in GB45438_REQUIRED_KEYS:
        if key not in target:
            continue
        val = target[key]
        if not isinstance(val, str):
            errors.append(f"Field '{key}' must be str, got {type(val).__name__}")
            continue
        if not _is_strict_gb45438_ascii(val):
            errors.append(
                f"Field '{key}' must consist strictly of non-empty printable ASCII 0x21..0x7E "
                "(no spaces, quotes, backslashes, or non-ASCII characters)"
            )
        elif key == "Label" and val not in GB45438_VALID_LABELS:
            errors.append("Field 'Label' must be one of {'1', '2', '3'}")

    return errors


def build_aigc_http_headers(
    *,
    content_id: str,
    model_id: str = "mindweave-cupid",
    label: Literal["1", "2", "3"] = "1",
    provider_code: str = "MindWeave-CN",
) -> dict[str, str]:
    """Construct `X-MindWeave-AIGC-Label`, IETF `AI-Disclosure`, and `Content-Usage` HTTP headers."""
    envelope = build_gb45438_aigc_envelope(
        content_id=content_id,
        label=label,
        provider_code=provider_code,
    )
    safe_model = _sanitize_gb45438_ascii_token(model_id, fallback_prefix="mindweave-cupid")
    compact_json = json.dumps({"AIGC": envelope}, ensure_ascii=True, separators=(",", ":"))
    return {
        "X-MindWeave-AIGC-Label": f"{GB45438_STANDARD_ID};label={envelope['Label']};id={envelope['ProduceID']};meta={compact_json}",
        "AI-Disclosure": (
            f'mode=machine-generated; model="{safe_model}"; '
            f'provider="{envelope["ContentProducer"]}"; standard="{GB45438_STANDARD_ID}"'
        ),
        "Content-Usage": CONTENT_USAGE_NO_TRAIN,
    }


def sign_c2pa_manifest_if_available(
    media_bytes: bytes,
    *,
    mime_type: str,
    content_id: str,
    provider_code: str = "MindWeave-CN",
    cert_pem: bytes | None = None,
    private_key_pem: bytes | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Optionally attach C2PA + `cn.gb45438.aigc` manifest to synthetic media when `c2pa` is installed.

    Gracefully probes `importlib.util.find_spec("c2pa")` so base Cloud Run deployments without the
    optional `[provenance]` extra incur 0 extra wheel bytes and never fail.
    """
    content_sha = hashlib.sha256(media_bytes).hexdigest()
    envelope = build_gb45438_aigc_envelope(
        content_id=content_id,
        provider_code=provider_code,
        content_sha256=content_sha,
    )
    c2pa_spec = importlib.util.find_spec("c2pa")
    c2pa_available = c2pa_spec is not None

    if not c2pa_available or cert_pem is None or private_key_pem is None:
        reason = (
            "c2pa_not_installed" if not c2pa_available else "signing_credentials_not_configured"
        )
        return media_bytes, {
            "signed": False,
            "c2paAvailable": c2pa_available,
            "mimeType": mime_type,
            "reason": reason,
            "AIGC": envelope,
        }

    # Dynamic hook when both `c2pa-python` and X.509 credentials are provisioned
    try:
        import io as _io

        import c2pa

        manifest_def = {
            "claim_generator": f"{envelope['ContentProducer']}/1.0",
            "format": mime_type,
            "title": envelope["ProduceID"],
            "assertions": [
                {
                    "label": "c2pa.actions",
                    "data": {
                        "actions": [
                            {
                                "action": "c2pa.created",
                                "digitalSourceType": (
                                    "http://cv.iptc.org/newscodes/digitalsourcetype/"
                                    "trainedAlgorithmicMedia"
                                ),
                            }
                        ]
                    },
                },
                {
                    "label": "cn.gb45438.aigc",
                    "data": {"AIGC": envelope},
                },
            ],
        }
        src_stream = _io.BytesIO(media_bytes)
        dst_stream = _io.BytesIO()
        signer_info = c2pa.C2paSignerInfo(
            alg=b"es256",
            sign_cert=cert_pem,
            private_key=private_key_pem,
            ta_url=b"",
        )
        with c2pa.Signer.from_info(signer_info) as signer, c2pa.Builder(manifest_def) as builder:
            builder.sign(signer, mime_type, src_stream, dst_stream)
        return dst_stream.getvalue(), {
            "signed": True,
            "c2paAvailable": True,
            "mimeType": mime_type,
            "reason": "ok",
            "AIGC": envelope,
        }
    except Exception as exc:
        return media_bytes, {
            "signed": False,
            "c2paAvailable": True,
            "mimeType": mime_type,
            "reason": f"c2pa_signing_skipped:{type(exc).__name__}",
            "AIGC": envelope,
        }
