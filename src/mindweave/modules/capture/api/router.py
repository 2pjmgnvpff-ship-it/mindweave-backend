"""FastAPI router for Multimodal Capture, V10 `/voice/ingest`, SSE Events, and 5s Undo."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from sse_starlette.sse import EventSourceResponse
from starlette.datastructures import FormData, UploadFile

from mindweave.ai.schemas.contracts import ExtractRecordOutput, ScreenshotParseOutput
from mindweave.core.dependencies import (
    AppContainer,
    enforce_route_rate_limit,
    extract_client_ip,
    get_container,
    get_current_user_scope,
    parse_uuid_param,
    require_ai_processing_consent,
    require_idempotency_key,
)
from mindweave.core.errors import ValidationFailedError
from mindweave.modules.capture.application.dto import (
    CaptureCreateJsonRequest,
    CaptureResponse,
    CaptureUndoResponse,
    VoiceIngestResponse,
)
from mindweave.modules.capture.application.service import (
    CaptureIngestCommand,
    CapturePipelineService,
    decode_optional_base64,
)
from mindweave.modules.capture.domain.edge_certainty_gate import EdgeInferenceTelemetry
from mindweave.modules.memory.api.media_http import (
    MULTIPART_FORM_OVERHEAD_BYTES,
    check_content_length_bounded,
    read_request_body_bounded,
    read_upload_bounded,
)
from mindweave.shared.enums import CaptureSource, RouteMode
from mindweave.shared.scopes import UserScope

router = APIRouter(tags=["capture"])


def _parse_optional_edge_model[EdgeModelT: BaseModel](
    raw: object,
    *,
    schema_cls: type[EdgeModelT],
    field_name: str,
) -> EdgeModelT | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise ValidationFailedError(f"Invalid {field_name} JSON payload") from exc
    elif isinstance(raw, dict):
        parsed = raw
    else:
        raise ValidationFailedError(f"Invalid {field_name} payload")
    try:
        return schema_cls.model_validate(parsed)
    except ValidationError as exc:
        raise ValidationFailedError(f"Invalid {field_name} schema payload") from exc


def _reject_null_bytes_in_form(form: FormData) -> None:
    for key, value in form.multi_items():
        if "\x00" in key:
            raise ValidationFailedError("Null bytes are not permitted in form fields")
        if isinstance(value, str):
            if "\x00" in value:
                raise ValidationFailedError("Null bytes are not permitted in form fields")
        elif isinstance(value, UploadFile) and value.filename and "\x00" in value.filename:
            raise ValidationFailedError("Null bytes are not permitted in form fields")


def _parse_optional_bool(raw: object) -> bool | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("", "null", "none", "undefined"):
        return None
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ValidationFailedError(f"Invalid boolean flag value: {raw!r}")


def _parse_optional_uuid_form(raw: object, *, field_name: str) -> UUID | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() in ("null", "none", "undefined"):
        return None
    return parse_uuid_param(s, field_name=field_name)


def _parse_route_mode(raw: object, *, default: RouteMode = RouteMode.GLOBAL) -> RouteMode:
    if raw is None:
        return default
    s = str(raw).strip()
    if not s:
        return default
    try:
        return RouteMode(s)
    except ValueError as exc:
        raise ValidationFailedError(f"Unsupported routeMode: {s!r}") from exc


def _parse_capture_source(raw: object, *, fallback: CaptureSource) -> CaptureSource:
    if raw is None:
        return fallback
    s = str(raw).strip()
    if not s:
        return fallback
    try:
        return CaptureSource(s)
    except ValueError as exc:
        raise ValidationFailedError(f"Unsupported capture source: {s!r}") from exc


def _extract_prefer_async_query(request: Request) -> bool | None:
    raw = request.query_params.get("prefer_async")
    if raw is None:
        raw = request.query_params.get("preferAsync")
    return _parse_optional_bool(raw)


async def _parse_capture_ingest_request(
    request: Request,
    *,
    scope: UserScope,
    idem_key: str | None,
    sync_query: bool | None,
    prefer_async_query: bool | None,
    max_audio_bytes: int,
    max_image_bytes: int,
    default_voice_endpoint: bool = False,
) -> CaptureIngestCommand:
    content_type = request.headers.get("content-type", "").lower()
    if content_type.startswith("multipart/form-data") or content_type.startswith(
        "application/x-www-form-urlencoded"
    ):
        check_content_length_bounded(
            request,
            max_bytes=max_audio_bytes + max_image_bytes + MULTIPART_FORM_OVERHEAD_BYTES,
            label="Capture multipart payload",
        )
        form = await request.form()
        _reject_null_bytes_in_form(form)
        audio_bytes: bytes | None = None
        image_bytes: bytes | None = None

        for audio_field in ("audio", "voice", "file"):
            up = form.get(audio_field)
            if isinstance(up, UploadFile):
                data = await read_upload_bounded(
                    up,
                    max_bytes=max_audio_bytes,
                    label="Uploaded audio file",
                )
                if data:
                    audio_bytes = data
                    break

        for image_field in ("image", "screenshot", "photo"):
            up_img = form.get(image_field)
            if isinstance(up_img, UploadFile):
                data_img = await read_upload_bounded(
                    up_img,
                    max_bytes=max_image_bytes,
                    label="Uploaded image file",
                )
                if data_img:
                    image_bytes = data_img
                    break

        raw_text_val = form.get("text") or form.get("transcript")
        text_str = str(raw_text_val) if raw_text_val is not None else None

        inferred_source = (
            CaptureSource.VOICE
            if audio_bytes is not None
            else (
                CaptureSource.IMAGE
                if image_bytes is not None
                else (
                    CaptureSource.VOICE
                    if (default_voice_endpoint and not (text_str and text_str.strip()))
                    else CaptureSource.TEXT
                )
            )
        )
        source = _parse_capture_source(form.get("source"), fallback=inferred_source)
        route_mode = _parse_route_mode(
            form.get("routeMode") or form.get("route_mode"),
            default=RouteMode.GLOBAL,
        )
        active_person_id = _parse_optional_uuid_form(
            form.get("activePersonId") or form.get("active_person_id"),
            field_name="activePersonId",
        )
        client_id = _parse_optional_uuid_form(form.get("id"), field_name="id")
        keep_orig = _parse_optional_bool(
            form.get("keepOriginalMedia") or form.get("keep_original_media")
        )
        is_ev = _parse_optional_bool(form.get("isEvidence") or form.get("is_evidence"))
        rec_kind_raw = form.get("recordKind") or form.get("record_kind")
        rec_kind = str(rec_kind_raw).strip() if rec_kind_raw is not None else None
        ev_kind_raw = form.get("evidenceKind") or form.get("evidence_kind")
        ev_kind = str(ev_kind_raw).strip() if ev_kind_raw is not None else None
        card_meta_dict: dict[str, Any] | None = None
        raw_cm = form.get("cardMeta") or form.get("card_meta")
        if isinstance(raw_cm, str) and raw_cm.strip():
            try:
                parsed_cm = json.loads(raw_cm)
            except ValueError as exc:
                raise ValidationFailedError("Invalid cardMeta JSON object") from exc
            if not isinstance(parsed_cm, dict):
                raise ValidationFailedError("cardMeta must be a JSON object")
            card_meta_dict = parsed_cm

        edge_extraction_obj = _parse_optional_edge_model(
            form.get("edgeExtraction") or form.get("edge_extraction"),
            schema_cls=ExtractRecordOutput,
            field_name="edgeExtraction",
        )
        edge_shot_obj = _parse_optional_edge_model(
            form.get("edgeScreenshotParse") or form.get("edge_screenshot_parse"),
            schema_cls=ScreenshotParseOutput,
            field_name="edgeScreenshotParse",
        )
        edge_telemetry_obj = _parse_optional_edge_model(
            form.get("edgeTelemetry") or form.get("edge_telemetry"),
            schema_cls=EdgeInferenceTelemetry,
            field_name="edgeTelemetry",
        )
        edge_profile_raw = form.get("edgeModelProfile") or form.get("edge_model_profile")
        edge_profile_str = (
            str(edge_profile_raw).strip()[:96]
            if isinstance(edge_profile_raw, str) and edge_profile_raw.strip()
            else None
        )

        form_sync = _parse_optional_bool(form.get("sync"))
        form_prefer_async = _parse_optional_bool(
            form.get("preferAsync") or form.get("prefer_async")
        )
        form_user_edited = _parse_optional_bool(
            form.get("userEditedTranscript") or form.get("user_edited_transcript")
        )
        effective_prefer_async = bool(
            prefer_async_query if prefer_async_query is not None else form_prefer_async
        )
        effective_sync = (
            False
            if (effective_prefer_async and sync_query is None and form_sync is None)
            else (sync_query if sync_query is not None else form_sync)
        )

        return CaptureIngestCommand(
            scope=scope,
            source=source,
            route_mode=route_mode,
            active_person_id=active_person_id,
            text=text_str,
            audio_bytes=audio_bytes,
            image_bytes=image_bytes,
            keep_original_media=bool(keep_orig),
            is_evidence=bool(is_ev),
            record_kind=rec_kind or None,
            evidence_kind=ev_kind or None,
            card_meta=card_meta_dict,
            sync=effective_sync,
            prefer_async=effective_prefer_async,
            user_edited_transcript=form_user_edited,
            client_capture_id=client_id,
            idem_key=idem_key,
            route_path=request.url.path,
            edge_extraction=edge_extraction_obj,
            edge_screenshot_parse=edge_shot_obj,
            edge_model_profile=edge_profile_str,
            edge_telemetry=edge_telemetry_obj,
        )

    max_media = max(max_audio_bytes, max_image_bytes)
    max_json_bytes = ((max_media + 2) // 3) * 4 + MULTIPART_FORM_OVERHEAD_BYTES
    raw_body = await read_request_body_bounded(
        request,
        max_bytes=max_json_bytes,
        label="Capture JSON payload",
    )
    if not raw_body or not raw_body.strip():
        raise ValidationFailedError("Request body must not be empty")
    try:
        parsed_json = json.loads(raw_body)
    except ValueError as exc:
        raise ValidationFailedError("Invalid capture JSON payload") from exc
    if not isinstance(parsed_json, dict):
        raise ValidationFailedError("Invalid capture JSON payload")

    raw_user_edited = parsed_json.pop("userEditedTranscript", None)
    if raw_user_edited is None and "user_edited_transcript" in parsed_json:
        raw_user_edited = parsed_json.pop("user_edited_transcript")
    raw_prefer_async = parsed_json.pop("preferAsync", None)
    if raw_prefer_async is None and "prefer_async" in parsed_json:
        raw_prefer_async = parsed_json.pop("prefer_async")

    json_user_edited = _parse_optional_bool(raw_user_edited)
    json_prefer_async = _parse_optional_bool(raw_prefer_async)

    try:
        dto = CaptureCreateJsonRequest.model_validate(parsed_json)
    except ValidationError as exc:
        raise ValidationFailedError("Invalid capture JSON payload") from exc

    audio_b = decode_optional_base64(
        dto.audio_base64,
        field_name="audioBase64",
        max_decoded_bytes=max_audio_bytes,
    )
    image_b = decode_optional_base64(
        dto.image_base64,
        field_name="imageBase64",
        max_decoded_bytes=max_image_bytes,
    )

    source = dto.source
    if audio_b is not None and dto.source is CaptureSource.TEXT and not dto.text:
        source = CaptureSource.VOICE
    elif image_b is not None and dto.source is CaptureSource.TEXT and not dto.text:
        source = CaptureSource.IMAGE
    elif default_voice_endpoint and audio_b is None and not (dto.text and dto.text.strip()):
        source = CaptureSource.VOICE

    effective_prefer_async = bool(
        prefer_async_query if prefer_async_query is not None else json_prefer_async
    )
    effective_sync = (
        False
        if (effective_prefer_async and sync_query is None and dto.sync is None)
        else (sync_query if sync_query is not None else dto.sync)
    )
    return CaptureIngestCommand(
        scope=scope,
        source=source,
        route_mode=dto.route_mode,
        active_person_id=dto.active_person_id,
        text=dto.text,
        audio_bytes=audio_b,
        image_bytes=image_b,
        keep_original_media=dto.keep_original_media,
        is_evidence=dto.is_evidence,
        record_kind=dto.record_kind,
        evidence_kind=dto.evidence_kind,
        card_meta=dto.card_meta,
        sync=effective_sync,
        prefer_async=effective_prefer_async,
        user_edited_transcript=json_user_edited,
        client_capture_id=dto.id,
        idem_key=idem_key,
        route_path=request.url.path,
        edge_extraction=dto.edge_extraction,
        edge_screenshot_parse=dto.edge_screenshot_parse,
        edge_model_profile=dto.edge_model_profile,
        edge_telemetry=dto.edge_telemetry,
    )


def _optional_idempotency_key(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> str | None:
    if idempotency_key is None or not idempotency_key.strip():
        return None
    cleaned = idempotency_key.strip()
    if "\x00" in cleaned:
        raise ValidationFailedError("Null bytes are not permitted in Idempotency-Key")
    if len(cleaned) > 128:
        raise ValidationFailedError("Idempotency-Key exceeds 128 characters")
    return cleaned


def _capture_requires_cloud_ai(cmd: CaptureIngestCommand) -> bool:
    """Return False ONLY when on-device Organ-1 Edge fully handled extraction & modality parsing."""
    if cmd.edge_extraction is None or cmd.sync is False:
        return True
    if (
        cmd.source is CaptureSource.VOICE
        and cmd.audio_bytes is not None
        and not (cmd.text and cmd.text.strip())
    ):
        return True
    if (
        cmd.source is CaptureSource.IMAGE
        and cmd.image_bytes is not None
        and cmd.edge_screenshot_parse is None
    ):
        return True
    return False


@router.post("/captures", response_model=CaptureResponse, status_code=201)
async def create_capture(
    request: Request,
    sync: bool | None = Query(default=None),
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> Response:
    enforce_route_rate_limit(
        container,
        bucket="captures_ingest",
        user_id=scope.user_id,
        client_ip=extract_client_ip(request),
        prod_capacity=30,
        dev_capacity=300,
        window_seconds=60.0,
        extras_override_key="captures_rate_limit",
    )
    prefer_async_q = _extract_prefer_async_query(request)
    cmd = await _parse_capture_ingest_request(
        request,
        scope=scope,
        idem_key=idem_key,
        sync_query=sync,
        prefer_async_query=prefer_async_q,
        max_audio_bytes=container.settings.max_audio_bytes,
        max_image_bytes=container.settings.max_image_bytes,
        default_voice_endpoint=False,
    )
    if _capture_requires_cloud_ai(cmd):
        await require_ai_processing_consent(scope=scope, container=container)
    svc = CapturePipelineService(container)
    created, hit, status_code = await svc.submit_capture(cmd)
    if hit is not None:
        return JSONResponse(status_code=hit.status_code, content=hit.response_body)
    assert created is not None
    return JSONResponse(
        status_code=status_code,
        content=created.model_dump(mode="json", by_alias=True),
    )


@router.post("/voice/ingest", response_model=VoiceIngestResponse, status_code=200)
async def ingest_voice(
    request: Request,
    idem_key: str | None = Depends(_optional_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> Response:
    enforce_route_rate_limit(
        container,
        bucket="voice_ingest",
        user_id=scope.user_id,
        client_ip=extract_client_ip(request),
        prod_capacity=20,
        dev_capacity=200,
        window_seconds=60.0,
        extras_override_key="voice_ingest_rate_limit",
    )
    prefer_async_q = _extract_prefer_async_query(request)
    cmd = await _parse_capture_ingest_request(
        request,
        scope=scope,
        idem_key=idem_key,
        sync_query=None if prefer_async_q else True,
        prefer_async_query=prefer_async_q,
        max_audio_bytes=container.settings.max_audio_bytes,
        max_image_bytes=container.settings.max_image_bytes,
        default_voice_endpoint=True,
    )
    if _capture_requires_cloud_ai(cmd):
        await require_ai_processing_consent(scope=scope, container=container)
    svc = CapturePipelineService(container)
    resp, hit = await svc.ingest_voice_v10(cmd)
    if hit is not None:
        return JSONResponse(status_code=hit.status_code, content=hit.response_body)
    assert resp is not None
    http_status = 202 if (cmd.prefer_async and cmd.sync is not True) else 200
    return JSONResponse(
        status_code=http_status,
        content=resp.model_dump(mode="json", by_alias=True),
    )


@router.get("/captures/{capture_id}", response_model=CaptureResponse)
async def get_capture(
    capture_id: str,
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> CaptureResponse:
    cid = parse_uuid_param(capture_id, field_name="capture_id")
    svc = CapturePipelineService(container)
    return await svc.get_capture(scope=scope, capture_id=cid)


@router.get("/captures/{capture_id}/events")
async def stream_capture_events(
    capture_id: str,
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> EventSourceResponse:
    cid = parse_uuid_param(capture_id, field_name="capture_id")
    svc = CapturePipelineService(container)
    # Pre-verify capture exists and belongs to tenant before opening SSE stream
    await svc.get_capture(scope=scope, capture_id=cid)
    return EventSourceResponse(svc.stream_capture_events(scope=scope, capture_id=cid))


@router.post("/captures/{capture_id}:undo", response_model=CaptureUndoResponse)
async def undo_capture(
    capture_id: str,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> Response:
    cid = parse_uuid_param(capture_id, field_name="capture_id")
    svc = CapturePipelineService(container)
    resp, hit = await svc.undo_capture(
        scope=scope,
        capture_id=cid,
        idem_key=idem_key,
        route_path=request.url.path,
    )
    if hit is not None:
        return JSONResponse(status_code=hit.status_code, content=hit.response_body)
    assert resp is not None
    return JSONResponse(
        status_code=200,
        content=resp.model_dump(mode="json", by_alias=True),
    )
