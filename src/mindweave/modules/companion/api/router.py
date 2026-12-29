"""FastAPI router for Cupid Companion Chat (REST & SSE, mounted without `/v1` prefix)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Body, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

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
from mindweave.modules.companion.api.dto import (
    ApplyActionCardRequest,
    ChatMessagePage,
    ChatTurnResponse,
    CircleListResponse,
    CircleLivingPageDto,
    ClearChatHistoryResponse,
    CompanionForgetRequest,
    CreateCircleRequest,
    ForgetReceiptDto,
    PatchCircleRequest,
    PatchPersonLivingPageRequest,
    PersonLivingPageDto,
    ProposedActionCardDto,
    SendChatMessageRequest,
    SparkFeedbackRequest,
    SparkFeedbackResponse,
    SparkListResponse,
    StreamChatRequest,
)
from mindweave.modules.companion.application.forget_service import CompanionForgetService
from mindweave.modules.companion.application.living_page_service import LivingPageService
from mindweave.modules.companion.application.service import CompanionService
from mindweave.shared.scopes import UserScope

router = APIRouter(tags=["companion"])

_SSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _should_stream(stream_param: bool | None, accept_header: str | None) -> bool:
    if stream_param is not None:
        return stream_param
    accept = (accept_header or "").lower()
    if "text/event-stream" in accept:
        return True
    if "application/json" in accept:
        return False
    return True


@router.get(
    "/persons/{person_id}/chat/messages",
    response_model=ChatMessagePage,
    summary="List cursor-paginated Cupid companion chat messages for a person",
)
async def list_person_chat_messages(
    person_id: str,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    order: Literal["asc", "desc"] = Query(default="asc"),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> ChatMessagePage:
    pid = parse_uuid_param(person_id, field_name="personId")
    svc = CompanionService(container)
    return await svc.list_messages(
        scope=scope.person(pid),
        cursor=cursor,
        limit=limit,
        order=order,
    )


@router.post(
    "/persons/{person_id}/chat/messages",
    response_model=ChatTurnResponse,
    summary="Send a Cupid companion message (SSE stream or JSON when stream=false)",
)
async def send_person_chat_message(
    person_id: str,
    body: SendChatMessageRequest,
    request: Request,
    stream: bool | None = Query(default=None),
    accept: str | None = Header(default=None, alias="Accept"),
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(require_ai_processing_consent),
    container: AppContainer = Depends(get_container),
) -> Response:
    enforce_route_rate_limit(
        container,
        bucket="companion_chat",
        user_id=scope.user_id,
        client_ip=extract_client_ip(request),
        prod_capacity=30,
        dev_capacity=300,
        window_seconds=60.0,
        extras_override_key="companion_chat_rate_limit",
    )
    pid = parse_uuid_param(person_id, field_name="personId")
    person_scope = scope.person(pid)
    svc = CompanionService(container)

    if _should_stream(stream, accept):
        sse_iter = await svc.prepare_sse_stream(
            scope=person_scope,
            message=body.message,
            referenced_material_ids=body.referenced_material_ids,
            client_message_id=body.client_message_id,
            idem_key=idem_key,
            idem_path=str(request.url.path),
        )
        return StreamingResponse(
            sse_iter,
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    turn = await svc.send_message_json(
        scope=person_scope,
        message=body.message,
        referenced_material_ids=body.referenced_material_ids,
        client_message_id=body.client_message_id,
        idem_key=idem_key,
        idem_path=str(request.url.path),
    )
    return JSONResponse(status_code=200, content=turn.to_wire_payload())


@router.post(
    "/persons/{person_id}/chat/stream",
    summary="V10 frontend SSE compatibility endpoint for Cupid companion chat",
)
async def stream_person_chat_v10(
    person_id: str,
    body: StreamChatRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(require_ai_processing_consent),
    container: AppContainer = Depends(get_container),
) -> StreamingResponse:
    enforce_route_rate_limit(
        container,
        bucket="companion_chat",
        user_id=scope.user_id,
        client_ip=extract_client_ip(request),
        prod_capacity=30,
        dev_capacity=300,
        window_seconds=60.0,
        extras_override_key="companion_chat_rate_limit",
    )
    pid = parse_uuid_param(person_id, field_name="personId")
    svc = CompanionService(container)
    sse_iter = await svc.prepare_sse_stream(
        scope=scope.person(pid),
        message=body.message,
        referenced_material_ids=body.referenced_material_ids,
        client_message_id=body.client_message_id,
        idem_key=idem_key,
        idem_path=str(request.url.path),
    )
    return StreamingResponse(
        sse_iter,
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.delete(
    "/persons/{person_id}/chat/messages",
    response_model=ClearChatHistoryResponse,
    summary="Clear conversation history and rolling summary for a person",
)
async def clear_person_chat_messages(
    person_id: str,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> ClearChatHistoryResponse:
    pid = parse_uuid_param(person_id, field_name="personId")
    svc = CompanionService(container)
    return await svc.clear_history(
        scope=scope.person(pid),
        idem_key=idem_key,
        idem_path=str(request.url.path),
    )


# ============================================================================
# Global Cross-Friend Cupid Endpoints (`UX-P0-09`)
# ============================================================================


@router.get(
    "/companion/global/chat/messages",
    response_model=ChatMessagePage,
    summary="List cursor-paginated global cross-friend Cupid chat messages",
)
async def list_global_chat_messages(
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    order: Literal["asc", "desc"] = Query(default="asc"),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> ChatMessagePage:
    svc = CompanionService(container)
    return await svc.list_global_messages(
        user_scope=scope,
        cursor=cursor,
        limit=limit,
        order=order,
    )


@router.post(
    "/companion/global/chat",
    response_model=ChatTurnResponse,
    summary="Send a global cross-friend Cupid query (JSON or SSE stream)",
)
@router.post(
    "/companion/global/chat/messages",
    response_model=ChatTurnResponse,
    summary="Send a global cross-friend Cupid message (SSE stream or JSON when stream=false)",
)
async def send_global_chat_message(
    body: SendChatMessageRequest,
    request: Request,
    stream: bool | None = Query(default=None),
    accept: str | None = Header(default=None, alias="Accept"),
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(require_ai_processing_consent),
    container: AppContainer = Depends(get_container),
) -> Response:
    enforce_route_rate_limit(
        container,
        bucket="companion_chat",
        user_id=scope.user_id,
        client_ip=extract_client_ip(request),
        prod_capacity=30,
        dev_capacity=300,
        window_seconds=60.0,
        extras_override_key="companion_chat_rate_limit",
    )
    svc = CompanionService(container)
    # For `/companion/global/chat`, default to JSON unless caller explicitly asks for SSE stream
    default_stream = (
        stream
        if stream is not None
        else (
            _should_stream(stream, accept)
            if request.url.path.endswith("/messages")
            else ("text/event-stream" in (accept or "").lower())
        )
    )
    if default_stream:
        sse_iter = await svc.prepare_global_sse_stream(
            user_scope=scope,
            message=body.message,
            referenced_material_ids=body.referenced_material_ids,
            client_message_id=body.client_message_id,
            idem_key=idem_key,
            idem_path=str(request.url.path),
        )
        return StreamingResponse(
            sse_iter,
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    turn = await svc.send_global_message_json(
        user_scope=scope,
        message=body.message,
        referenced_material_ids=body.referenced_material_ids,
        client_message_id=body.client_message_id,
        idem_key=idem_key,
        idem_path=str(request.url.path),
    )
    return JSONResponse(status_code=200, content=turn.to_wire_payload())


@router.post(
    "/companion/global/chat/stream",
    summary="Stream global cross-friend Cupid reply over SSE",
)
async def stream_global_chat(
    body: StreamChatRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(require_ai_processing_consent),
    container: AppContainer = Depends(get_container),
) -> StreamingResponse:
    enforce_route_rate_limit(
        container,
        bucket="companion_chat",
        user_id=scope.user_id,
        client_ip=extract_client_ip(request),
        prod_capacity=30,
        dev_capacity=300,
        window_seconds=60.0,
        extras_override_key="companion_chat_rate_limit",
    )
    svc = CompanionService(container)
    sse_iter = await svc.prepare_global_sse_stream(
        user_scope=scope,
        message=body.message,
        referenced_material_ids=body.referenced_material_ids,
        client_message_id=body.client_message_id,
        idem_key=idem_key,
        idem_path=str(request.url.path),
    )
    return StreamingResponse(
        sse_iter,
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.delete(
    "/companion/global/chat/messages",
    response_model=ClearChatHistoryResponse,
    summary="Clear global cross-friend Cupid chat history",
)
async def clear_global_chat_messages(
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> ClearChatHistoryResponse:
    svc = CompanionService(container)
    return await svc.clear_global_history(
        user_scope=scope,
        idem_key=idem_key,
        idem_path=str(request.url.path),
    )


# ============================================================================
# Living Relationship Pages, Friend Circles, Sparks, Action Cards & Forget
# ============================================================================


@router.get(
    "/persons/{person_id}/living-page",
    response_model=PersonLivingPageDto,
    summary="Get the living relationship page for a person",
)
async def get_person_living_page(
    person_id: str,
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> PersonLivingPageDto:
    pid = parse_uuid_param(person_id, field_name="personId")
    svc = LivingPageService(container)
    return await svc.get_person_living_page(scope=scope, person_id=pid)


@router.patch(
    "/persons/{person_id}/living-page",
    response_model=PersonLivingPageDto,
    summary="Update pinned user notes or relationship summary on a living page",
)
async def patch_person_living_page(
    person_id: str,
    body: PatchPersonLivingPageRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> PersonLivingPageDto:
    pid = parse_uuid_param(person_id, field_name="personId")
    svc = LivingPageService(container)
    return await svc.patch_person_living_page(
        scope=scope,
        person_id=pid,
        req=body,
        idem_key=idem_key,
        route_path=str(request.url.path),
    )


@router.get(
    "/circles",
    response_model=CircleListResponse,
    summary="List friend circles and shared story pages",
)
async def list_friend_circles(
    discover: bool = Query(default=False),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> CircleListResponse:
    svc = LivingPageService(container)
    return await svc.list_circles(scope=scope, discover=discover)


@router.post(
    "/circles",
    status_code=201,
    response_model=CircleLivingPageDto,
    summary="Create a friend circle page for shared group memories",
)
async def create_friend_circle(
    body: CreateCircleRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> JSONResponse:
    svc = LivingPageService(container)
    dto, status_code = await svc.create_circle(
        scope=scope,
        req=body,
        idem_key=idem_key,
        route_path=str(request.url.path),
    )
    return JSONResponse(
        status_code=status_code,
        content=dto.model_dump(mode="json", by_alias=True),
    )


@router.get(
    "/circles/{circle_id}",
    response_model=CircleLivingPageDto,
    summary="Get a friend circle page with shared group episodes",
)
async def get_friend_circle(
    circle_id: str,
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> CircleLivingPageDto:
    cid = parse_uuid_param(circle_id, field_name="circleId")
    svc = LivingPageService(container)
    return await svc.get_circle(scope=scope, circle_id=cid)


@router.patch(
    "/circles/{circle_id}",
    response_model=CircleLivingPageDto,
    summary="Update friend circle members, display name, or locked vibe",
)
async def patch_friend_circle(
    circle_id: str,
    body: PatchCircleRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> CircleLivingPageDto:
    cid = parse_uuid_param(circle_id, field_name="circleId")
    svc = LivingPageService(container)
    return await svc.patch_circle(
        scope=scope,
        circle_id=cid,
        req=body,
        idem_key=idem_key,
        route_path=str(request.url.path),
    )


@router.get(
    "/companion/sparks",
    response_model=SparkListResponse,
    summary="List gentle follow-up sparks and current interruption preference",
)
async def list_companion_sparks(
    request: Request,
    status: Literal["open", "engaged", "dismissed", "snoozed", "all"] = Query(default="open"),
    scope: UserScope = Depends(require_ai_processing_consent),
    container: AppContainer = Depends(get_container),
) -> SparkListResponse:
    enforce_route_rate_limit(
        container,
        bucket="companion_sparks",
        user_id=scope.user_id,
        client_ip=extract_client_ip(request),
        prod_capacity=60,
        dev_capacity=600,
        window_seconds=60.0,
        extras_override_key="companion_sparks_rate_limit",
    )
    svc = LivingPageService(container)
    return await svc.list_sparks(scope=scope, status_filter=status)


@router.post(
    "/companion/sparks/{spark_id}/feedback",
    response_model=SparkFeedbackResponse,
    summary="Record feedback on a follow-up spark and tune future frequency",
)
async def record_companion_spark_feedback(
    spark_id: str,
    body: SparkFeedbackRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> SparkFeedbackResponse:
    sid = parse_uuid_param(spark_id, field_name="sparkId")
    svc = LivingPageService(container)
    return await svc.record_spark_feedback(
        scope=scope,
        spark_id=sid,
        req=body,
        idem_key=idem_key,
        route_path=str(request.url.path),
    )


@router.post(
    "/companion/action-cards/{card_id}:apply",
    response_model=ProposedActionCardDto,
    summary="Confirm and apply a proposed in-app action card",
)
async def apply_companion_action_card(
    card_id: str,
    request: Request,
    body: ApplyActionCardRequest | None = Body(default=None),
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> ProposedActionCardDto:
    svc = LivingPageService(container)
    return await svc.apply_action_card(
        scope=scope,
        card_id=card_id,
        req=body,
        idem_key=idem_key,
        route_path=str(request.url.path),
    )


@router.post(
    "/companion/forget",
    response_model=ForgetReceiptDto,
    summary="Permanently forget specific memories or topics across pages and chat",
)
async def forget_companion_memories(
    body: CompanionForgetRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    scope: UserScope = Depends(get_current_user_scope),
    container: AppContainer = Depends(get_container),
) -> ForgetReceiptDto:
    enforce_route_rate_limit(
        container,
        bucket="companion_forget",
        user_id=scope.user_id,
        client_ip=extract_client_ip(request),
        prod_capacity=15,
        dev_capacity=200,
        window_seconds=60.0,
        extras_override_key="companion_forget_rate_limit",
    )
    svc = CompanionForgetService(container)
    return await svc.forget(
        scope=scope,
        req=body,
        idem_key=idem_key,
        route_path=str(request.url.path),
    )
