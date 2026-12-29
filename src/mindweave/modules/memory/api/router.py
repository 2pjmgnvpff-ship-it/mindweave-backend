"""FastAPI router for Materials (`RecordRow`), Facts (`FactRow`), and Pending Inbox (`InboxItemRow`)."""

from __future__ import annotations

from datetime import date
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.datastructures import FormData, UploadFile

from mindweave.core.dependencies import (
    AppContainer,
    enforce_route_rate_limit,
    get_container,
    get_current_user_scope,
    get_media_user_scope,
    parse_if_match_version,
    parse_uuid_param,
    require_idempotency_key,
)
from mindweave.core.dto import CursorPage
from mindweave.core.errors import ValidationFailedError
from mindweave.modules.memory.api.media_http import (
    MULTIPART_FORM_OVERHEAD_BYTES,
    build_range_media_response,
    check_content_length_bounded,
    read_request_body_bounded,
    read_upload_bounded,
)
from mindweave.modules.memory.application.dto import (
    FactCreateRequest,
    FactDto,
    FactPatchRequest,
    InboxItemDto,
    InboxResolveRequest,
    InboxResolveResponse,
    MaterialCreateRequest,
    MaterialDto,
    MaterialPatchRequest,
)
from mindweave.modules.memory.application.service import MemoryService
from mindweave.modules.memory.infra.repository import expire_stale_venting_items
from mindweave.shared.enums import (
    FactStatus,
    FactType,
    InboxItemStatus,
    RecordKind,
)
from mindweave.shared.scopes import UserScope

router = APIRouter(tags=["memory"])

__all__ = ["expire_stale_venting_items", "router"]


def _inline_json_schema_defs(schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve local `#/$defs/...` references so `openapi_extra` schemas stay self-contained."""
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        return dict(schema)

    def _resolve(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                def_name = ref.removeprefix("#/$defs/")
                target = defs.get(def_name)
                if isinstance(target, dict):
                    merged = {k: v for k, v in node.items() if k != "$ref"}
                    resolved_target = _resolve(target)
                    if isinstance(resolved_target, dict):
                        return {**resolved_target, **{k: _resolve(v) for k, v in merged.items()}}
            return {k: _resolve(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [_resolve(item) for item in node]
        return node

    resolved = _resolve(schema)
    return resolved if isinstance(resolved, dict) else dict(schema)


def _build_create_material_openapi_extra() -> dict[str, Any]:
    json_schema = _inline_json_schema_defs(MaterialCreateRequest.model_json_schema(by_alias=True))
    multipart_schema: dict[str, Any] = {
        "type": "object",
        "title": "MaterialCreateMultipartRequest",
        "properties": {
            "id": {"type": "string", "format": "uuid"},
            "kind": {
                "type": "string",
                "enum": [*(k.value for k in RecordKind), "evidence"],
                "default": RecordKind.NOTE.value,
            },
            "title": {"type": "string", "minLength": 1, "maxLength": 160},
            "body": {"type": "string", "minLength": 1, "maxLength": 10000},
            "snippet": {"type": "string", "maxLength": 300},
            "stampCode": {"type": "string", "maxLength": 64},
            "happenedOn": {"type": "string", "format": "date"},
            "pinned": {"type": "boolean", "default": True},
            "isFavorite": {"type": "boolean", "default": False},
            "isEvidence": {"type": "boolean", "default": False},
            "recordKind": {"type": "string", "maxLength": 32},
            "evidenceKind": {"type": "string", "maxLength": 64},
            "cardMeta": {
                "type": "string",
                "description": "Optional JSON-encoded metadata object.",
            },
            "photo": {
                "type": "string",
                "format": "binary",
                "description": "Optional uploaded photo image file.",
            },
            "image": {
                "type": "string",
                "format": "binary",
                "description": "Optional alias field for uploaded photo image file.",
            },
            "file": {
                "type": "string",
                "format": "binary",
                "description": "Optional alias field for uploaded photo image file.",
            },
        },
        "required": ["title", "body"],
    }
    return {
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": json_schema},
                "multipart/form-data": {"schema": multipart_schema},
            },
        }
    }


_CREATE_MATERIAL_OPENAPI_EXTRA: dict[str, Any] = _build_create_material_openapi_extra()


def _reject_null_bytes_in_form(form: FormData) -> None:
    for key, value in form.multi_items():
        if "\x00" in key:
            raise ValidationFailedError("Null bytes are not permitted in form fields")
        if isinstance(value, str):
            if "\x00" in value:
                raise ValidationFailedError("Null bytes are not permitted in form fields")
        elif isinstance(value, UploadFile) and value.filename and "\x00" in value.filename:
            raise ValidationFailedError("Null bytes are not permitted in form fields")


def _parse_bool_flag(raw: object, *, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    val = str(raw).strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


async def _parse_material_create_request(
    request: Request,
    *,
    max_image_bytes: int,
) -> tuple[MaterialCreateRequest, bytes | None]:
    content_type = request.headers.get("content-type", "").lower()
    if content_type.startswith("multipart/form-data") or content_type.startswith(
        "application/x-www-form-urlencoded"
    ):
        check_content_length_bounded(
            request,
            max_bytes=max_image_bytes + MULTIPART_FORM_OVERHEAD_BYTES,
            label="Material upload",
        )
        form = await request.form()
        _reject_null_bytes_in_form(form)
        photo_bytes: bytes | None = None
        for field_name in ("photo", "image", "file"):
            upload = form.get(field_name)
            if isinstance(upload, UploadFile):
                photo_bytes = await read_upload_bounded(
                    upload,
                    max_bytes=max_image_bytes,
                    label="Uploaded material image",
                )
                break

        raw_id = form.get("id")
        raw_is_evidence = form.get("isEvidence") or form.get("is_evidence")
        raw_record_kind = form.get("recordKind") or form.get("record_kind")
        raw_evidence_kind = form.get("evidenceKind") or form.get("evidence_kind")
        is_ev_flag = _parse_bool_flag(raw_is_evidence, default=False)
        raw_kind_val = str(form.get("kind") or "").strip().lower()
        if raw_kind_val == "evidence":
            is_ev_flag = True
            raw_record_kind = raw_record_kind or "evidence"
            resolved_kind_str = RecordKind.NOTE.value
        elif raw_kind_val:
            resolved_kind_str = raw_kind_val
        else:
            resolved_kind_str = (
                RecordKind.NOTE.value
                if is_ev_flag
                else ("photo" if photo_bytes is not None else "note")
            )

        raw_title = form.get("title")
        raw_body = form.get("body")
        raw_snippet = form.get("snippet")
        raw_stamp = form.get("stampCode") or form.get("stamp_code")
        raw_happened = form.get("happenedOn") or form.get("happened_on")
        raw_pinned = form.get("pinned")
        raw_fav = form.get("isFavorite") or form.get("is_favorite")
        raw_meta = form.get("cardMeta") or form.get("card_meta")
        parsed_meta: dict[str, object] | None = None
        if raw_meta is not None and str(raw_meta).strip():
            import json as _json

            try:
                loaded_meta = _json.loads(str(raw_meta))
            except ValueError as exc:
                raise ValidationFailedError("Invalid cardMeta JSON in form") from exc
            if not isinstance(loaded_meta, dict):
                raise ValidationFailedError("cardMeta must be a JSON object")
            parsed_meta = loaded_meta

        try:
            dto = MaterialCreateRequest(
                id=UUID(str(raw_id)) if raw_id else None,
                kind=RecordKind(resolved_kind_str),
                title=str(raw_title or ""),
                body=str(raw_body or ""),
                snippet=str(raw_snippet) if raw_snippet is not None else None,
                stamp_code=str(raw_stamp) if raw_stamp is not None else None,
                happened_on=date.fromisoformat(str(raw_happened)) if raw_happened else None,
                pinned=_parse_bool_flag(raw_pinned, default=True),
                is_favorite=_parse_bool_flag(raw_fav, default=False),
                card_meta=parsed_meta,
                is_evidence=is_ev_flag,
                record_kind=str(raw_record_kind) if raw_record_kind is not None else None,
                evidence_kind=str(raw_evidence_kind) if raw_evidence_kind is not None else None,
            )
        except (ValueError, ValidationError) as exc:
            raise ValidationFailedError("Invalid material form parameters") from exc
        return dto, photo_bytes

    max_json_bytes = ((max_image_bytes + 2) // 3) * 4 + MULTIPART_FORM_OVERHEAD_BYTES
    json_bytes = await read_request_body_bounded(
        request,
        max_bytes=max_json_bytes,
        label="Material request body",
    )
    try:
        dto = MaterialCreateRequest.model_validate_json(json_bytes)
    except ValidationError as exc:
        raise ValidationFailedError("Invalid material request body") from exc
    return dto, None


# ============================================================================
# Materials Endpoints
# ============================================================================


@router.get("/persons/{person_id}/materials", response_model=CursorPage[MaterialDto])
async def list_person_materials(
    person_id: str,
    request: Request,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    include_held: bool = Query(default=False, alias="includeHeld"),
    kind: RecordKind | None = Query(default=None),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> CursorPage[MaterialDto]:
    pid = parse_uuid_param(person_id, field_name="person_id")
    query = (request.query_params.get("q") or "").strip() or None
    svc = MemoryService(container)
    return await svc.list_person_materials(
        scope=scope,
        person_id=pid,
        cursor=cursor,
        limit=limit,
        include_held=include_held,
        kind=kind,
        query=query,
    )


def _resign_material_hit_body(
    container: AppContainer,
    scope: UserScope,
    response_body: dict[str, object],
) -> dict[str, object]:
    body = dict(response_body)
    mat_id = body.get("id")
    if body.get("hasMedia") and mat_id:
        body["mediaUrl"] = container.tokens.sign_media_path(
            f"/v1/materials/{mat_id}/media",
            user_id=scope.user_id,
            now=container.clock.now(),
        )
    return body


@router.post(
    "/persons/{person_id}/materials",
    response_model=MaterialDto,
    status_code=201,
    openapi_extra=_CREATE_MATERIAL_OPENAPI_EXTRA,
)
async def create_person_material(
    person_id: str,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> Response:
    pid = parse_uuid_param(person_id, field_name="person_id")
    from mindweave.core.dependencies import extract_client_ip

    enforce_route_rate_limit(
        container,
        bucket="person_material_create",
        user_id=scope.user_id,
        client_ip=extract_client_ip(request),
        prod_capacity=30,
        dev_capacity=300,
        window_seconds=60.0,
        extras_override_key="material_create_rate_limit_capacity",
    )
    req_dto, photo_bytes = await _parse_material_create_request(
        request,
        max_image_bytes=container.settings.max_image_bytes,
    )
    svc = MemoryService(container)
    created, hit = await svc.create_material(
        scope=scope,
        person_id=pid,
        req=req_dto,
        photo_bytes=photo_bytes,
        idem_key=idem_key,
        route_path=request.url.path,
    )
    if hit is not None:
        body = _resign_material_hit_body(container, scope, hit.response_body)
        headers = {"ETag": f'"{body["version"]}"'} if "version" in body else {}
        return JSONResponse(status_code=hit.status_code, content=body, headers=headers)
    assert created is not None
    return JSONResponse(
        status_code=201,
        content=created.model_dump(mode="json", by_alias=True),
        headers={"ETag": f'"{created.version}"'},
    )


@router.get("/materials/{material_id}", response_model=MaterialDto)
async def get_material(
    material_id: str,
    response: Response,
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> MaterialDto:
    mid = parse_uuid_param(material_id, field_name="material_id")
    svc = MemoryService(container)
    dto = await svc.get_material(scope=scope, material_id=mid)
    response.headers["ETag"] = f'"{dto.version}"'
    return dto


@router.patch("/materials/{material_id}", response_model=MaterialDto)
async def patch_material(
    material_id: str,
    req: MaterialPatchRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    expected_version: int | None = Depends(parse_if_match_version),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> Response:
    mid = parse_uuid_param(material_id, field_name="material_id")
    svc = MemoryService(container)
    dto, hit = await svc.patch_material(
        scope=scope,
        material_id=mid,
        req=req,
        expected_version=expected_version,
        idem_key=idem_key,
        route_path=request.url.path,
    )
    if hit is not None:
        body = _resign_material_hit_body(container, scope, hit.response_body)
        headers = {"ETag": f'"{body["version"]}"'} if "version" in body else {}
        return JSONResponse(status_code=hit.status_code, content=body, headers=headers)
    assert dto is not None
    return JSONResponse(
        status_code=200,
        content=dto.model_dump(mode="json", by_alias=True),
        headers={"ETag": f'"{dto.version}"'},
    )


@router.delete("/materials/{material_id}", status_code=204)
async def delete_material(
    material_id: str,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> Response:
    mid = parse_uuid_param(material_id, field_name="material_id")
    svc = MemoryService(container)
    hit = await svc.delete_material(
        scope=scope,
        material_id=mid,
        idem_key=idem_key,
        route_path=request.url.path,
    )
    if hit is not None:
        return Response(status_code=204)
    return Response(status_code=204)


@router.get("/materials/{material_id}/media")
async def stream_material_media(
    material_id: str,
    request: Request,
    scope: UserScope = Depends(get_media_user_scope),
    container: AppContainer = Depends(get_container),
) -> StreamingResponse:
    mid = parse_uuid_param(material_id, field_name="material_id")
    svc = MemoryService(container)
    plaintext, content_type = await svc.get_material_media(scope=scope, material_id=mid)
    return build_range_media_response(
        request,
        data=plaintext,
        content_type=content_type,
    )


# ============================================================================
# Facts Endpoints
# ============================================================================


@router.get("/persons/{person_id}/facts", response_model=CursorPage[FactDto])
async def list_person_facts(
    person_id: str,
    request: Request,
    status: FactStatus | None = Query(default=None),
    fact_type: FactType | None = Query(default=None, alias="type"),
    include_invalidated: bool = Query(default=False, alias="includeInvalidated"),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> CursorPage[FactDto]:
    pid = parse_uuid_param(person_id, field_name="person_id")
    query = (request.query_params.get("q") or "").strip() or None
    svc = MemoryService(container)
    return await svc.list_person_facts(
        scope=scope,
        person_id=pid,
        status=status,
        fact_type=fact_type,
        include_invalidated=include_invalidated,
        cursor=cursor,
        limit=limit,
        query=query,
    )


@router.post("/persons/{person_id}/facts", response_model=FactDto, status_code=201)
async def create_person_fact(
    person_id: str,
    req: FactCreateRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> Response:
    pid = parse_uuid_param(person_id, field_name="person_id")
    svc = MemoryService(container)
    created, hit = await svc.create_fact(
        scope=scope,
        person_id=pid,
        req=req,
        idem_key=idem_key,
        route_path=request.url.path,
    )
    if hit is not None:
        headers = (
            {"ETag": f'"{hit.response_body["version"]}"'} if "version" in hit.response_body else {}
        )
        return JSONResponse(status_code=hit.status_code, content=hit.response_body, headers=headers)
    assert created is not None
    return JSONResponse(
        status_code=201,
        content=created.model_dump(mode="json", by_alias=True),
        headers={"ETag": f'"{created.version}"'},
    )


@router.patch("/facts/{fact_id}", response_model=FactDto)
async def patch_fact(
    fact_id: str,
    req: FactPatchRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    expected_version: int | None = Depends(parse_if_match_version),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> Response:
    fid = parse_uuid_param(fact_id, field_name="fact_id")
    svc = MemoryService(container)
    dto, hit = await svc.patch_fact(
        scope=scope,
        fact_id=fid,
        req=req,
        expected_version=expected_version,
        idem_key=idem_key,
        route_path=request.url.path,
    )
    if hit is not None:
        headers = (
            {"ETag": f'"{hit.response_body["version"]}"'} if "version" in hit.response_body else {}
        )
        return JSONResponse(status_code=hit.status_code, content=hit.response_body, headers=headers)
    assert dto is not None
    return JSONResponse(
        status_code=200,
        content=dto.model_dump(mode="json", by_alias=True),
        headers={"ETag": f'"{dto.version}"'},
    )


@router.delete("/facts/{fact_id}", status_code=204)
async def delete_fact(
    fact_id: str,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> Response:
    fid = parse_uuid_param(fact_id, field_name="fact_id")
    svc = MemoryService(container)
    hit = await svc.delete_fact(
        scope=scope,
        fact_id=fid,
        idem_key=idem_key,
        route_path=request.url.path,
    )
    if hit is not None:
        return Response(status_code=204)
    return Response(status_code=204)


# ============================================================================
# Pending Inbox Endpoints
# ============================================================================


@router.get("/inbox", response_model=CursorPage[InboxItemDto])
async def list_inbox_items(
    status: InboxItemStatus = Query(default=InboxItemStatus.OPEN),
    person_id: str | None = Query(default=None, alias="personId"),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> CursorPage[InboxItemDto]:
    pid = parse_uuid_param(person_id, field_name="personId") if person_id else None
    svc = MemoryService(container)
    return await svc.list_inbox(
        scope=scope,
        status=status,
        person_id=pid,
        cursor=cursor,
        limit=limit,
    )


@router.post("/inbox/{item_id}:resolve", response_model=InboxResolveResponse)
async def resolve_inbox_item(
    item_id: str,
    req: InboxResolveRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> Response:
    iid = parse_uuid_param(item_id, field_name="item_id")
    svc = MemoryService(container)
    resolved, hit = await svc.resolve_inbox_item(
        scope=scope,
        item_id=iid,
        req=req,
        idem_key=idem_key,
        route_path=request.url.path,
    )
    if hit is not None:
        return JSONResponse(status_code=hit.status_code, content=hit.response_body)
    assert resolved is not None
    return JSONResponse(
        status_code=200,
        content=resolved.model_dump(mode="json", by_alias=True),
    )
