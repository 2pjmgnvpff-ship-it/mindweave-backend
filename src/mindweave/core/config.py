"""Application settings with production compliance guardrails."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DEFAULT_DEV_KEK_HEX = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
DEFAULT_DEV_JWT_SECRET = "mindweave-dev-jwt-secret-change-in-production-32bytes!"  # noqa: S105
DEFAULT_APPLE_AUDIENCES: tuple[str, ...] = ("app.mindweave.ios",)


def _parse_str_list(raw: Any) -> list[str]:
    if isinstance(raw, list | tuple | set):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            parsed = json.loads(text)
            if not isinstance(parsed, list):
                raise ValueError("Expected a JSON list of strings")
            return [str(item).strip() for item in parsed if str(item).strip()]
        return [part.strip() for part in text.split(",") if part.strip()]
    raise ValueError("Expected a list of strings or comma/JSON-encoded string")


def _parse_str_dict(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return {str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip()}
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("Expected a JSON object mapping strings to strings")
        return {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(k).strip()}
    raise ValueError("Expected a dict or JSON object string")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MINDWEAVE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Literal["dev", "test", "staging", "prod", "prod_cn"] = "dev"
    service_name: str = "mindweave-backend"
    api_prefix: str = "/v1"
    debug: bool = False
    embed_worker_in_api: bool = False

    # PostgreSQL connections:
    # - app_database_url MUST connect as a NOBYPASSRLS role (enforces RLS!)
    # - system_database_url connects as BYPASSRLS role ONLY for auth bootstrap & cron scan
    # - migration_database_url connects as DDL table owner for Alembic
    app_database_url: str = (
        "postgresql+asyncpg://mindweave_app:mindweave_app@127.0.0.1:55432/mindweave"
    )
    system_database_url: str = (
        "postgresql+asyncpg://mindweave_system:mindweave_system@127.0.0.1:55432/mindweave"
    )
    migration_database_url: str = (
        "postgresql+asyncpg://mindweave_owner:mindweave_owner@127.0.0.1:55432/mindweave"
    )

    # Cryptography & Auth
    kek_id: str = "kek-local-v1"
    kek_hex: str = Field(default=DEFAULT_DEV_KEK_HEX, min_length=64, max_length=64, repr=False)
    kek_keyring: Annotated[dict[str, str], NoDecode] = Field(default_factory=dict, repr=False)
    dek_cache_ttl_seconds: int = 300
    dek_cache_max_entries: int = 2048

    jwt_secret: str = Field(default=DEFAULT_DEV_JWT_SECRET, min_length=32, repr=False)
    jwt_issuer: str = "mindweave"
    access_token_ttl_seconds: int = 900  # 15 min
    reauth_token_ttl_seconds: int = 300  # 5 min step-up token for export / account deletion
    refresh_token_ttl_days: int = 30
    otp_ttl_seconds: int = 600  # 10 min
    otp_max_attempts: int = 5
    apple_allowed_audiences: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_APPLE_AUDIENCES)
    )
    allow_dev_mock_apple_auth: bool = False
    expose_dev_otp_in_response: bool = False

    # SMTP Email OTP Delivery (MW-007)
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_user: str = ""
    smtp_password: str = Field(default="", repr=False)
    smtp_from: str = "noreply@mindweave.app"
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    smtp_timeout_seconds: float = Field(default=10.0, gt=0.0)

    # Storage (Local Encrypted Blob Store OR S3/OSS/R2-compatible Encrypted Blob Store)
    blob_storage_backend: Literal["local", "s3"] = Field(
        default="local",
        validation_alias=AliasChoices(
            "blob_storage_backend",
            "storage_backend",
            "MINDWEAVE_BLOB_STORAGE_BACKEND",
            "MINDWEAVE_STORAGE_BACKEND",
        ),
    )
    allow_local_blob_storage_in_prod: bool = False
    blob_storage_dir: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parents[3] / ".data" / "blobs"
    )
    s3_bucket: str = ""
    s3_endpoint_url: str = Field(
        default="",
        validation_alias=AliasChoices(
            "s3_endpoint_url",
            "s3_endpoint",
            "MINDWEAVE_S3_ENDPOINT_URL",
            "MINDWEAVE_S3_ENDPOINT",
        ),
    )
    s3_region: str = "us-east-1"
    s3_access_key_id: str = ""
    s3_secret_access_key: str = Field(default="", repr=False)
    s3_session_token: str = Field(default="", repr=False)
    s3_key_prefix: str = "mindweave"
    s3_addressing_style: Literal["auto", "virtual", "path"] = "auto"
    ephemeral_screenshot_by_default: bool = True
    max_audio_bytes: int = 10 * 1024 * 1024  # 10 MB
    max_audio_duration_sec: int = 120
    max_image_bytes: int = 10 * 1024 * 1024  # 10 MB

    # Push Notification Providers (APNs HTTP/2 & Web Push VAPID)
    apns_key_id: str = ""
    apns_team_id: str = ""
    apns_bundle_id: str = "app.mindweave.ios"
    apns_private_key_pem: str = Field(default="", repr=False)
    apns_use_sandbox: bool = True
    web_push_vapid_public_key: str = ""
    web_push_vapid_private_key: str = Field(default="", repr=False)
    web_push_vapid_subject: str = "mailto:ops@mindweave.app"

    # AI Model Gateway (2026 4-Organ Matrix + 3-Bucket Waterfall + Self-Hosted LoRA)
    ai_primary_provider: Literal[
        "fake", "gemini", "dashscope", "ark", "deepseek", "lora", "lora_extract"
    ] = "fake"
    ai_fallback_provider: Literal[
        "none", "fake", "gemini", "dashscope", "ark", "deepseek", "lora", "lora_extract"
    ] = "none"
    gemini_api_key: str = ""
    gemini_model_fast: str = "gemini-3.5-flash-lite"
    gemini_model_chat: str = "gemini-3-flash-preview"
    gemini_extract_model: str = "gemini-3-flash-preview"
    gemini_fallback_models: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    )
    gemini_decision_model: str = "gemini-decision-2"
    gemini_transcribe_model: str = "gemini-3-flash-preview"
    gemini_vision_model: str = "gemini-3-flash-preview"
    gemini_max_thinking_level: Literal["auto", "minimal", "low", "medium", "high"] = "low"
    gemini_paid_tier_acknowledged: bool = False

    dashscope_api_key: str = ""
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    dashscope_extract_model: str = "qwen-plus"
    dashscope_vision_model: str = "qwen-vl-max"
    dashscope_asr_model: str = "qwen3-asr-flash"

    ark_api_key: str = ""
    ark_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    ark_chat_model: str = "doubao-1-5-pro-32k"

    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    deepseek_chat_model: str = "deepseek-chat"  # deepseek-reasoner/R1 is explicitly forbidden

    lora_base_url: str = ""
    lora_extract_base_url: str = ""
    lora_api_key: str = ""
    lora_cupid_model: str = "mw-cupid-dpo-lora"
    lora_extract_model: str = "mw-extract-safety-lora-v2"

    ai_timeout_seconds: float = 18.0
    safety_timeout_seconds: float = 5.0
    prompts_dir: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parents[3] / "prompts"
    )

    # Domain policies & quotas
    gate_confidence_threshold: float = 0.80
    undo_window_seconds: int = 5
    venting_hold_expiry_hours: int = 72
    soft_delete_retention_days: int = 30
    export_download_ttl_hours: int = 24
    daily_chat_quota: int = 100
    daily_voice_minutes_quota: int = 60
    late_night_start_hour: int = 0
    late_night_end_hour: int = 5
    late_night_continuous_minutes: int = 45
    default_timezone: str = "Asia/Shanghai"

    # Reverse-proxy client IP trust (Cloud Run GFE / ALB / Nginx)
    trust_proxy_headers: bool = False
    trusted_proxy_hops: int = Field(default=1, ge=1, le=10)

    # CORS
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "http://127.0.0.1:8790",
            "http://localhost:8790",
            "mindweave://app",
        ]
    )
    cors_allow_credentials: bool = True

    @property
    def storage_backend(self) -> Literal["local", "s3"]:
        return self.blob_storage_backend

    @field_validator(
        "apple_allowed_audiences",
        "gemini_fallback_models",
        "cors_origins",
        mode="before",
    )
    @classmethod
    def _normalize_str_lists(cls, value: Any) -> list[str]:
        return _parse_str_list(value)

    @field_validator("kek_keyring", mode="before")
    @classmethod
    def _normalize_kek_keyring(cls, value: Any) -> dict[str, str]:
        return _parse_str_dict(value)

    @model_validator(mode="after")
    def _validate_production_guardrails(self) -> Settings:
        if "apns_use_sandbox" not in self.model_fields_set:
            self.apns_use_sandbox = self.environment not in ("prod", "prod_cn")
        if "trust_proxy_headers" not in self.model_fields_set:
            self.trust_proxy_headers = self.environment in ("staging", "prod", "prod_cn")

        if (
            "reasoner" in self.deepseek_chat_model.lower()
            or "-r1" in self.deepseek_chat_model.lower()
        ):
            raise ValueError(
                "ADR-001 forbids reasoning models (DeepSeek-R1/reasoner) due to first-token latency"
            )

        if self.blob_storage_backend == "s3":
            if not self.s3_bucket.strip() or not self.s3_endpoint_url.strip():
                raise ValueError(
                    "blob_storage_backend='s3' requires non-empty s3_bucket and s3_endpoint_url"
                )
            if not self.s3_access_key_id.strip() or not self.s3_secret_access_key.strip():
                raise ValueError(
                    "blob_storage_backend='s3' requires s3_access_key_id and s3_secret_access_key"
                )

        has_wildcard_cors = any(origin.strip() == "*" for origin in self.cors_origins)
        is_deployed = self.environment in ("staging", "prod", "prod_cn")

        if is_deployed and (self.allow_dev_mock_apple_auth or self.expose_dev_otp_in_response):
            raise ValueError(
                "Dev auth shortcuts (allow_dev_mock_apple_auth / expose_dev_otp_in_response) "
                "must be disabled in staging, prod, and prod_cn"
            )
        if has_wildcard_cors and is_deployed:
            raise ValueError("Wildcard CORS origin '*' is forbidden in staging, prod, and prod_cn")
        if has_wildcard_cors and self.cors_allow_credentials:
            raise ValueError(
                "Wildcard CORS origin '*' cannot be combined with allow_credentials=True"
            )

        if self.environment == "prod_cn":
            if self.ai_primary_provider == "gemini" or self.ai_fallback_provider == "gemini":
                raise ValueError(
                    "Compliance Gate M6: Gemini provider is strictly forbidden in prod_cn; "
                    "switch to a domestic filed model (dashscope / ark / deepseek / lora)."
                )
        if is_deployed:
            if (
                self.ai_primary_provider == "gemini" or self.ai_fallback_provider == "gemini"
            ) and not self.gemini_paid_tier_acknowledged:
                raise ValueError(
                    f"Compliance Gate: Gemini provider in {self.environment} requires "
                    "MINDWEAVE_GEMINI_PAID_TIER_ACKNOWLEDGED=true (zero-training paid tier SLA)."
                )
            if self.ai_primary_provider == "fake" or self.ai_fallback_provider == "fake":
                raise ValueError(f"{self.environment} must not use fake AI provider")
            has_hybrid_lora_extract = bool(
                self.lora_extract_base_url.strip()
                and self.ai_fallback_provider not in ("none", "lora", "lora_extract")
            )
            if (
                self.ai_primary_provider == "lora" or self.ai_fallback_provider == "lora"
            ) and not self.lora_base_url.strip():
                if not (
                    self.ai_primary_provider == "lora"
                    and self.ai_fallback_provider != "lora"
                    and has_hybrid_lora_extract
                ):
                    raise ValueError(
                        f"Compliance Gate M6: lora provider requires a non-empty lora_base_url in {self.environment}"
                    )
            if (
                self.ai_primary_provider == "lora_extract"
                or self.ai_fallback_provider == "lora_extract"
            ) and not self.lora_extract_base_url.strip():
                raise ValueError(
                    f"Compliance Gate M6: lora_extract provider requires a non-empty lora_extract_base_url in {self.environment}"
                )
            if self.kek_hex == DEFAULT_DEV_KEK_HEX:
                raise ValueError(f"{self.environment} must not use DEFAULT_DEV_KEK_HEX")
            if self.jwt_secret == DEFAULT_DEV_JWT_SECRET:
                raise ValueError(f"{self.environment} must not use DEFAULT_DEV_JWT_SECRET")
            if not self.apple_allowed_audiences:
                raise ValueError(
                    f"{self.environment} requires non-empty apple_allowed_audiences for Apple Sign-In"
                )
            if (
                self.environment in ("prod", "prod_cn")
                and self.blob_storage_backend == "local"
                and not self.allow_local_blob_storage_in_prod
            ):
                raise ValueError(
                    f"{self.environment} forbids ephemeral local blob_storage_backend='local' "
                    "(multi-instance containers lose local blobs on redeploy/scale). Configure "
                    "MINDWEAVE_BLOB_STORAGE_BACKEND=s3 (S3/OSS/R2) or explicitly opt into "
                    "MINDWEAVE_ALLOW_LOCAL_BLOB_STORAGE_IN_PROD=true on a single-node persistent volume."
                )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
