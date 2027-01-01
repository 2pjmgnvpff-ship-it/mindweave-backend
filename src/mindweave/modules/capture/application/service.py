"""Multimodal Capture Pipeline Application Service (Invariants I1, I2, I3, I5, I6, I11, I12)."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from collections import OrderedDict, defaultdict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import select

from mindweave.ai.ports import ModelGatewayPort, SafetyServicePort
from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractedPersonJournal,
    ExtractRecordInput,
    ImageKindLiteral,
    KnownPersonRef,
    SafetyDecision,
    ScreenshotParseOutput,
    TranscribeInput,
)
from mindweave.core.dependencies import AppContainer
from mindweave.core.dto import strip_forbidden_dev_jargon
from mindweave.core.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ValidationFailedError,
)
from mindweave.core.idempotency import IdempotencyHit, hash_request_payload
from mindweave.core.ids import new_id
from mindweave.core.orm import (
    CaptureRow,
    FactRow,
    IdempotencyKeyRow,
    InboxItemRow,
    RecordRow,
)
from mindweave.modules.capture.application.dto import (
    CaptureResponse,
    CaptureSplitDto,
    CaptureTranscribeResponse,
    CaptureUndoResponse,
    CrisisCardDto,
    VoiceIngestResponse,
)
from mindweave.modules.capture.domain.audio_duration import probe_audio_duration_ms
from mindweave.modules.capture.domain.calibration import RuntimeConfidenceCalibrator
from mindweave.modules.capture.domain.gate_policy import GateConfig, GateInput, decide_gate
from mindweave.modules.capture.domain.highlighter import (
    build_natural_slip_tag,
    build_transcript_html,
    format_duration_mmss,
)
from mindweave.modules.capture.domain.media_sniffer import (
    InvalidMediaFormatError,
    MediaTooLargeError,
    validate_and_sniff_audio,
)
from mindweave.modules.capture.domain.photo_ticket import (
    build_documentary_evidence_card_meta,
    build_photo_ticket_metadata,
    is_documentary_evidence_flag,
)
from mindweave.modules.capture.domain.routing import (
    CandidateHint,
    KnownPersonProfile,
    find_homophone_or_fuzzy_profiles,
    is_descriptive_non_name_phrase,
    is_non_person_stopword_mention,
    normalize_mention,
    resolve_mention_for_fact,
)
from mindweave.modules.capture.domain.screenshot_rules import (
    extract_chat_card_messages,
    extract_transfer_amount_cny,
    filter_screenshot_facts,
    format_chat_messages_as_bubbles,
    format_screenshot_bubbles,
    split_voice_segments,
    strip_control_chars,
)
from mindweave.modules.capture.domain.voice_fusion import (
    correct_contact_homophones,
    decide_voice_fusion_mode,
    is_actionable_commitment,
    normalize_to_simplified_zh,
    strip_leading_wake_word,
)
from mindweave.modules.capture.infra.image_sanitizer import (
    SanitizedImage,
    validate_and_strip_image_exif,
)
from mindweave.modules.capture.infra.repository import (
    get_or_create_unassigned_placeholder,
    load_known_person_profiles,
    revert_capture_graph,
)
from mindweave.modules.memory.infra.reminders_helper import upsert_reminder_for_fact
from mindweave.modules.memory.infra.repository import (
    apply_bitemporal_supersession_for_fact,
    check_polarity_flip_for_person,
    create_person_with_primary_alias,
    get_user_timezone,
    require_person_row,
)
from mindweave.modules.reminders.domain.chinese_temporal import resolve_chinese_colloquial_time
from mindweave.shared.enums import (
    CaptureSource,
    CaptureStatus,
    CreatedBy,
    FactStatus,
    FactType,
    InboxItemKind,
    InboxItemStatus,
    PendingReason,
    PersonState,
    RecordKind,
    RecordReviewState,
    ReminderStatus,
    RouteMode,
    SafetyCategory,
    SourceSpeaker,
    Tier,
)
from mindweave.shared.pii import mask_hard_pii
from mindweave.shared.scopes import UserScope
from mindweave.workers.ports import TASK_PROCESS_CAPTURE, JobQueuePort

_SENTENCE_SPLIT_RE = re.compile(r"[^。！？!?\n]+[。！？!?]?")
_DOUBLE_PUNCT_AFTER_SENTENCE_RE = re.compile(r"([。！？!?])\s*[；;，,、]+")
_DOUBLE_PUNCT_BEFORE_SENTENCE_RE = re.compile(r"[；;，,、]+\s*([。！？!?])")


def _sanitize_narrative_prose(text: str) -> str:
    """Clean forbidden jargon and eliminate malformed `。；` / `;。` double punctuation."""
    cleaned = strip_forbidden_dev_jargon(text or "")
    cleaned = _DOUBLE_PUNCT_AFTER_SENTENCE_RE.sub(r"\1", cleaned)
    cleaned = _DOUBLE_PUNCT_BEFORE_SENTENCE_RE.sub(r"\1", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def _join_facts_as_natural_prose(raw_contents: list[str]) -> str:
    """Join structured fact strings naturally without ever producing `。；` memo mutilation."""
    parts: list[str] = []
    for raw in raw_contents:
        seg = _sanitize_narrative_prose(raw).rstrip("；;，,、 ")
        if seg:
            parts.append(seg)
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    normalized_parts = [p if p[-1] in "。！？!?" else f"{p}。" for p in parts]
    return "".join(normalized_parts)


def _extract_multi_person_narrative_slice(
    narrative_text: str,
    *,
    target_profile: KnownPersonProfile,
    all_profiles: list[KnownPersonProfile],
    fact_mentions: list[str],
    fallback_facts: list[str],
) -> str:
    """Extract warm original sentences/clauses for `target_profile` from a multi-person transcript."""
    clean_full = _sanitize_narrative_prose(narrative_text)
    if not clean_full:
        return _join_facts_as_natural_prose(fallback_facts)

    target_surfaces = {s for s in target_profile.all_surface_forms() if s}
    for fm in fact_mentions:
        fm_clean = fm.strip()
        if fm_clean and not is_non_person_stopword_mention(fm_clean):
            target_surfaces.add(fm_clean)

    other_surfaces = {
        s
        for op in all_profiles
        if op.person_id != target_profile.person_id
        for s in op.all_surface_forms()
        if s and s not in target_surfaces
    }

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.findall(clean_full) if s.strip()]
    if len(sentences) >= 2:
        kept_sentences: list[str] = []
        last_sole_owner: str | None = None
        for sent in sentences:
            has_target = any(ts in sent for ts in target_surfaces)
            has_other = any(os in sent for os in other_surfaces)
            if has_target:
                kept_sentences.append(sent)
            elif not has_other and last_sole_owner == "target":
                kept_sentences.append(sent)

            if has_target and not has_other:
                last_sole_owner = "target"
            elif has_other and not has_target:
                last_sole_owner = "other"

        if kept_sentences:
            joined_sents = "".join(kept_sentences)
            return _sanitize_narrative_prose(joined_sents)

    # Single run-on sentence separated by commas/semicolons: attribute clauses cleanly
    trailing_end = clean_full[-1] if clean_full[-1] in "。！？!?" else "。"
    clauses = [
        c.strip() for c in re.split(r"[，,；;]+", clean_full.rstrip("。！？!? ")) if c and c.strip()
    ]
    if len(clauses) >= 2:
        kept_clauses: list[str] = []
        current_owner: str | None = None
        for cl in clauses:
            has_target = any(ts in cl for ts in target_surfaces)
            has_other = any(os in cl for os in other_surfaces)
            if has_target:
                kept_clauses.append(cl)
                current_owner = "shared" if has_other else "target"
            elif has_other:
                # Keep shared planning intro if previous clause introduced target co-actor ("和陈默刚通了个电话，商量阿哲过生日的事")
                if current_owner == "target" and re.match(r"^(?:商量|聊|讨论|合计|一起|顺便)", cl):
                    kept_clauses.append(cl)
                    current_owner = "shared"
                else:
                    current_owner = "other"
            elif current_owner in ("target", "shared"):
                kept_clauses.append(cl)

        if kept_clauses:
            return _sanitize_narrative_prose("，".join(kept_clauses) + trailing_end)

    return clean_full


logger = structlog.get_logger(__name__)

_DEFAULT_CALIBRATOR = RuntimeConfidenceCalibrator()
_DETACHED_BG_TASKS: set[asyncio.Task[Any]] = set()
_ACTIVE_DETACHED_CAPTURES: set[UUID] = set()

_TERMINAL_CAPTURE_STATUSES = frozenset(
    {
        CaptureStatus.COMPLETED.value,
        CaptureStatus.NEEDS_REVIEW.value,
        CaptureStatus.SAVED_AS_NOTE.value,
        CaptureStatus.REVERTED.value,
        "undone",
        "failed",
        "cancelled",
    }
)

_IN_PROGRESS_CAPTURE_STATUSES = frozenset(
    {
        CaptureStatus.TRANSCRIBING.value,
        CaptureStatus.EXTRACTING.value,
        CaptureStatus.ROUTED.value,
    }
)


_DETECTED_YMD_RE = re.compile(r"(?P<y>20\d{2})[-/.年](?P<m>\d{1,2})[-/.月](?P<d>\d{1,2})")
_SILVER_FORBIDDEN_PHOTO_KINDS: frozenset[str] = frozenset({"lifestyle_photo", "ticket_stub"})


def _safe_parse_iso_date(raw: str | None) -> date | None:
    if not raw or not raw.strip():
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def _parse_detected_date_hint(raw: str | None) -> date | None:
    iso_parsed = _safe_parse_iso_date(raw)
    if iso_parsed is not None:
        return iso_parsed
    if not raw or not raw.strip():
        return None
    m = _DETECTED_YMD_RE.search(raw.strip())
    if m is None:
        return None
    try:
        return date(int(m.group("y")), int(m.group("m")), int(m.group("d")))
    except ValueError:
        return None


def _synthesize_non_chat_image_texts(
    parsed_shot: ScreenshotParseOutput,
    user_raw_text: str,
) -> tuple[str, str]:
    """Build `(human_shot_text, llm_input_text)` for non-chat photos, receipts, and ticket stubs."""
    vis = strip_control_chars(parsed_shot.visual_summary).strip()
    ocr = strip_control_chars(parsed_shot.ocr_text).strip()
    det_date = strip_control_chars(parsed_shot.detected_date or "").strip()
    det_loc = strip_control_chars(parsed_shot.detected_location or "").strip()
    fallback_ft = strip_control_chars(parsed_shot.formatted_transcript).strip()

    shot_parts: list[str] = []
    if vis:
        shot_parts.append(vis)
    if ocr and ocr not in vis:
        shot_parts.append(ocr)

    joined_human = " ".join(shot_parts)
    meta_human: list[str] = []
    if det_date and det_date not in joined_human:
        meta_human.append(det_date)
    if det_loc and det_loc not in joined_human:
        meta_human.append(det_loc)
    if meta_human:
        shot_parts.append(" · ".join(meta_human))

    if not shot_parts:
        if fallback_ft:
            shot_parts.append(fallback_ft)
        elif parsed_shot.image_kind == "ticket_stub":
            shot_parts.append("票根随手归档")
        elif parsed_shot.image_kind == "documentary_receipt":
            shot_parts.append("凭证回单随手归档")
        else:
            shot_parts.append("生活照片随手归档")

    shot_text = "；".join(shot_parts)

    llm_parts: list[str] = []
    if vis:
        llm_parts.append(f"[图片画面] {vis}")
    if ocr and ocr != vis:
        llm_parts.append(f"[票面文字] {ocr}")
    meta_llm: list[str] = []
    if det_date:
        meta_llm.append(det_date)
    if det_loc:
        meta_llm.append(f"地点：{det_loc}")
    if meta_llm:
        llm_parts.append(" ".join(meta_llm))
    if user_raw_text.strip():
        llm_parts.append(user_raw_text.strip())
    if not llm_parts:
        llm_parts.append(f"[图片画面] {shot_text}")

    return shot_text, "\n".join(llm_parts)


@dataclass(slots=True)
class CaptureIngestCommand:
    scope: UserScope
    source: CaptureSource
    route_mode: RouteMode
    active_person_id: UUID | None = None
    text: str | None = None
    audio_bytes: bytes | None = None
    image_bytes: bytes | None = None
    keep_original_media: bool = False
    is_evidence: bool = False
    record_kind: str | None = None
    evidence_kind: str | None = None
    card_meta: dict[str, Any] | None = None
    sync: bool | None = None
    prefer_async: bool = False
    user_edited_transcript: bool | None = None
    client_capture_id: UUID | None = None
    idem_key: str | None = None
    route_path: str = "/v1/captures"


@dataclass(slots=True)
class CapturePipelineService:
    container: AppContainer

    def _calibrator(self) -> RuntimeConfidenceCalibrator:
        global _DEFAULT_CALIBRATOR
        custom = self.container.extras.get("calibrator")
        if isinstance(custom, RuntimeConfidenceCalibrator):
            return custom
        if not _DEFAULT_CALIBRATOR.has_fitted_params:
            refreshed = RuntimeConfidenceCalibrator()
            if refreshed.has_fitted_params:
                _DEFAULT_CALIBRATOR = refreshed
        return _DEFAULT_CALIBRATOR

    def _gate_config(self) -> GateConfig:
        cal = self._calibrator()
        raw_hold = self.container.settings.gate_confidence_threshold
        effective_hold = (
            cal.hold_threshold(raw_hold) if abs(raw_hold - 0.80) < 1e-6 else cal.calibrate(raw_hold)
        )
        return GateConfig(
            confidence_threshold=effective_hold,
            auto_commit_threshold=cal.threshold_for_fdr(0.05),
            undo_window_seconds=self.container.settings.undo_window_seconds,
        )

    def _get_gateway(self) -> ModelGatewayPort | None:
        return cast(
            ModelGatewayPort | None,
            self.container.extras.get("gateway")
            or self.container.extras.get("model_gateway")
            or self.container.extras.get("ai_gateway"),
        )

    def _get_safety(self) -> SafetyServicePort | None:
        return cast(
            SafetyServicePort | None,
            self.container.extras.get("safety") or self.container.extras.get("safety_service"),
        )

    def _get_job_queue(self) -> JobQueuePort | None:
        return cast(
            JobQueuePort | None,
            self.container.extras.get("job_queue") or self.container.extras.get("queue"),
        )

    # =========================================================================
    # Main Entry Point: POST /captures & POST /voice/ingest
    # =========================================================================

    async def submit_capture(
        self,
        cmd: CaptureIngestCommand,
        *,
        force_sync: bool = False,
        response_serializer: Callable[[CaptureResponse], dict[str, Any]] | None = None,
    ) -> tuple[CaptureResponse | None, IdempotencyHit | None, int]:
        """Validate, durably commit `CaptureRow(status='received')`, then process inline or enqueue."""
        if cmd.route_mode is RouteMode.CURRENT and cmd.active_person_id is None:
            raise BadRequestError("activePersonId is required when routeMode is 'current'")

        # 1. Pre-flight media & payload validation
        audio_info = None
        sanitized_img: SanitizedImage | None = None

        if cmd.source is CaptureSource.VOICE:
            if not cmd.audio_bytes:
                raise ValidationFailedError("Voice capture requires non-empty audio file")
            try:
                audio_info = validate_and_sniff_audio(
                    cmd.audio_bytes,
                    max_bytes=self.container.settings.max_audio_bytes,
                )
            except MediaTooLargeError as exc:
                raise PayloadTooLargeError(str(exc)) from exc
            except InvalidMediaFormatError as exc:
                raise ValidationFailedError(str(exc)) from exc
        elif cmd.source is CaptureSource.IMAGE:
            if not cmd.image_bytes:
                raise ValidationFailedError("Screenshot capture requires non-empty image file")
            sanitized_img = validate_and_strip_image_exif(
                cmd.image_bytes,
                max_bytes=self.container.settings.max_image_bytes,
            )
        else:
            if not cmd.text or not cmd.text.strip():
                raise ValidationFailedError("Text capture requires non-empty text")

        job_queue = self._get_job_queue()
        if cmd.prefer_async and cmd.sync is not True:
            run_inline = False
        elif force_sync or cmd.sync is True or job_queue is None:
            run_inline = True
        elif cmd.sync is False:
            run_inline = False
        else:
            # Default when job_queue is wired and sync not specified: async queue
            run_inline = False

        explicit_evidence_flag = is_documentary_evidence_flag(
            is_evidence=cmd.is_evidence,
            record_kind=cmd.record_kind,
            evidence_kind=cmd.evidence_kind,
            card_meta=cmd.card_meta,
        )

        effective_idem_key = cmd.idem_key or str(new_id())
        req_hash = hash_request_payload(
            {
                "routePath": cmd.route_path,
                "source": cmd.source.value,
                "routeMode": cmd.route_mode.value,
                "activePersonId": str(cmd.active_person_id) if cmd.active_person_id else None,
                "keepOriginalMedia": cmd.keep_original_media,
                "isEvidence": explicit_evidence_flag,
                "text": cmd.text or "",
                "audioLen": len(cmd.audio_bytes) if cmd.audio_bytes else 0,
                "imageLen": len(cmd.image_bytes) if cmd.image_bytes else 0,
                "sync": run_inline,
            }
        )

        keep_image = (
            bool(cmd.keep_original_media)
            or explicit_evidence_flag
            or (not self.container.settings.ephemeral_screenshot_by_default)
        )
        is_doc_evidence = explicit_evidence_flag

        # ---------------------------------------------------------------------
        # TRANSACTION 1 (Invariant I2): Persist CaptureRow(status="received")
        # and encrypted media/raw_text BEFORE calling any external AI port!
        # ---------------------------------------------------------------------
        capture_id = cmd.client_capture_id or new_id()
        idem_row_id: UUID | None = None
        ephemeral_image_key: str | None = None
        evidence_meta_dict: dict[str, Any] | None = None
        queued_dto: CaptureResponse | None = None
        spawn_detached_task = False

        async with self.container.db.user_session(cmd.scope) as session:
            if cmd.idem_key is not None:
                idem_row, hit = await self.container.idempotency.claim_or_replay(
                    session,
                    scope=cmd.scope,
                    idem_key=cmd.idem_key,
                    method="POST",
                    path=cmd.route_path,
                    request_hash=req_hash,
                )
                if hit is not None:
                    return None, hit, hit.status_code
                assert idem_row is not None
                idem_row_id = idem_row.id

            if await session.get(CaptureRow, capture_id) is not None:
                raise ConflictError("Capture ID already exists")

            if cmd.active_person_id is not None:
                active_person = await require_person_row(session, cmd.scope, cmd.active_person_id)
                if (
                    active_person.archived_at is not None
                    or active_person.state == PersonState.ARCHIVED.value
                ):
                    raise ValidationFailedError("Cannot capture into an archived person")
                if (
                    cmd.source is CaptureSource.IMAGE
                    and Tier.from_any(active_person.tier) is Tier.SILVER
                ):
                    if explicit_evidence_flag or cmd.keep_original_media:
                        is_doc_evidence = True
                        keep_image = True
                    else:
                        keep_image = False

            tz_name = await get_user_timezone(session, cmd.scope)
            if cmd.source is CaptureSource.VOICE:
                await self.container.quotas.check_voice_quota(session, cmd.scope, tz_name=tz_name)

            dek = await self.container.load_user_dek(session, cmd.scope)
            now = self.container.clock.now()

            if (
                cmd.source is CaptureSource.IMAGE
                and cmd.image_bytes
                and sanitized_img is not None
                and is_doc_evidence
            ):
                ev_kind_hint = cmd.evidence_kind or (
                    str((cmd.card_meta or {}).get("evidenceKind") or "") if cmd.card_meta else None
                )
                evidence_meta_dict = build_documentary_evidence_card_meta(
                    cmd.image_bytes,
                    ingested_at=now,
                    evidence_kind=ev_kind_hint,
                    mime_type=sanitized_img.mime_type,
                    width=sanitized_img.width,
                    height=sanitized_img.height,
                ).to_card_meta_dict()

            audio_key: str | None = None
            image_key: str | None = None

            if cmd.source is CaptureSource.VOICE and cmd.audio_bytes and audio_info is not None:
                audio_key = (
                    f"{cmd.scope.user_id}/captures/{capture_id}/audio.{audio_info.extension}"
                )
                await self.container.storage.put_encrypted(
                    user_id=cmd.scope.user_id,
                    dek=dek,
                    object_key=audio_key,
                    plaintext=cmd.audio_bytes,
                    content_type=audio_info.mime_type,
                )
            elif cmd.source is CaptureSource.IMAGE and sanitized_img is not None:
                if keep_image:
                    image_key = f"{cmd.scope.user_id}/captures/{capture_id}/screenshot.{sanitized_img.extension}"
                    await self.container.storage.put_encrypted(
                        user_id=cmd.scope.user_id,
                        dek=dek,
                        object_key=image_key,
                        plaintext=sanitized_img.clean_bytes,
                        content_type=sanitized_img.mime_type,
                    )
                elif not run_inline:
                    # Stage temporary EXIF-stripped encrypted image for worker; deleted immediately after OCR
                    ephemeral_image_key = f"{cmd.scope.user_id}/captures/{capture_id}/_ephemeral.{sanitized_img.extension}"
                    await self.container.storage.put_encrypted(
                        user_id=cmd.scope.user_id,
                        dek=dek,
                        object_key=ephemeral_image_key,
                        plaintext=sanitized_img.clean_bytes,
                        content_type=sanitized_img.mime_type,
                    )

            raw_text_enc = (
                self.container.cipher.encrypt_str(
                    dek,
                    cmd.text,
                    user_id=cmd.scope.user_id,
                    table="captures",
                    column="raw_text_enc",
                    row_id=capture_id,
                )
                if cmd.text
                else None
            )

            capture_row = CaptureRow(
                id=capture_id,
                user_id=cmd.scope.user_id,
                source=cmd.source.value,
                route_mode=cmd.route_mode.value,
                scoped_person_id=cmd.active_person_id,
                status=CaptureStatus.RECEIVED.value,
                audio_object_key=audio_key,
                image_object_key=image_key,
                keep_original_media=keep_image if cmd.source is CaptureSource.IMAGE else True,
                raw_text_enc=raw_text_enc,
                safety_category=SafetyCategory.NORMAL.value,
                idempotency_key=effective_idem_key,
                created_at=now,
            )
            session.add(capture_row)
            await session.flush()

            pending_capture_job_payload: dict[str, Any] | None = None
            if not run_inline:
                if job_queue is not None:
                    pending_capture_job_payload = {
                        "capture_id": str(capture_id),
                        "user_id": str(cmd.scope.user_id),
                        "ephemeral_image_key": ephemeral_image_key,
                        "evidence_meta": evidence_meta_dict,
                        "user_edited_transcript": cmd.user_edited_transcript,
                    }
                else:
                    spawn_detached_task = True
                    _ACTIVE_DETACHED_CAPTURES.add(capture_id)

                queued_dto = CaptureResponse(
                    capture_id=capture_id,
                    source=cmd.source,
                    route_mode=cmd.route_mode,
                    scoped_person_id=cmd.active_person_id,
                    status=CaptureStatus.RECEIVED,
                    created_at=now,
                )
                if idem_row_id is not None:
                    idem_row_loaded = await session.get(IdempotencyKeyRow, idem_row_id)
                    if idem_row_loaded is not None:
                        body = (
                            response_serializer(queued_dto)
                            if response_serializer is not None
                            else queued_dto.model_dump(mode="json", by_alias=True)
                        )
                        await self.container.idempotency.complete(
                            session,
                            idem_row_loaded,
                            status_code=202,
                            response_body=body,
                        )

        if not run_inline:
            assert queued_dto is not None
            if pending_capture_job_payload is not None and job_queue is not None:
                async with self.container.db.system_session() as sys_sess:
                    await job_queue.enqueue(
                        sys_sess,
                        task_name=TASK_PROCESS_CAPTURE,
                        payload=pending_capture_job_payload,
                        user_id=cmd.scope.user_id,
                        idempotency_key=f"capture:{capture_id}",
                    )
            if spawn_detached_task:
                self._launch_detached_capture_worker(
                    scope=cmd.scope,
                    capture_id=capture_id,
                    ephemeral_image_key=ephemeral_image_key,
                    evidence_meta=evidence_meta_dict,
                    user_edited_transcript=cmd.user_edited_transcript,
                )
            return queued_dto, None, 202

        # ---------------------------------------------------------------------
        # Inline Synchronous Execution (Transaction 1 is already committed!)
        # ---------------------------------------------------------------------
        inline_ephemeral_img = (
            (sanitized_img.clean_bytes, sanitized_img.mime_type)
            if (cmd.source is CaptureSource.IMAGE and sanitized_img is not None and not keep_image)
            else None
        )
        result_dto = await self.process_capture_by_id(
            scope=cmd.scope,
            capture_id=capture_id,
            in_memory_ephemeral_image=inline_ephemeral_img,
            evidence_meta=evidence_meta_dict,
            user_edited_transcript=cmd.user_edited_transcript,
            idem_row_id=idem_row_id,
            idem_status_code=200 if force_sync else 201,
            response_serializer=response_serializer,
        )
        return result_dto, None, (200 if force_sync else 201)

    def _launch_detached_capture_worker(
        self,
        *,
        scope: UserScope,
        capture_id: UUID,
        ephemeral_image_key: str | None,
        evidence_meta: dict[str, Any] | None,
        user_edited_transcript: bool | None,
    ) -> None:
        async def _runner() -> None:
            try:
                await self.process_capture_by_id(
                    scope=scope,
                    capture_id=capture_id,
                    ephemeral_image_key=ephemeral_image_key,
                    evidence_meta=evidence_meta,
                    user_edited_transcript=user_edited_transcript,
                )
            except Exception as exc:
                logger.warning(
                    "detached_capture_worker_error",
                    capture_id=str(capture_id),
                    exc_type=type(exc).__name__,
                )
            finally:
                _ACTIVE_DETACHED_CAPTURES.discard(capture_id)

        task = asyncio.create_task(_runner())
        _DETACHED_BG_TASKS.add(task)
        task.add_done_callback(_DETACHED_BG_TASKS.discard)

    @staticmethod
    def _to_v10_voice_response(cap_resp: CaptureResponse) -> VoiceIngestResponse:
        return VoiceIngestResponse(
            job_id=cap_resp.capture_id,
            route_mode=cap_resp.route_mode,
            transcript_html=cap_resp.transcript_html,
            splits=cap_resp.splits,
            pending_count=cap_resp.pending_count,
            undo_deadline=cap_resp.undo_deadline,
            crisis_card=cap_resp.crisis_card,
        )

    async def ingest_voice_v10(
        self,
        cmd: CaptureIngestCommand,
    ) -> tuple[VoiceIngestResponse | None, IdempotencyHit | None]:
        """Execute synchronous V10 `/voice/ingest` flow (or fast 202 when `prefer_async=True`)."""
        cap_resp, hit, _ = await self.submit_capture(
            cmd,
            force_sync=not cmd.prefer_async,
            response_serializer=lambda resp: self._to_v10_voice_response(resp).model_dump(
                mode="json", by_alias=True
            ),
        )
        if hit is not None:
            return None, hit
        assert cap_resp is not None
        return self._to_v10_voice_response(cap_resp), None

    async def transcribe_ephemeral_audio(
        self,
        *,
        scope: UserScope,
        audio_bytes: bytes,
        person_id: UUID | None = None,
    ) -> CaptureTranscribeResponse:
        """Transcribe audio ephemerally (`0` DB writes) with active non-Silver friend hotwords."""
        if not audio_bytes:
            raise ValidationFailedError("Uploaded audio file is required")
        try:
            audio_info = validate_and_sniff_audio(
                audio_bytes,
                max_bytes=self.container.settings.max_audio_bytes,
            )
        except MediaTooLargeError as exc:
            raise PayloadTooLargeError(str(exc)) from exc
        except InvalidMediaFormatError as exc:
            raise ValidationFailedError(str(exc)) from exc

        probed_duration_ms = probe_audio_duration_ms(audio_bytes, audio_info.mime_type)

        async with self.container.db.user_session(scope) as session:
            dek = await self.container.load_user_dek(session, scope)
            known_profiles, _ = await load_known_person_profiles(
                session,
                scope=scope,
                dek=dek,
                cipher=self.container.cipher,
            )

        hotwords: list[str] = []
        seen_hotwords: set[str] = set()
        for prof in known_profiles:
            include_prof = (prof.state is PersonState.ACTIVE and prof.tier is not Tier.SILVER) or (
                person_id is not None and prof.person_id == person_id
            )
            if not include_prof:
                continue
            for form in prof.all_surface_forms():
                cleaned_form = form.strip()
                if cleaned_form and cleaned_form not in seen_hotwords:
                    seen_hotwords.add(cleaned_form)
                    hotwords.append(cleaned_form)

        gateway = self._get_gateway()
        if gateway is None:
            raise RuntimeError("AI ModelGatewayPort is not configured")
        trans_out = await gateway.transcribe(
            scope=scope,
            payload=TranscribeInput(
                audio_bytes=audio_bytes,
                mime_type=audio_info.mime_type,
                known_person_names=hotwords[:1000],
            ),
        )
        raw_transcript = strip_control_chars(
            trans_out.raw_transcript.strip() or trans_out.corrected_transcript.strip()
        )
        base_clean = strip_control_chars(
            trans_out.corrected_transcript.strip() or trans_out.raw_transcript.strip()
        )
        simplified = strip_leading_wake_word(normalize_to_simplified_zh(base_clean))
        final_transcript = correct_contact_homophones(simplified, hotwords)
        resolved_duration_ms: int | None = (
            probed_duration_ms
            if probed_duration_ms > 0
            else (
                trans_out.duration_ms
                if (trans_out.duration_ms is not None and trans_out.duration_ms > 0)
                else None
            )
        )
        return CaptureTranscribeResponse(
            transcript=final_transcript,
            raw_transcript=raw_transcript,
            duration_ms=resolved_duration_ms,
        )

    # =========================================================================
    # Core Pipeline Worker / Inline Processor
    # =========================================================================

    async def process_capture_by_id(
        self,
        *,
        scope: UserScope,
        capture_id: UUID,
        ephemeral_image_key: str | None = None,
        in_memory_ephemeral_image: tuple[bytes, str] | None = None,
        evidence_meta: dict[str, Any] | None = None,
        user_edited_transcript: bool | None = None,
        idem_row_id: UUID | None = None,
        idem_status_code: int = 201,
        response_serializer: Callable[[CaptureResponse], dict[str, Any]] | None = None,
    ) -> CaptureResponse:
        """Process a `received` capture into per-person records, gated facts, inbox items, and reminders."""
        # 1. Load capture metadata & known persons in a short locked session and mark in-progress
        async with self.container.db.user_session(scope) as session:
            capture = await session.scalar(
                select(CaptureRow)
                .where(
                    CaptureRow.id == capture_id,
                    CaptureRow.user_id == scope.user_id,
                )
                .with_for_update()
            )
            if capture is None:
                raise NotFoundError("Capture not found")
            if capture.status in _TERMINAL_CAPTURE_STATUSES:
                dek = await self.container.load_user_dek(session, scope)
                return self._capture_row_to_response(dek, capture)

            source = CaptureSource(capture.source)
            if capture.status == CaptureStatus.RECEIVED.value:
                capture.status = (
                    CaptureStatus.TRANSCRIBING.value
                    if source is CaptureSource.VOICE
                    else CaptureStatus.EXTRACTING.value
                )
                await session.flush()

            dek = await self.container.load_user_dek(session, scope)
            tz_name = await get_user_timezone(session, scope)
            known_profiles, _ = await load_known_person_profiles(
                session,
                scope=scope,
                dek=dek,
                cipher=self.container.cipher,
            )

            route_mode = RouteMode(capture.route_mode)
            scoped_person_id = capture.scoped_person_id
            audio_object_key = capture.audio_object_key
            image_object_key = capture.image_object_key
            keep_original_media = bool(capture.keep_original_media)
            capture_created_at = capture.created_at
            raw_text = strip_control_chars(
                self.container.cipher.decrypt_str(
                    dek,
                    capture.raw_text_enc,
                    user_id=scope.user_id,
                    table="captures",
                    column="raw_text_enc",
                    row_id=capture.id,
                )
                if capture.raw_text_enc is not None
                else ""
            )

        profiles_by_id = {p.person_id: p for p in known_profiles}
        scoped_profile = profiles_by_id.get(scoped_person_id) if scoped_person_id else None
        known_names: list[str] = [
            surf for p in known_profiles for surf in p.all_surface_forms() if surf
        ]

        gateway = self._get_gateway()
        safety_svc = self._get_safety()

        effective_text = raw_text
        non_chat_llm_text: str | None = None
        duration_ms: int | None = None
        screenshot_is_group = False
        parsed_image_kind: ImageKindLiteral = "chat_screenshot"
        parsed_visual_summary = ""
        parsed_detected_date: str | None = None
        parsed_detected_location: str | None = None
        extract_media_bytes: bytes | None = None
        extract_media_mime: str | None = None
        silver_doc_evidence_meta: dict[str, Any] | None = None
        safety_decision = SafetyDecision(category=SafetyCategory.NORMAL)
        resolved_evidence_meta: dict[str, Any] | None = (
            dict(evidence_meta) if evidence_meta is not None else None
        )

        try:
            safety_task: asyncio.Task[SafetyDecision] | None = None
            extract_task: asyncio.Task[tuple[Any, str, str]] | None = None
            try:
                # 2a. Modality ingestion (ASR or Multimodal Image / Screenshot Parse)
                if source is CaptureSource.VOICE:
                    if not audio_object_key:
                        raise RuntimeError("Missing audio_object_key on voice capture")
                    audio_bytes, audio_mime = await self.container.storage.get_decrypted(
                        user_id=scope.user_id,
                        dek=dek,
                        object_key=audio_object_key,
                    )
                    probed_duration_ms = probe_audio_duration_ms(audio_bytes, audio_mime)
                    is_user_edited = bool(user_edited_transcript is True)
                    fusion_mode = decide_voice_fusion_mode(
                        client_transcript=raw_text,
                        user_edited_transcript=is_user_edited,
                        has_audio_bytes=bool(audio_bytes),
                    )
                    if fusion_mode == "skip_cloud_asr_keep_edited":
                        # UX-P0-03 & Task 5: Never overwrite explicitly hand-edited text with cloud ASR,
                        # while keeping real container duration_ms probed via TinyTag/ebmlite!
                        effective_text = strip_control_chars(raw_text.strip())
                        duration_ms = probed_duration_ms if probed_duration_ms > 0 else None
                    else:
                        if gateway is None:
                            raise RuntimeError("AI ModelGatewayPort is not configured")
                        trans_out = await gateway.transcribe(
                            scope=scope,
                            payload=TranscribeInput(
                                audio_bytes=audio_bytes,
                                mime_type=audio_mime,
                                known_person_names=known_names[:1000],
                            ),
                        )
                        asr_raw = strip_control_chars(
                            trans_out.corrected_transcript.strip()
                            or trans_out.raw_transcript.strip()
                            or raw_text.strip()
                        )
                        asr_simplified = strip_leading_wake_word(
                            normalize_to_simplified_zh(asr_raw)
                        )
                        effective_text = correct_contact_homophones(asr_simplified, known_names)
                        if probed_duration_ms > 0:
                            duration_ms = probed_duration_ms
                        elif trans_out.duration_ms is not None and trans_out.duration_ms > 0:
                            duration_ms = trans_out.duration_ms
                        else:
                            duration_ms = 0

                elif source is CaptureSource.IMAGE:
                    if gateway is None:
                        raise RuntimeError("AI ModelGatewayPort is not configured")
                    img_bytes: bytes | None = None
                    img_mime: str | None = None
                    if in_memory_ephemeral_image is not None:
                        img_bytes, img_mime = in_memory_ephemeral_image
                    elif ephemeral_image_key is not None:
                        img_bytes, img_mime = await self.container.storage.get_decrypted(
                            user_id=scope.user_id,
                            dek=dek,
                            object_key=ephemeral_image_key,
                        )
                    elif image_object_key is not None:
                        img_bytes, img_mime = await self.container.storage.get_decrypted(
                            user_id=scope.user_id,
                            dek=dek,
                            object_key=image_object_key,
                        )
                    else:
                        raise RuntimeError("No screenshot image bytes available")

                    parsed_shot = await gateway.parse_screenshot(
                        scope=scope,
                        image_bytes=img_bytes,
                        mime_type=img_mime,
                        target_person_name=scoped_profile.display_name if scoped_profile else None,
                    )
                    parsed_image_kind = parsed_shot.image_kind
                    parsed_visual_summary = strip_control_chars(parsed_shot.visual_summary).strip()
                    parsed_detected_date = (
                        strip_control_chars(parsed_shot.detected_date).strip() or None
                        if parsed_shot.detected_date
                        else None
                    )
                    parsed_detected_location = (
                        strip_control_chars(parsed_shot.detected_location).strip() or None
                        if parsed_shot.detected_location
                        else None
                    )

                    if parsed_image_kind in _SILVER_FORBIDDEN_PHOTO_KINDS:
                        if scoped_profile is not None and scoped_profile.tier is Tier.SILVER:
                            resolved_evidence_meta = None
                    elif keep_original_media and image_object_key is not None:
                        ev_kind_for_silver = (
                            "chat_evidence"
                            if parsed_image_kind == "chat_screenshot"
                            else "documentary_receipt"
                        )
                        silver_doc_evidence_meta = (
                            resolved_evidence_meta
                            or build_documentary_evidence_card_meta(
                                img_bytes,
                                ingested_at=capture_created_at,
                                evidence_kind=ev_kind_for_silver,
                                mime_type=img_mime,
                            ).to_card_meta_dict()
                        )
                        if (
                            resolved_evidence_meta is None
                            and scoped_profile is not None
                            and scoped_profile.tier is Tier.SILVER
                        ):
                            resolved_evidence_meta = silver_doc_evidence_meta

                    if parsed_image_kind == "chat_screenshot":
                        screenshot_is_group = parsed_shot.is_group_chat
                        formatted = format_screenshot_bubbles(
                            parsed_shot.bubbles,
                            default_target_label=(
                                scoped_profile.display_name if scoped_profile else "对方"
                            ),
                        )
                        shot_text = strip_control_chars(
                            formatted or parsed_shot.formatted_transcript.strip()
                        )
                        if raw_text.strip() and shot_text:
                            effective_text = f"{shot_text}\n{raw_text.strip()}"
                        else:
                            effective_text = shot_text or raw_text.strip()
                        img_bytes = None
                        img_mime = None
                    else:
                        screenshot_is_group = False
                        shot_text, non_chat_llm_text = _synthesize_non_chat_image_texts(
                            parsed_shot,
                            raw_text,
                        )
                        if raw_text.strip() and shot_text:
                            effective_text = f"{raw_text.strip()}\n{shot_text}"
                        else:
                            effective_text = raw_text.strip() or shot_text
                        extract_media_bytes = img_bytes
                        extract_media_mime = img_mime
                        img_bytes = None
                elif user_edited_transcript is False and known_names and effective_text.strip():
                    effective_text = correct_contact_homophones(effective_text, known_names)

                # 2b & 2c. Parallel Independent Safety Channel (Invariant I5) + Structured Extraction
                if gateway is None:
                    raise RuntimeError("AI ModelGatewayPort is not configured")
                if not effective_text.strip():
                    raise ValueError("Empty transcript after modality ingestion")

                llm_input_text = non_chat_llm_text or effective_text
                if source is CaptureSource.CHAT and "[LEFT_BUBBLE/" not in effective_text:
                    structured_chat_msgs = extract_chat_card_messages(
                        effective_text,
                        default_target_label=(
                            scoped_profile.display_name
                            if (route_mode is RouteMode.CURRENT and scoped_profile is not None)
                            else "对方"
                        ),
                    )
                    if structured_chat_msgs:
                        bubble_text = format_chat_messages_as_bubbles(
                            structured_chat_msgs,
                            default_target_label=(
                                scoped_profile.display_name
                                if (route_mode is RouteMode.CURRENT and scoped_profile is not None)
                                else "对方"
                            ),
                        )
                        if bubble_text:
                            llm_input_text = bubble_text

                masked_for_llm = mask_hard_pii(llm_input_text).masked_text
                now_utc = self.container.clock.now()
                local_today = now_utc.astimezone(ZoneInfo(tz_name)).date()

                extract_in = ExtractRecordInput(
                    text=masked_for_llm,
                    current_date=local_today.isoformat(),
                    route_mode=route_mode.value,
                    scoped_person_id=(
                        scoped_person_id if route_mode is RouteMode.CURRENT else None
                    ),
                    scoped_person_tier=(
                        scoped_profile.tier
                        if (route_mode is RouteMode.CURRENT and scoped_profile is not None)
                        else None
                    ),
                    input_source=source.value,
                    known_persons=[
                        KnownPersonRef(
                            person_id=p.person_id,
                            display_name=p.display_name,
                            aliases=list(p.aliases),
                            tier=p.tier,
                            role_tag=p.role_tag,
                        )
                        for p in known_profiles
                    ],
                )

                async def _eval_safety() -> SafetyDecision:
                    if safety_svc is None or not effective_text.strip():
                        return SafetyDecision(category=SafetyCategory.NORMAL)
                    try:
                        return await safety_svc.evaluate(scope=scope, text=effective_text)
                    except Exception:
                        logger.warning("safety_evaluate_failed", capture_id=str(capture_id))
                        return SafetyDecision(category=SafetyCategory.NORMAL)

                safety_task = asyncio.create_task(_eval_safety())
                extract_coro = (
                    gateway.extract_record(
                        scope=scope,
                        payload=extract_in,
                        media_bytes=extract_media_bytes,
                        media_mime_type=extract_media_mime,
                    )
                    if extract_media_bytes is not None
                    else gateway.extract_record(scope=scope, payload=extract_in)
                )
                extract_task = asyncio.create_task(extract_coro)
                safety_decision = await safety_task
                extract_out, prompt_version, model_profile = await extract_task
            finally:
                if safety_task is not None and not safety_task.done():
                    safety_task.cancel()
                if extract_task is not None and not extract_task.done():
                    extract_task.cancel()
                if (safety_task is not None and not safety_task.done()) or (
                    extract_task is not None and not extract_task.done()
                ):
                    await asyncio.gather(
                        *[t for t in (safety_task, extract_task) if t is not None],
                        return_exceptions=True,
                    )
                # PIA Shield 2: IMMEDIATELY destroy ephemeral image bytes & temp object key!
                in_memory_ephemeral_image = None
                extract_media_bytes = None
                extract_media_mime = None
                if ephemeral_image_key is not None:
                    await self.container.storage.delete_object(object_key=ephemeral_image_key)

            return await self._persist_extracted_capture(
                scope=scope,
                capture_id=capture_id,
                source=source,
                route_mode=route_mode,
                scoped_person_id=scoped_person_id,
                effective_text=effective_text,
                user_raw_text=raw_text,
                duration_ms=duration_ms,
                screenshot_is_group=screenshot_is_group,
                image_kind=parsed_image_kind,
                visual_summary=parsed_visual_summary,
                detected_date=parsed_detected_date,
                detected_location=parsed_detected_location,
                safety_decision=safety_decision,
                extract_out=extract_out,
                prompt_version=prompt_version,
                model_profile=model_profile,
                evidence_meta=resolved_evidence_meta,
                silver_doc_evidence_meta=silver_doc_evidence_meta,
                idem_row_id=idem_row_id,
                idem_status_code=idem_status_code,
                response_serializer=response_serializer,
            )

        except Exception as exc:
            logger.warning(
                "capture_pipeline_fallback_to_note",
                capture_id=str(capture_id),
                exc_type=type(exc).__name__,
            )
            return await self._persist_fallback_note(
                scope=scope,
                capture_id=capture_id,
                source=source,
                route_mode=route_mode,
                scoped_person_id=scoped_person_id,
                fallback_text=effective_text or raw_text,
                duration_ms=duration_ms,
                image_kind=parsed_image_kind,
                safety_decision=safety_decision,
                evidence_meta=resolved_evidence_meta,
                silver_doc_evidence_meta=silver_doc_evidence_meta,
                idem_row_id=idem_row_id,
                idem_status_code=idem_status_code,
                response_serializer=response_serializer,
            )

    # =========================================================================
    # Transaction 2a: Normal Extracted Persistence
    # =========================================================================

    async def _persist_extracted_capture(
        self,
        *,
        scope: UserScope,
        capture_id: UUID,
        source: CaptureSource,
        route_mode: RouteMode,
        scoped_person_id: UUID | None,
        effective_text: str,
        duration_ms: int | None,
        screenshot_is_group: bool,
        safety_decision: SafetyDecision,
        extract_out: Any,
        prompt_version: str,
        model_profile: str,
        idem_row_id: UUID | None,
        idem_status_code: int,
        user_raw_text: str = "",
        image_kind: ImageKindLiteral = "chat_screenshot",
        visual_summary: str = "",
        detected_date: str | None = None,
        detected_location: str | None = None,
        evidence_meta: dict[str, Any] | None = None,
        silver_doc_evidence_meta: dict[str, Any] | None = None,
        response_serializer: Callable[[CaptureResponse], dict[str, Any]] | None = None,
    ) -> CaptureResponse:
        gate_cfg = self._gate_config()
        purged_image_keys: list[str] = []
        is_non_chat_image = source is CaptureSource.IMAGE and image_kind != "chat_screenshot"
        is_silver_forbidden_photo_kind = (
            source is CaptureSource.IMAGE and image_kind in _SILVER_FORBIDDEN_PHOTO_KINDS
        )
        is_chat_modality = source is CaptureSource.CHAT or (
            source is CaptureSource.IMAGE and image_kind == "chat_screenshot"
        )

        async with self.container.db.user_session(scope) as session:
            capture = await session.scalar(
                select(CaptureRow)
                .where(CaptureRow.id == capture_id, CaptureRow.user_id == scope.user_id)
                .with_for_update()
            )
            if capture is None:
                raise NotFoundError("Capture not found")
            if capture.status in _TERMINAL_CAPTURE_STATUSES:
                dek = await self.container.load_user_dek(session, scope)
                return self._capture_row_to_response(dek, capture)

            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            tz_name = await get_user_timezone(session, scope)
            known_profiles, person_rows_by_id = await load_known_person_profiles(
                session,
                scope=scope,
                dek=dek,
                cipher=self.container.cipher,
            )
            profiles_by_id: dict[UUID, KnownPersonProfile] = {
                p.person_id: p for p in known_profiles
            }

            effective_text = strip_control_chars(effective_text)
            raw_facts: list[ExtractedFactItem] = list(extract_out.facts)
            # Apply deterministic right-bubble / self-speaker (`我:`) filter on IMAGE, CHAT, or bubble inputs
            if (
                source in (CaptureSource.IMAGE, CaptureSource.CHAT)
                or "[RIGHT_BUBBLE/" in effective_text
            ):
                raw_facts = filter_screenshot_facts(raw_facts)

            # In group chat screenshots, speakers without explicit target verification become UNKNOWN
            normalized_facts: list[ExtractedFactItem] = []
            for f in raw_facts:
                if screenshot_is_group and f.source_speaker is SourceSpeaker.NARRATOR:
                    normalized_facts.append(
                        f.model_copy(update={"source_speaker": SourceSpeaker.UNKNOWN})
                    )
                else:
                    normalized_facts.append(f)

            candidate_hints = [
                CandidateHint(
                    mention=p.mention,
                    matched_person_id=p.matched_person_id,
                    candidate_person_ids=tuple(p.candidate_person_ids),
                    is_new_person=p.is_new_person,
                    confidence=p.confidence,
                )
                for p in extract_out.persons
            ]

            # Resolve every fact's person target deterministically
            resolved_pairs = [
                (
                    f,
                    resolve_mention_for_fact(
                        mention=f.person_mention,
                        fact_person_id_hint=f.person_id,
                        fact_content=f.content,
                        full_transcript=effective_text,
                        route_mode=route_mode,
                        scoped_person_id=scoped_person_id,
                        known_people=known_profiles,
                        candidate_hints=candidate_hints,
                    ),
                )
                for f in normalized_facts
            ]

            distinct_targets: set[str] = set()
            for _, res in resolved_pairs:
                if res.matched_person_id is not None:
                    distinct_targets.add(str(res.matched_person_id))
                elif res.is_new_person and res.mention:
                    distinct_targets.add(f"new:{normalize_mention(res.mention)}")
            utterance_multi_person = len(distinct_targets) >= 2

            # Index model-provided candidate metadata (`suggested_tier`, `suggested_role_tag`)
            candidate_meta_by_norm: dict[str, ExtractedPersonCandidate] = {}
            for pcand in extract_out.persons:
                cand_clean = normalize_to_simplified_zh(pcand.mention.strip())
                cand_norm = normalize_mention(cand_clean)
                if cand_norm and cand_norm not in candidate_meta_by_norm:
                    candidate_meta_by_norm[cand_norm] = pcand

            # Provision any newly discovered provisional persons (deduped by normalized name)
            new_persons_by_norm: dict[str, KnownPersonProfile] = {}
            newly_created_person_ids: set[UUID] = set()

            async def _provision_new_provisional_person(
                clean_display_name: str,
                normalized_key: str,
            ) -> KnownPersonProfile:
                cand_meta = candidate_meta_by_norm.get(normalized_key)
                cand_tier = cand_meta.suggested_tier if cand_meta is not None else Tier.CRYSTAL
                cand_role = (
                    strip_forbidden_dev_jargon(cand_meta.suggested_role_tag.strip())[:80]
                    if (cand_meta is not None and cand_meta.suggested_role_tag.strip())
                    else ""
                )
                p_row = await create_person_with_primary_alias(
                    session,
                    scope=scope,
                    dek=dek,
                    cipher=self.container.cipher,
                    display_name=clean_display_name,
                    tier=cand_tier,
                    state=PersonState.PROVISIONAL,
                    now=now,
                )
                if cand_role:
                    p_row.role_tag_enc = self.container.cipher.encrypt_str(
                        dek,
                        cand_role,
                        user_id=scope.user_id,
                        table="persons",
                        column="role_tag_enc",
                        row_id=p_row.id,
                    )
                    await session.flush()
                person_rows_by_id[p_row.id] = p_row
                profile = KnownPersonProfile(
                    person_id=p_row.id,
                    display_name=clean_display_name,
                    aliases=(clean_display_name,),
                    tier=cand_tier,
                    state=PersonState.PROVISIONAL,
                    role_tag=cand_role,
                    monogram=p_row.monogram,
                )
                profiles_by_id[p_row.id] = profile
                new_persons_by_norm[normalized_key] = profile
                newly_created_person_ids.add(p_row.id)
                return profile

            for _, res in resolved_pairs:
                if res.is_new_person and not is_descriptive_non_name_phrase(res.mention):
                    clean_mention = normalize_to_simplified_zh(res.mention.strip())
                    norm_name = normalize_mention(clean_mention)
                    if norm_name and norm_name not in new_persons_by_norm:
                        await _provision_new_provisional_person(clean_mention, norm_name)

            # Organ-1 v2: Preserve multi-person suggested new people directly from structured
            # `ExtractRecordOutput` (`suggest_new_persons` & `persons`) — ZERO co-actor regex scraping!
            if route_mode is RouteMode.GLOBAL:
                extra_new_candidates: list[str] = []
                raw_suggest_plural = getattr(extract_out, "suggest_new_persons", None)
                if isinstance(raw_suggest_plural, list | tuple):
                    extra_new_candidates.extend(
                        str(x).strip() for x in raw_suggest_plural if str(x).strip()
                    )
                if extract_out.suggest_new_person:
                    extra_new_candidates.append(str(extract_out.suggest_new_person).strip())
                for pcand in getattr(extract_out, "persons", ()):
                    if (
                        getattr(pcand, "is_new_person", False)
                        or (
                            getattr(pcand, "matched_person_id", None) is None
                            and not getattr(pcand, "candidate_person_ids", ())
                        )
                    ) and getattr(pcand, "mention", None):
                        extra_new_candidates.append(str(pcand.mention).strip())

                for raw_cand in extra_new_candidates:
                    s_name = normalize_to_simplified_zh(raw_cand.strip())
                    if (
                        not s_name
                        or is_non_person_stopword_mention(s_name)
                        or is_descriptive_non_name_phrase(s_name)
                    ):
                        continue
                    norm_cand = normalize_mention(s_name)
                    if not norm_cand or norm_cand in new_persons_by_norm:
                        continue
                    if any(kp.matches_exact(norm_cand) for kp in known_profiles):
                        continue
                    if find_homophone_or_fuzzy_profiles(s_name, known_profiles):
                        continue

                    await _provision_new_provisional_person(s_name, norm_cand)

            # Group facts into:
            # (A) Resolved person groups: OrderedDict[UUID, list[tuple[ExtractedFactItem, MentionResolution]]]
            # (B) Ambiguous groups: OrderedDict[tuple[str, tuple[UUID, ...]], list[ExtractedFactItem]]
            person_groups: OrderedDict[UUID, list[tuple[ExtractedFactItem, Any]]] = OrderedDict()
            ambiguous_groups: OrderedDict[tuple[str, tuple[UUID, ...]], list[ExtractedFactItem]] = (
                OrderedDict()
            )

            for f_item, res in resolved_pairs:
                if res.is_new_person and not is_descriptive_non_name_phrase(res.mention):
                    norm_name = normalize_mention(normalize_to_simplified_zh(res.mention.strip()))
                    new_prof = new_persons_by_norm.get(norm_name)
                    if new_prof is not None:
                        person_groups.setdefault(new_prof.person_id, []).append((f_item, res))
                    else:
                        amb_key = ("", res.candidate_person_ids)
                        ambiguous_groups.setdefault(amb_key, []).append(f_item)
                elif res.matched_person_id is not None:
                    person_groups.setdefault(res.matched_person_id, []).append((f_item, res))
                else:
                    clean_amb_mention = (
                        "" if is_descriptive_non_name_phrase(res.mention) else (res.mention or "")
                    )
                    amb_key = (clean_amb_mention, res.candidate_person_ids)
                    ambiguous_groups.setdefault(amb_key, []).append(f_item)

            # Ensure every newly discovered person (including 0-fact co-actors like `陈默`) gets a
            # RecordRow + CaptureSplitDto + `new_person_confirm` InboxItemRow!
            for new_pid in newly_created_person_ids:
                person_groups.setdefault(new_pid, [])

            # UX-P0-01: Ensure scoped_person gets a 0-fact slip ONLY in `RouteMode.CURRENT`
            # (NEVER inject phantom duplicates onto activePersonId during `RouteMode.GLOBAL`!)
            if (
                route_mode is RouteMode.CURRENT
                and scoped_person_id is not None
                and scoped_person_id in profiles_by_id
                and scoped_person_id not in person_groups
                and not ambiguous_groups
            ):
                person_groups[scoped_person_id] = []
            elif not person_groups and not ambiguous_groups:
                # Global casual note without structured facts: match mentioned known people cleanly
                hit_known = [
                    p
                    for p in known_profiles
                    if any(s in effective_text for s in p.all_surface_forms() if s)
                ]
                if len(hit_known) == 1:
                    person_groups[hit_known[0].person_id] = []
                elif len(hit_known) >= 2:
                    # Distinguish 2+ distinct unambiguously named friends ("今晚和老周、大壮、阿宁吃火锅")
                    # from a single shared homonym alias ("老陈" matching 陈明 + 陈叔)
                    unambig_hits = [
                        p
                        for p in hit_known
                        if any(
                            s in effective_text
                            and sum(
                                1
                                for other in known_profiles
                                if normalize_mention(s)
                                in {normalize_mention(os) for os in other.all_surface_forms()}
                            )
                            == 1
                            for s in p.all_surface_forms()
                            if len(s) >= 2
                        )
                    ]
                    if len(unambig_hits) >= 2:
                        for p in unambig_hits:
                            person_groups[p.person_id] = []
                    else:
                        cand_tuple = tuple(p.person_id for p in hit_known)
                        ambiguous_groups[("", cand_tuple)] = []
                elif effective_text.strip() or capture.audio_object_key or capture.image_object_key:
                    non_silver_cands = tuple(
                        p.person_id for p in known_profiles if p.tier is not Tier.SILVER
                    )
                    cand_tuple = non_silver_cands or tuple(p.person_id for p in known_profiles)
                    ambiguous_groups[("", cand_tuple)] = []

            if (len(person_groups) + len(ambiguous_groups)) >= 2:
                utterance_multi_person = True

            parsed_chat_messages = (
                extract_chat_card_messages(effective_text) if is_chat_modality else []
            )
            record_kind = self._determine_record_kind(
                source,
                capture,
                has_chat_messages=bool(parsed_chat_messages),
            )
            media_key = capture.audio_object_key or capture.image_object_key
            scoped_prof_for_silver = (
                profiles_by_id.get(scoped_person_id)
                if (route_mode is RouteMode.CURRENT and scoped_person_id is not None)
                else None
            )
            is_silver_scoped_forbidden_photo = bool(
                is_silver_forbidden_photo_kind
                and scoped_prof_for_silver is not None
                and scoped_prof_for_silver.tier is Tier.SILVER
            )
            silver_purged_image = is_silver_scoped_forbidden_photo
            if is_silver_scoped_forbidden_photo:
                evidence_meta = None
                media_key = capture.audio_object_key
                if record_kind is RecordKind.PHOTO:
                    record_kind = RecordKind.NOTE
            image_key_retained = False

            splits: list[CaptureSplitDto] = []
            inbox_item_ids: list[UUID] = []
            pending_fact_count = 0
            matched_highlight_names: set[str] = set()
            total_person_buckets = len(person_groups) + len(ambiguous_groups)
            clean_spoken_narrative = _sanitize_narrative_prose(
                strip_leading_wake_word(effective_text)
            )

            # -----------------------------------------------------------------
            # Persist per-person RecordRow + FactRow + InboxItemRow + ReminderRow
            # -----------------------------------------------------------------
            for pid, fact_entries in person_groups.items():
                p_prof = profiles_by_id[pid]
                matched_highlight_names.add(p_prof.display_name)
                for surf in p_prof.all_surface_forms():
                    if surf and surf in effective_text:
                        matched_highlight_names.add(surf)

                is_cross_in_current = bool(
                    fact_entries and all(r.is_cross_person_in_scoped_mode for _, r in fact_entries)
                )

                # Evaluate GatePolicy for every fact of this person first so we know RecordReviewState
                calibrator = self._calibrator()
                evaluated_facts: list[tuple[ExtractedFactItem, Any, bool, float]] = []
                for f_item, res in fact_entries:
                    matched_highlight_names.update(
                        [f_item.person_mention]
                        if f_item.person_mention and f_item.person_mention in effective_text
                        else []
                    )
                    pol_flip = False
                    if p_prof.state is PersonState.ACTIVE:
                        pol_flip = await check_polarity_flip_for_person(
                            session,
                            scope=scope,
                            person_id=pid,
                            fact_type=f_item.fact_type,
                            polarity=f_item.polarity,
                            content=f_item.content,
                            dek=dek,
                            cipher=self.container.cipher,
                        )

                    calibrated_conf = calibrator.calibrate(f_item.confidence)
                    if res.is_cross_person_in_scoped_mode:
                        # Cross-person mention inside `route_mode == "current"` MUST go pending!
                        gate_in = GateInput(
                            fact_type=f_item.fact_type,
                            confidence=calibrated_conf,
                            candidate_count=1,
                            multi_person=True,
                            scoped_locked=False,
                            clause_person_unambiguous=False,
                            is_venting=bool(extract_out.is_venting_or_irony),
                            tier=p_prof.tier,
                            person_state=p_prof.state,
                            source_speaker=f_item.source_speaker,
                            polarity_flipped=pol_flip,
                            extraction_ok=True,
                        )
                    else:
                        gate_in = GateInput(
                            fact_type=f_item.fact_type,
                            confidence=calibrated_conf,
                            candidate_count=1,
                            multi_person=utterance_multi_person
                            or (not res.clause_person_unambiguous),
                            scoped_locked=res.scoped_locked,
                            clause_person_unambiguous=res.clause_person_unambiguous,
                            is_venting=bool(extract_out.is_venting_or_irony),
                            tier=p_prof.tier,
                            person_state=p_prof.state,
                            source_speaker=f_item.source_speaker,
                            polarity_flipped=pol_flip,
                            extraction_ok=True,
                        )
                    decision = decide_gate(gate_in, gate_cfg, now=now)
                    evaluated_facts.append((f_item, decision, pol_flip, calibrated_conf))

                # Determine RecordReviewState
                if is_cross_in_current:
                    rec_review_state = RecordReviewState.HELD
                elif evaluated_facts and all(
                    dec.record_review_state is RecordReviewState.HELD
                    for _, dec, _, _ in evaluated_facts
                ):
                    rec_review_state = RecordReviewState.HELD
                elif (
                    not evaluated_facts
                    and bool(extract_out.is_venting_or_irony)
                    and p_prof.tier is Tier.GOLD
                ):
                    rec_review_state = RecordReviewState.HELD
                else:
                    rec_review_state = RecordReviewState.NORMAL

                # Organ-1 v2 (`person_journals` First): Resolve warm first-person journal card directly
                # from `extract_out.person_journals`, falling back to `clean_spoken_narrative` only when absent!
                raw_contents = [
                    strip_forbidden_dev_jargon(f_item.content)
                    for f_item, _, _, _ in evaluated_facts
                    if f_item.content.strip()
                ]
                person_msgs = (
                    extract_chat_card_messages(
                        effective_text,
                        default_target_label=p_prof.display_name,
                    )
                    if is_chat_modality
                    else []
                )
                target_norm_forms = {
                    normalize_mention(normalize_to_simplified_zh(s))
                    for s in p_prof.all_surface_forms()
                    if s
                }
                for f_item, _, _, _ in evaluated_facts:
                    if f_item.person_mention:
                        norm_fm = normalize_mention(
                            normalize_to_simplified_zh(f_item.person_mention.strip())
                        )
                        if norm_fm:
                            target_norm_forms.add(norm_fm)

                matched_journal: ExtractedPersonJournal | None = next(
                    (
                        j_item
                        for j_item in extract_out.person_journals
                        if j_item.person_id is not None and j_item.person_id == pid
                    ),
                    None,
                )
                if matched_journal is None:
                    matched_journal = next(
                        (
                            j_item
                            for j_item in extract_out.person_journals
                            if j_item.person_id is None
                            and normalize_mention(
                                normalize_to_simplified_zh(j_item.person_mention.strip())
                            )
                            in target_norm_forms
                        ),
                        None,
                    )
                if (
                    matched_journal is None
                    and total_person_buckets == 1
                    and len(extract_out.person_journals) == 1
                    and route_mode is RouteMode.CURRENT
                    and scoped_person_id == pid
                    and extract_out.person_journals[0].person_id in (None, pid)
                ):
                    matched_journal = extract_out.person_journals[0]

                journal_body_clean = (
                    _sanitize_narrative_prose(matched_journal.journal_body)
                    if matched_journal is not None
                    else ""
                )
                journal_title_clean = (
                    strip_forbidden_dev_jargon(matched_journal.card_title.strip())
                    if matched_journal is not None
                    else ""
                )

                if journal_body_clean and not (is_chat_modality and person_msgs):
                    slip_body = journal_body_clean
                elif is_chat_modality:
                    if person_msgs:
                        slip_body = (
                            _sanitize_narrative_prose(
                                " / ".join(
                                    f"{m['from']}：{_sanitize_narrative_prose(str(m['text']))}"
                                    for m in person_msgs[:6]
                                    if str(m.get("text") or "").strip()
                                )
                            )
                            or journal_body_clean
                            or clean_spoken_narrative
                        )
                    elif (
                        "[LEFT_BUBBLE" not in effective_text
                        and "[RIGHT_BUBBLE" not in effective_text
                    ):
                        slip_body = (
                            clean_spoken_narrative
                            if total_person_buckets <= 1
                            else _extract_multi_person_narrative_slice(
                                clean_spoken_narrative,
                                target_profile=p_prof,
                                all_profiles=list(profiles_by_id.values()),
                                fact_mentions=[
                                    f_item.person_mention
                                    for f_item, _, _, _ in evaluated_facts
                                    if f_item.person_mention
                                ],
                                fallback_facts=raw_contents,
                            )
                        ) or _join_facts_as_natural_prose(raw_contents)
                    else:
                        slip_body = (
                            _join_facts_as_natural_prose(raw_contents) or clean_spoken_narrative
                        )
                elif total_person_buckets <= 1:
                    slip_body = clean_spoken_narrative or _join_facts_as_natural_prose(raw_contents)
                else:
                    slip_body = _extract_multi_person_narrative_slice(
                        clean_spoken_narrative,
                        target_profile=p_prof,
                        all_profiles=list(profiles_by_id.values()),
                        fact_mentions=[
                            f_item.person_mention
                            for f_item, _, _, _ in evaluated_facts
                            if f_item.person_mention
                        ],
                        fallback_facts=raw_contents,
                    ) or _join_facts_as_natural_prose(raw_contents)

                first_title = next(
                    (
                        strip_forbidden_dev_jargon(f_item.title)
                        for f_item, _, _, _ in evaluated_facts
                        if f_item.title.strip()
                    ),
                    "",
                )
                slip_tag = build_natural_slip_tag(journal_title_clean or first_title, slip_body)

                rec_id = new_id()
                person_record_kind = record_kind
                person_media_key = media_key
                person_evidence_meta = evidence_meta

                if p_prof.tier is Tier.SILVER:
                    if is_silver_forbidden_photo_kind:
                        is_silver_doc_evidence = False
                        person_evidence_meta = None
                        person_media_key = capture.audio_object_key
                        silver_purged_image = True
                        if person_record_kind is RecordKind.PHOTO:
                            person_record_kind = RecordKind.NOTE
                    else:
                        if person_evidence_meta is None and silver_doc_evidence_meta is not None:
                            person_evidence_meta = silver_doc_evidence_meta
                        is_silver_doc_evidence = bool(
                            person_evidence_meta is not None
                            or (
                                source is CaptureSource.IMAGE
                                and capture.keep_original_media
                                and capture.image_object_key
                            )
                        )
                        if person_record_kind is RecordKind.PHOTO:
                            person_record_kind = (
                                RecordKind.CHAT if parsed_chat_messages else RecordKind.NOTE
                            )
                            if not is_silver_doc_evidence:
                                person_media_key = None
                else:
                    is_silver_doc_evidence = False

                if capture.image_object_key and person_media_key == capture.image_object_key:
                    image_key_retained = True

                person_card_meta: dict[str, Any] = {}
                if person_record_kind is RecordKind.CHAT:
                    chat_summary = ("；".join(raw_contents)[:160]) if raw_contents else ""
                    person_card_meta = {
                        "sourceApp": "wechat",
                        "summary": chat_summary,
                        "messages": person_msgs or parsed_chat_messages,
                    }
                elif person_record_kind is RecordKind.VOICE:
                    segs = split_voice_segments(slip_body)
                    if segs:
                        person_card_meta = {"segments": segs}
                elif person_record_kind is RecordKind.PHOTO:
                    if parsed_chat_messages:
                        chat_summary = ("；".join(raw_contents)[:160]) if raw_contents else ""
                        person_card_meta = {
                            "sourceApp": "wechat",
                            "summary": chat_summary,
                            "messages": parsed_chat_messages,
                        }
                    else:
                        if user_raw_text.strip():
                            back_text_candidate = user_raw_text.strip()
                        elif is_non_chat_image:
                            back_text_candidate = (
                                visual_summary.strip() or slip_body or effective_text.strip()
                            )
                        else:
                            back_text_candidate = effective_text.strip() or slip_body
                        parsed_detected_hint = _parse_detected_date_hint(detected_date)
                        ticket_captured_at: date | datetime = (
                            parsed_detected_hint
                            if parsed_detected_hint is not None
                            else now.astimezone(ZoneInfo(tz_name))
                        )
                        ticket_meta = build_photo_ticket_metadata(
                            tier=p_prof.tier,
                            captured_at=ticket_captured_at,
                            location=(detected_location or "").strip(),
                            media_type="photo",
                            paired_back_text=strip_forbidden_dev_jargon(back_text_candidate),
                            source_capture_id=str(capture.id),
                            input_modality="photo_upload",
                        )
                        if ticket_meta is not None:
                            person_card_meta = ticket_meta.to_card_meta_dict()

                active_msgs = person_msgs or parsed_chat_messages
                detected_amount = next(
                    (
                        float(m["amountCny"])
                        for m in active_msgs
                        if isinstance(m.get("amountCny"), int | float)
                    ),
                    None,
                )
                if detected_amount is None:
                    detected_amount = extract_transfer_amount_cny(slip_body)
                if detected_amount is not None and detected_amount > 0:
                    person_card_meta.setdefault("amountCny", detected_amount)

                if person_evidence_meta is not None and (
                    is_silver_doc_evidence or person_evidence_meta.get("isEvidence")
                ):
                    person_card_meta.update(person_evidence_meta)

                if any(dec.inline_review_hint for _, dec, _, _ in evaluated_facts):
                    person_card_meta.setdefault("horvitzBand", "silent_annotate")

                card_meta_enc = (
                    self.container.cipher.encrypt_json(
                        dek,
                        person_card_meta,
                        user_id=scope.user_id,
                        table="records",
                        column="card_meta_enc",
                        row_id=rec_id,
                    )
                    if person_card_meta
                    else None
                )

                record_row = RecordRow(
                    id=rec_id,
                    user_id=scope.user_id,
                    person_id=pid,
                    capture_id=capture.id,
                    kind=person_record_kind.value,
                    title_enc=self.container.cipher.encrypt_str(
                        dek,
                        slip_tag,
                        user_id=scope.user_id,
                        table="records",
                        column="title_enc",
                        row_id=rec_id,
                    ),
                    body_enc=self.container.cipher.encrypt_str(
                        dek,
                        slip_body,
                        user_id=scope.user_id,
                        table="records",
                        column="body_enc",
                        row_id=rec_id,
                    ),
                    snippet_enc=self.container.cipher.encrypt_str(
                        dek,
                        slip_body[:60],
                        user_id=scope.user_id,
                        table="records",
                        column="snippet_enc",
                        row_id=rec_id,
                    ),
                    card_meta_enc=card_meta_enc,
                    media_object_key=person_media_key,
                    audio_duration_ms=(
                        duration_ms if person_record_kind is RecordKind.VOICE else None
                    ),
                    happened_on=now.astimezone(ZoneInfo(tz_name)).date(),
                    pinned=True,
                    review_state=rec_review_state.value,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(record_row)
                await session.flush()

                if not is_cross_in_current:
                    splits.append(
                        CaptureSplitDto(
                            person_id=pid,
                            person_name=p_prof.display_name,
                            tier=p_prof.tier,
                            is_new_person=pid in newly_created_person_ids,
                            material_id=rec_id,
                            kind=person_record_kind,
                            tag=slip_tag,
                            dur=format_duration_mmss(duration_ms),
                            body=slip_body,
                        )
                    )

                pending_by_inbox_kind: dict[InboxItemKind, list[FactRow]] = defaultdict(list)
                fact_reminder_prefs_by_id: dict[UUID, dict[str, Any]] = {}
                tz_obj = ZoneInfo(tz_name)
                local_now = now.astimezone(tz_obj)

                for f_item, decision, _, calibrated_conf in evaluated_facts:
                    clean_fact_content = strip_forbidden_dev_jargon(f_item.content)
                    if not clean_fact_content:
                        continue
                    fact_id = new_id()
                    has_explicit_remind = "should_remind" in f_item.model_fields_set
                    if has_explicit_remind:
                        fact_reminder_prefs_by_id[fact_id] = {
                            "shouldRemind": bool(f_item.should_remind),
                            "recurrence": f_item.reminder_recurrence,
                        }
                    parsed_tdate = _safe_parse_iso_date(f_item.trigger_date)
                    colloquial_dt: datetime | None = None
                    if (not has_explicit_remind or f_item.should_remind) and f_item.fact_type in (
                        FactType.DATE,
                        FactType.PROMISE,
                    ):
                        colloquial_dt = resolve_chinese_colloquial_time(
                            clean_fact_content,
                            reference_now=local_now,
                        )
                        if colloquial_dt is None and len(evaluated_facts) == 1:
                            colloquial_dt = resolve_chinese_colloquial_time(
                                effective_text,
                                reference_now=local_now,
                            )
                        if (
                            parsed_tdate is None
                            and not f_item.is_lunar
                            and colloquial_dt is not None
                        ):
                            parsed_tdate = colloquial_dt.date()

                    fact_row = FactRow(
                        id=fact_id,
                        user_id=scope.user_id,
                        person_id=pid,
                        record_id=rec_id,
                        capture_id=capture.id,
                        type=f_item.fact_type.value,
                        polarity=f_item.polarity.value,
                        time_status=f_item.time_status.value,
                        source_speaker=f_item.source_speaker.value,
                        content_enc=self.container.cipher.encrypt_str(
                            dek,
                            clean_fact_content,
                            user_id=scope.user_id,
                            table="facts",
                            column="content_enc",
                            row_id=fact_id,
                        ),
                        trigger_date=parsed_tdate,
                        is_lunar=f_item.is_lunar,
                        lunar_month=f_item.lunar_month,
                        lunar_day=f_item.lunar_day,
                        lunar_is_leap_month=False,
                        status=decision.status.value,
                        pending_reason=(
                            decision.pending_reason.value if decision.pending_reason else None
                        ),
                        confidence=calibrated_conf,
                        created_by=CreatedBy.AI.value,
                        valid_at=now,
                        prompt_version=prompt_version,
                        version=1,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(fact_row)
                    await session.flush()

                    if decision.is_confirmed:
                        await apply_bitemporal_supersession_for_fact(
                            session,
                            scope=scope,
                            dek=dek,
                            cipher=self.container.cipher,
                            new_fact=fact_row,
                            new_fact_content=clean_fact_content,
                            now=now,
                        )
                    else:
                        pending_fact_count += 1
                        ikind = decision.inbox_kind or InboxItemKind.FACT_CONFIRM
                        pending_by_inbox_kind[ikind].append(fact_row)

                    has_lunar_anchor = bool(
                        f_item.is_lunar
                        and f_item.lunar_month is not None
                        and f_item.lunar_day is not None
                    )
                    if has_explicit_remind:
                        if f_item.should_remind and (parsed_tdate is not None or has_lunar_anchor):
                            await upsert_reminder_for_fact(
                                session,
                                scope=scope,
                                dek=dek,
                                cipher=self.container.cipher,
                                fact=fact_row,
                                fact_content=clean_fact_content,
                                desired_status=(
                                    ReminderStatus.ACTIVE
                                    if decision.is_confirmed
                                    else ReminderStatus.PROPOSED
                                ),
                                now=now,
                                tz_name=tz_name,
                                explicit_recurrence=f_item.reminder_recurrence,
                            )
                    else:
                        # Legacy fallback when ExtractedFactItem was constructed without should_remind
                        is_future_event_or_wish = bool(
                            f_item.fact_type in (FactType.EVENT, FactType.WISH)
                            and parsed_tdate is not None
                            and parsed_tdate > local_now.date()
                        )
                        if (
                            f_item.fact_type in (FactType.DATE, FactType.PROMISE)
                            or is_future_event_or_wish
                        ):
                            parsed_due_at: datetime | None = (
                                colloquial_dt
                                if colloquial_dt is not None
                                else (
                                    datetime(
                                        parsed_tdate.year,
                                        parsed_tdate.month,
                                        parsed_tdate.day,
                                        9,
                                        0,
                                        tzinfo=tz_obj,
                                    )
                                    if parsed_tdate is not None
                                    else (local_now if has_lunar_anchor else None)
                                )
                            )
                            if is_future_event_or_wish or is_actionable_commitment(
                                clean_fact_content,
                                parsed_due_at=parsed_due_at,
                            ):
                                await upsert_reminder_for_fact(
                                    session,
                                    scope=scope,
                                    dek=dek,
                                    cipher=self.container.cipher,
                                    fact=fact_row,
                                    fact_content=clean_fact_content,
                                    desired_status=(
                                        ReminderStatus.ACTIVE
                                        if decision.is_confirmed
                                        else ReminderStatus.PROPOSED
                                    ),
                                    now=now,
                                    tz_name=tz_name,
                                )

                # Create InboxItemRow(s) for pending facts (or new provisional person with 0 facts / venting note)
                if (
                    pid in newly_created_person_ids
                    and InboxItemKind.NEW_PERSON_CONFIRM not in pending_by_inbox_kind
                ):
                    pending_by_inbox_kind[InboxItemKind.NEW_PERSON_CONFIRM] = []
                elif (
                    not evaluated_facts
                    and rec_review_state is RecordReviewState.HELD
                    and p_prof.tier is Tier.GOLD
                ):
                    pending_by_inbox_kind[InboxItemKind.VENTING_HOLD] = []

                for ikind, p_facts in pending_by_inbox_kind.items():
                    inbox_id = new_id()
                    expires_at = (
                        now + timedelta(hours=self.container.settings.venting_hold_expiry_hours)
                        if ikind is InboxItemKind.VENTING_HOLD
                        else None
                    )
                    payload_obj: dict[str, Any] = {
                        "summary": slip_body[:160],
                        "mention": p_prof.display_name,
                    }
                    if ikind is InboxItemKind.NEW_PERSON_CONFIRM or pid in newly_created_person_ids:
                        payload_obj["suggestedTier"] = p_prof.tier.value
                        payload_obj["suggestedRoleTag"] = p_prof.role_tag
                    inbox_rem_prefs = {
                        str(f.id): fact_reminder_prefs_by_id[f.id]
                        for f in p_facts
                        if f.id in fact_reminder_prefs_by_id
                    }
                    if inbox_rem_prefs:
                        payload_obj["factReminderPrefs"] = inbox_rem_prefs
                    inbox_row = InboxItemRow(
                        id=inbox_id,
                        user_id=scope.user_id,
                        person_id=pid,
                        capture_id=capture.id,
                        record_id=rec_id,
                        kind=ikind.value,
                        status=InboxItemStatus.OPEN.value,
                        fact_ids=[f.id for f in p_facts],
                        candidate_person_ids=[pid],
                        payload_enc=self.container.cipher.encrypt_json(
                            dek,
                            payload_obj,
                            user_id=scope.user_id,
                            table="inbox_items",
                            column="payload_enc",
                            row_id=inbox_id,
                        ),
                        expires_at=expires_at,
                        created_at=now,
                    )
                    session.add(inbox_row)
                    inbox_item_ids.append(inbox_id)

            # -----------------------------------------------------------------
            # Persist Ambiguous Person Disambiguation Groups (held until resolved!)
            # -----------------------------------------------------------------
            for (amb_mention, cand_ids), amb_facts in ambiguous_groups.items():
                if amb_mention and amb_mention in effective_text:
                    matched_highlight_names.add(amb_mention)

                amb_norm = (
                    normalize_mention(normalize_to_simplified_zh(amb_mention.strip()))
                    if amb_mention
                    else ""
                )
                matched_amb_journal = next(
                    (
                        j
                        for j in extract_out.person_journals
                        if j.person_id is None
                        and amb_norm
                        and normalize_mention(normalize_to_simplified_zh(j.person_mention.strip()))
                        == amb_norm
                    ),
                    None,
                )
                amb_journal_body = (
                    _sanitize_narrative_prose(matched_amb_journal.journal_body)
                    if matched_amb_journal is not None
                    else ""
                )
                amb_journal_title = (
                    strip_forbidden_dev_jargon(matched_amb_journal.card_title.strip())
                    if matched_amb_journal is not None
                    else ""
                )

                amb_previews = [
                    strip_forbidden_dev_jargon(f_item.content)
                    for f_item in amb_facts
                    if strip_forbidden_dev_jargon(f_item.content)
                ]
                amb_body = (
                    amb_journal_body
                    or ("；".join(amb_previews) if amb_previews else "")
                    or strip_forbidden_dev_jargon(effective_text)
                    or "待确认手札"
                )
                first_amb_title = next(
                    (
                        strip_forbidden_dev_jargon(f_item.title)
                        for f_item in amb_facts
                        if f_item.title.strip()
                    ),
                    "",
                )
                amb_tag = build_natural_slip_tag(amb_journal_title or first_amb_title, amb_body)

                if cand_ids:
                    holder_person_id = cand_ids[0]
                else:
                    placeholder = await get_or_create_unassigned_placeholder(
                        session,
                        scope=scope,
                        dek=dek,
                        cipher=self.container.cipher,
                        now=now,
                    )
                    holder_person_id = placeholder.id

                holder_prof = profiles_by_id.get(holder_person_id)
                amb_kind = record_kind
                amb_media_key = media_key
                if holder_prof is not None and holder_prof.tier is Tier.SILVER:
                    if is_silver_forbidden_photo_kind:
                        amb_kind = RecordKind.NOTE
                        amb_media_key = capture.audio_object_key
                        silver_purged_image = True
                    elif amb_kind is RecordKind.PHOTO:
                        amb_kind = RecordKind.CHAT if parsed_chat_messages else RecordKind.NOTE
                if capture.image_object_key and amb_media_key == capture.image_object_key:
                    image_key_retained = True

                amb_rec_id = new_id()
                amb_rec_row = RecordRow(
                    id=amb_rec_id,
                    user_id=scope.user_id,
                    person_id=holder_person_id,
                    capture_id=capture.id,
                    kind=amb_kind.value,
                    title_enc=self.container.cipher.encrypt_str(
                        dek,
                        amb_tag,
                        user_id=scope.user_id,
                        table="records",
                        column="title_enc",
                        row_id=amb_rec_id,
                    ),
                    body_enc=self.container.cipher.encrypt_str(
                        dek,
                        amb_body,
                        user_id=scope.user_id,
                        table="records",
                        column="body_enc",
                        row_id=amb_rec_id,
                    ),
                    snippet_enc=self.container.cipher.encrypt_str(
                        dek,
                        amb_body[:60],
                        user_id=scope.user_id,
                        table="records",
                        column="snippet_enc",
                        row_id=amb_rec_id,
                    ),
                    media_object_key=amb_media_key,
                    audio_duration_ms=duration_ms if amb_kind is RecordKind.VOICE else None,
                    happened_on=now.astimezone(ZoneInfo(tz_name)).date(),
                    pinned=True,
                    review_state=RecordReviewState.HELD.value,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(amb_rec_row)
                await session.flush()

                created_amb_fact_ids: list[UUID] = []
                amb_rem_prefs: dict[str, dict[str, Any]] = {}
                for f_item in amb_facts:
                    clean_c = strip_forbidden_dev_jargon(f_item.content)
                    if not clean_c:
                        continue
                    fid = new_id()
                    if "should_remind" in f_item.model_fields_set:
                        amb_rem_prefs[str(fid)] = {
                            "shouldRemind": bool(f_item.should_remind),
                            "recurrence": f_item.reminder_recurrence,
                        }
                    f_row = FactRow(
                        id=fid,
                        user_id=scope.user_id,
                        person_id=None,
                        record_id=amb_rec_id,
                        capture_id=capture.id,
                        type=f_item.fact_type.value,
                        polarity=f_item.polarity.value,
                        time_status=f_item.time_status.value,
                        source_speaker=f_item.source_speaker.value,
                        content_enc=self.container.cipher.encrypt_str(
                            dek,
                            clean_c,
                            user_id=scope.user_id,
                            table="facts",
                            column="content_enc",
                            row_id=fid,
                        ),
                        trigger_date=_safe_parse_iso_date(f_item.trigger_date),
                        is_lunar=f_item.is_lunar,
                        lunar_month=f_item.lunar_month,
                        lunar_day=f_item.lunar_day,
                        lunar_is_leap_month=False,
                        status=FactStatus.PENDING.value,
                        pending_reason=PendingReason.AMBIGUOUS_PERSON.value,
                        confidence=f_item.confidence,
                        created_by=CreatedBy.AI.value,
                        valid_at=now,
                        prompt_version=prompt_version,
                        version=1,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(f_row)
                    created_amb_fact_ids.append(fid)
                    pending_fact_count += 1

                inbox_id = new_id()
                amb_payload_obj: dict[str, Any] = {
                    "summary": amb_body[:160],
                    "mention": amb_mention or None,
                }
                if amb_rem_prefs:
                    amb_payload_obj["factReminderPrefs"] = amb_rem_prefs
                amb_inbox_kind = (
                    InboxItemKind.PERSON_DISAMBIGUATION
                    if (cand_ids or known_profiles)
                    else InboxItemKind.FACT_CONFIRM
                )
                session.add(
                    InboxItemRow(
                        id=inbox_id,
                        user_id=scope.user_id,
                        person_id=None,
                        capture_id=capture.id,
                        record_id=amb_rec_id,
                        kind=amb_inbox_kind.value,
                        status=InboxItemStatus.OPEN.value,
                        fact_ids=created_amb_fact_ids,
                        candidate_person_ids=list(cand_ids),
                        payload_enc=self.container.cipher.encrypt_json(
                            dek,
                            amb_payload_obj,
                            user_id=scope.user_id,
                            table="inbox_items",
                            column="payload_enc",
                            row_id=inbox_id,
                        ),
                        created_at=now,
                    )
                )
                inbox_item_ids.append(inbox_id)

            if silver_purged_image and not image_key_retained:
                if capture.image_object_key:
                    purged_image_keys.append(capture.image_object_key)
                    capture.image_object_key = None
                capture.keep_original_media = False

            await session.flush()

            # Build XSS-safe transcriptHtml
            transcript_html = build_transcript_html(effective_text, matched_highlight_names)
            total_pending = max(pending_fact_count, len(inbox_item_ids))
            final_status = (
                CaptureStatus.NEEDS_REVIEW if total_pending > 0 else CaptureStatus.COMPLETED
            )
            completed_at = self.container.clock.now()
            undo_deadline = completed_at + timedelta(seconds=gate_cfg.undo_window_seconds)
            crisis_dto = (
                CrisisCardDto.from_contract(safety_decision.crisis_card)
                if safety_decision.crisis_card is not None
                else None
            )

            summary_blob = {
                "splits": [s.model_dump(mode="json", by_alias=True) for s in splits],
                "pendingCount": total_pending,
                "inboxItemIds": [str(iid) for iid in inbox_item_ids],
                "crisisCard": (
                    crisis_dto.model_dump(mode="json", by_alias=True)
                    if crisis_dto is not None
                    else None
                ),
            }

            capture.status = final_status.value
            capture.duration_ms = duration_ms
            capture.safety_category = safety_decision.category.value
            capture.prompt_version = prompt_version
            capture.model_profile = model_profile
            capture.undo_deadline = undo_deadline
            capture.completed_at = completed_at
            capture.transcript_enc = self.container.cipher.encrypt_str(
                dek,
                effective_text,
                user_id=scope.user_id,
                table="captures",
                column="transcript_enc",
                row_id=capture.id,
            )
            capture.transcript_marked_enc = self.container.cipher.encrypt_str(
                dek,
                transcript_html,
                user_id=scope.user_id,
                table="captures",
                column="transcript_marked_enc",
                row_id=capture.id,
            )
            capture.splits_summary_enc = self.container.cipher.encrypt_json(
                dek,
                summary_blob,
                user_id=scope.user_id,
                table="captures",
                column="splits_summary_enc",
                row_id=capture.id,
            )
            await session.flush()

            resp = CaptureResponse(
                capture_id=capture.id,
                source=source,
                route_mode=route_mode,
                scoped_person_id=scoped_person_id,
                status=final_status,
                transcript=effective_text,
                transcript_html=transcript_html,
                splits=splits,
                pending_count=total_pending,
                inbox_item_ids=inbox_item_ids,
                safety_category=safety_decision.category,
                crisis_card=crisis_dto,
                undo_deadline=undo_deadline,
                created_at=capture.created_at,
                completed_at=completed_at,
            )
            if idem_row_id is not None:
                idem_row = await session.get(IdempotencyKeyRow, idem_row_id)
                if idem_row is not None:
                    body = (
                        response_serializer(resp)
                        if response_serializer is not None
                        else resp.model_dump(mode="json", by_alias=True)
                    )
                    await self.container.idempotency.complete(
                        session,
                        idem_row,
                        status_code=idem_status_code,
                        response_body=body,
                    )

        for obj_key in dict.fromkeys(purged_image_keys):
            await self.container.storage.delete_object(object_key=obj_key)

        return resp

    # =========================================================================
    # Transaction 2b: Zero-Data-Loss Fallback (`saved_as_note`, Invariant I2)
    # =========================================================================

    async def _persist_fallback_note(
        self,
        *,
        scope: UserScope,
        capture_id: UUID,
        source: CaptureSource,
        route_mode: RouteMode,
        scoped_person_id: UUID | None,
        fallback_text: str,
        duration_ms: int | None,
        safety_decision: SafetyDecision,
        idem_row_id: UUID | None,
        idem_status_code: int,
        image_kind: ImageKindLiteral = "chat_screenshot",
        evidence_meta: dict[str, Any] | None = None,
        silver_doc_evidence_meta: dict[str, Any] | None = None,
        response_serializer: Callable[[CaptureResponse], dict[str, Any]] | None = None,
    ) -> CaptureResponse:
        fallback_text = strip_control_chars(fallback_text or "")
        gate_cfg = self._gate_config()
        purged_fallback_keys: list[str] = []
        is_silver_forbidden_photo_kind = (
            source is CaptureSource.IMAGE and image_kind in _SILVER_FORBIDDEN_PHOTO_KINDS
        )
        async with self.container.db.user_session(scope) as session:
            capture = await session.scalar(
                select(CaptureRow)
                .where(CaptureRow.id == capture_id, CaptureRow.user_id == scope.user_id)
                .with_for_update()
            )
            if capture is None:
                raise NotFoundError("Capture not found")
            if capture.status in _TERMINAL_CAPTURE_STATUSES:
                dek = await self.container.load_user_dek(session, scope)
                return self._capture_row_to_response(dek, capture)

            dek = await self.container.load_user_dek(session, scope)
            now = self.container.clock.now()
            tz_name = await get_user_timezone(session, scope)
            known_profiles, _ = await load_known_person_profiles(
                session,
                scope=scope,
                dek=dek,
                cipher=self.container.cipher,
            )
            profiles_by_id = {p.person_id: p for p in known_profiles}

            resolved_person_id: UUID | None = None
            resolved_person_name = "待归档"
            resolved_tier = Tier.CRYSTAL

            if (
                route_mode is RouteMode.CURRENT
                and scoped_person_id is not None
                and scoped_person_id in profiles_by_id
            ):
                resolved_person_id = scoped_person_id
                resolved_person_name = profiles_by_id[scoped_person_id].display_name
                resolved_tier = profiles_by_id[scoped_person_id].tier
            elif fallback_text.strip():
                hits = [
                    p
                    for p in known_profiles
                    if any(s in fallback_text for s in p.all_surface_forms() if s)
                ]
                if len(hits) == 1:
                    resolved_person_id = hits[0].person_id
                    resolved_person_name = hits[0].display_name
                    resolved_tier = hits[0].tier

            if resolved_person_id is not None:
                record_person_id = resolved_person_id
                record_review_state = RecordReviewState.NORMAL
                inbox_person_id: UUID | None = resolved_person_id
                inbox_kind = InboxItemKind.FACT_CONFIRM
                candidate_ids = [resolved_person_id]
            else:
                placeholder = await get_or_create_unassigned_placeholder(
                    session,
                    scope=scope,
                    dek=dek,
                    cipher=self.container.cipher,
                    now=now,
                )
                record_person_id = placeholder.id
                record_review_state = RecordReviewState.HELD
                inbox_person_id = None
                inbox_kind = (
                    InboxItemKind.PERSON_DISAMBIGUATION
                    if known_profiles
                    else InboxItemKind.FACT_CONFIRM
                )
                non_silver = [p.person_id for p in known_profiles if p.tier is not Tier.SILVER]
                candidate_ids = non_silver or [p.person_id for p in known_profiles]

            is_silver_target = resolved_tier is Tier.SILVER
            effective_fallback_evidence = evidence_meta
            if is_silver_target:
                if is_silver_forbidden_photo_kind:
                    effective_fallback_evidence = None
                    is_silver_doc_evidence = False
                    if capture.image_object_key:
                        purged_fallback_keys.append(capture.image_object_key)
                        capture.image_object_key = None
                    capture.keep_original_media = False
                else:
                    if effective_fallback_evidence is None and silver_doc_evidence_meta is not None:
                        effective_fallback_evidence = silver_doc_evidence_meta
                    is_silver_doc_evidence = bool(
                        effective_fallback_evidence is not None
                        or (
                            source is CaptureSource.IMAGE
                            and capture.keep_original_media
                            and capture.image_object_key
                        )
                    )
            else:
                is_silver_doc_evidence = False

            record_kind = (
                RecordKind.VOICE
                if source is CaptureSource.VOICE
                else (
                    RecordKind.PHOTO
                    if (capture.image_object_key and not is_silver_target)
                    else RecordKind.NOTE
                )
            )
            fallback_media_key = (
                (capture.audio_object_key or capture.image_object_key)
                if (not is_silver_target or is_silver_doc_evidence)
                else capture.audio_object_key
            )
            body_text = strip_forbidden_dev_jargon(fallback_text.strip()) or (
                "原声录音已妥善保存，稍后可补充归类。"
                if source is CaptureSource.VOICE
                else "随手内容已妥善保存。"
            )
            slip_tag = build_natural_slip_tag(
                "原声留存" if source is CaptureSource.VOICE else "随手备忘",
                body_text,
            )

            rec_id = new_id()
            fallback_card_meta_enc = (
                self.container.cipher.encrypt_json(
                    dek,
                    effective_fallback_evidence,
                    user_id=scope.user_id,
                    table="records",
                    column="card_meta_enc",
                    row_id=rec_id,
                )
                if effective_fallback_evidence
                else None
            )
            rec_row = RecordRow(
                id=rec_id,
                user_id=scope.user_id,
                person_id=record_person_id,
                capture_id=capture.id,
                kind=record_kind.value,
                title_enc=self.container.cipher.encrypt_str(
                    dek,
                    slip_tag,
                    user_id=scope.user_id,
                    table="records",
                    column="title_enc",
                    row_id=rec_id,
                ),
                body_enc=self.container.cipher.encrypt_str(
                    dek,
                    body_text,
                    user_id=scope.user_id,
                    table="records",
                    column="body_enc",
                    row_id=rec_id,
                ),
                snippet_enc=self.container.cipher.encrypt_str(
                    dek,
                    body_text[:60],
                    user_id=scope.user_id,
                    table="records",
                    column="snippet_enc",
                    row_id=rec_id,
                ),
                card_meta_enc=fallback_card_meta_enc,
                media_object_key=fallback_media_key,
                audio_duration_ms=duration_ms if record_kind is RecordKind.VOICE else None,
                happened_on=now.astimezone(ZoneInfo(tz_name)).date(),
                pinned=True,
                review_state=record_review_state.value,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(rec_row)
            await session.flush()

            fact_id = new_id()
            fact_row = FactRow(
                id=fact_id,
                user_id=scope.user_id,
                person_id=inbox_person_id,
                record_id=rec_id,
                capture_id=capture.id,
                type=FactType.NOTE.value,
                polarity="neutral",
                time_status="current",
                source_speaker=SourceSpeaker.NARRATOR.value,
                content_enc=self.container.cipher.encrypt_str(
                    dek,
                    body_text,
                    user_id=scope.user_id,
                    table="facts",
                    column="content_enc",
                    row_id=fact_id,
                ),
                status=FactStatus.PENDING.value,
                pending_reason=PendingReason.EXTRACTION_FAILED.value,
                confidence=0.0,
                created_by=CreatedBy.AI.value,
                valid_at=now,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(fact_row)
            await session.flush()

            inbox_id = new_id()
            session.add(
                InboxItemRow(
                    id=inbox_id,
                    user_id=scope.user_id,
                    person_id=inbox_person_id,
                    capture_id=capture.id,
                    record_id=rec_id,
                    kind=inbox_kind.value,
                    status=InboxItemStatus.OPEN.value,
                    fact_ids=[fact_id],
                    candidate_person_ids=candidate_ids,
                    payload_enc=self.container.cipher.encrypt_json(
                        dek,
                        {"summary": body_text[:160], "mention": None},
                        user_id=scope.user_id,
                        table="inbox_items",
                        column="payload_enc",
                        row_id=inbox_id,
                    ),
                    created_at=now,
                )
            )

            splits: list[CaptureSplitDto] = []
            if resolved_person_id is not None:
                splits.append(
                    CaptureSplitDto(
                        person_id=resolved_person_id,
                        person_name=resolved_person_name,
                        tier=resolved_tier,
                        is_new_person=False,
                        material_id=rec_id,
                        tag=slip_tag,
                        dur=format_duration_mmss(duration_ms),
                        body=body_text,
                    )
                )

            transcript_html = build_transcript_html(
                fallback_text,
                [resolved_person_name] if resolved_person_id is not None else [],
            )
            completed_at = self.container.clock.now()
            undo_deadline = completed_at + timedelta(seconds=gate_cfg.undo_window_seconds)
            crisis_dto = (
                CrisisCardDto.from_contract(safety_decision.crisis_card)
                if safety_decision.crisis_card is not None
                else None
            )
            summary_blob = {
                "splits": [s.model_dump(mode="json", by_alias=True) for s in splits],
                "pendingCount": 1,
                "inboxItemIds": [str(inbox_id)],
                "crisisCard": (
                    crisis_dto.model_dump(mode="json", by_alias=True)
                    if crisis_dto is not None
                    else None
                ),
            }

            capture.status = CaptureStatus.SAVED_AS_NOTE.value
            capture.error_code = PendingReason.EXTRACTION_FAILED.value
            capture.duration_ms = duration_ms
            capture.safety_category = safety_decision.category.value
            capture.undo_deadline = undo_deadline
            capture.completed_at = completed_at
            capture.transcript_enc = self.container.cipher.encrypt_str(
                dek,
                fallback_text,
                user_id=scope.user_id,
                table="captures",
                column="transcript_enc",
                row_id=capture.id,
            )
            capture.transcript_marked_enc = self.container.cipher.encrypt_str(
                dek,
                transcript_html,
                user_id=scope.user_id,
                table="captures",
                column="transcript_marked_enc",
                row_id=capture.id,
            )
            capture.splits_summary_enc = self.container.cipher.encrypt_json(
                dek,
                summary_blob,
                user_id=scope.user_id,
                table="captures",
                column="splits_summary_enc",
                row_id=capture.id,
            )
            await session.flush()

            resp = CaptureResponse(
                capture_id=capture.id,
                source=source,
                route_mode=route_mode,
                scoped_person_id=scoped_person_id,
                status=CaptureStatus.SAVED_AS_NOTE,
                transcript=fallback_text,
                transcript_html=transcript_html,
                splits=splits,
                pending_count=1,
                inbox_item_ids=[inbox_id],
                safety_category=safety_decision.category,
                crisis_card=crisis_dto,
                undo_deadline=undo_deadline,
                created_at=capture.created_at,
                completed_at=completed_at,
            )
            if idem_row_id is not None:
                idem_row = await session.get(IdempotencyKeyRow, idem_row_id)
                if idem_row is not None:
                    body = (
                        response_serializer(resp)
                        if response_serializer is not None
                        else resp.model_dump(mode="json", by_alias=True)
                    )
                    await self.container.idempotency.complete(
                        session,
                        idem_row,
                        status_code=idem_status_code,
                        response_body=body,
                    )

        for obj_key in dict.fromkeys(purged_fallback_keys):
            await self.container.storage.delete_object(object_key=obj_key)

        return resp

    # =========================================================================
    # GET /captures/{id}, SSE /captures/{id}/events, POST /captures/{id}:undo
    # =========================================================================

    async def get_capture(self, *, scope: UserScope, capture_id: UUID) -> CaptureResponse:
        async with self.container.db.user_session(scope) as session:
            capture = await session.scalar(
                select(CaptureRow).where(
                    CaptureRow.id == capture_id,
                    CaptureRow.user_id == scope.user_id,
                )
            )
            if capture is None:
                raise NotFoundError("Capture not found")
            dek = await self.container.load_user_dek(session, scope)
            return self._capture_row_to_response(dek, capture)

    async def stream_capture_events(
        self,
        *,
        scope: UserScope,
        capture_id: UUID,
    ) -> AsyncIterator[dict[str, str]]:
        """Yield SSE events (`status`, `transcript`, `splits`, optional `needs_review`, and `done`)."""
        snap = await self.get_capture(scope=scope, capture_id=capture_id)

        # Wait passively while a background worker or detached async task is running or has claimed
        # the capture (`transcribing` / `extracting` / `routed`) so SSE never races the worker (MW-032).
        if snap.status.value not in _TERMINAL_CAPTURE_STATUSES:
            last_emitted_status = snap.status.value
            yield {
                "event": "status",
                "data": json.dumps(
                    {"captureId": str(capture_id), "status": last_emitted_status},
                    ensure_ascii=False,
                ),
            }
            has_bg_worker = bool(
                (self._get_job_queue() is not None and self.container.settings.embed_worker_in_api)
                or capture_id in _ACTIVE_DETACHED_CAPTURES
            )
            poll_interval = (
                0.03
                if capture_id in _ACTIVE_DETACHED_CAPTURES
                else (0.05 if not has_bg_worker else 0.1)
            )
            max_wait_s = (
                max(float(self.container.settings.ai_timeout_seconds), 10.0)
                if (has_bg_worker or snap.status.value in _IN_PROGRESS_CAPTURE_STATUSES)
                else 0.15
            )
            elapsed = 0.0
            while elapsed < max_wait_s:
                await asyncio.sleep(poll_interval)
                elapsed += poll_interval
                snap = await self.get_capture(scope=scope, capture_id=capture_id)
                if (
                    snap.status.value != last_emitted_status
                    and snap.status.value not in _TERMINAL_CAPTURE_STATUSES
                ):
                    last_emitted_status = snap.status.value
                    yield {
                        "event": "status",
                        "data": json.dumps(
                            {"captureId": str(capture_id), "status": last_emitted_status},
                            ensure_ascii=False,
                        ),
                    }
                if snap.status.value in _TERMINAL_CAPTURE_STATUSES:
                    break
                # Extend wait if a background worker just claimed the capture while polling
                if (
                    snap.status.value in _IN_PROGRESS_CAPTURE_STATUSES
                    or capture_id in _ACTIVE_DETACHED_CAPTURES
                ) and max_wait_s < 10.0:
                    max_wait_s = max(float(self.container.settings.ai_timeout_seconds), 10.0)

            # Fallback inline processing ONLY if still unclaimed `received` with no worker/detached task.
            if (
                snap.status is CaptureStatus.RECEIVED
                and not has_bg_worker
                and capture_id not in _ACTIVE_DETACHED_CAPTURES
                and snap.status.value not in _TERMINAL_CAPTURE_STATUSES
            ):
                ephemeral_key: str | None = None
                for ext in ("png", "jpg", "webp"):
                    cand_key = f"{scope.user_id}/captures/{capture_id}/_ephemeral.{ext}"
                    try:
                        async with self.container.db.user_session(scope) as s:
                            dek = await self.container.load_user_dek(s, scope)
                        await self.container.storage.get_decrypted(
                            user_id=scope.user_id,
                            dek=dek,
                            object_key=cand_key,
                        )
                        ephemeral_key = cand_key
                        break
                    except NotFoundError:
                        continue
                snap = await self.process_capture_by_id(
                    scope=scope,
                    capture_id=capture_id,
                    ephemeral_image_key=ephemeral_key,
                )

        yield {
            "event": "transcript",
            "data": json.dumps(
                {
                    "captureId": str(snap.capture_id),
                    "transcript": snap.transcript,
                    "transcriptHtml": snap.transcript_html,
                },
                ensure_ascii=False,
            ),
        }

        yield {
            "event": "splits",
            "data": json.dumps(
                {
                    "captureId": str(snap.capture_id),
                    "splits": [s.model_dump(mode="json", by_alias=True) for s in snap.splits],
                },
                ensure_ascii=False,
            ),
        }

        if snap.pending_count > 0:
            yield {
                "event": "needs_review",
                "data": json.dumps(
                    {
                        "captureId": str(snap.capture_id),
                        "pendingCount": snap.pending_count,
                        "inboxItemIds": [str(i) for i in snap.inbox_item_ids],
                    },
                    ensure_ascii=False,
                ),
            }

        yield {
            "event": "done",
            "data": json.dumps(
                {
                    "captureId": str(snap.capture_id),
                    "status": snap.status.value,
                    "pendingCount": snap.pending_count,
                    "undoDeadline": (
                        snap.undo_deadline.isoformat() if snap.undo_deadline else None
                    ),
                    "crisisCard": (
                        snap.crisis_card.model_dump(mode="json", by_alias=True)
                        if snap.crisis_card is not None
                        else None
                    ),
                },
                ensure_ascii=False,
            ),
        }

    async def undo_capture(
        self,
        *,
        scope: UserScope,
        capture_id: UUID,
        idem_key: str,
        route_path: str,
    ) -> tuple[CaptureUndoResponse | None, IdempotencyHit | None]:
        req_hash = hash_request_payload({"action": "undo", "captureId": str(capture_id)})
        media_keys_to_delete: list[str] = []
        async with self.container.db.user_session(scope) as session:
            idem_row, hit = await self.container.idempotency.claim_or_replay(
                session,
                scope=scope,
                idem_key=idem_key,
                method="POST",
                path=route_path,
                request_hash=req_hash,
            )
            if hit is not None:
                return None, hit

            capture = await session.scalar(
                select(CaptureRow)
                .where(
                    CaptureRow.id == capture_id,
                    CaptureRow.user_id == scope.user_id,
                )
                .with_for_update()
            )
            if capture is None:
                raise NotFoundError("Capture not found")
            if capture.status == CaptureStatus.REVERTED.value:
                raise ConflictError("Capture has already been reverted")

            now = self.container.clock.now()
            if capture.undo_deadline is None or now > capture.undo_deadline:
                raise ConflictError(
                    "The 5-second undo window has expired.",
                    error_code="undo_window_expired",
                )

            rec_cnt, fact_cnt, rem_cnt = await revert_capture_graph(
                session,
                scope=scope,
                capture=capture,
                now=now,
                collected_media_keys=media_keys_to_delete,
            )
            resp = CaptureUndoResponse(
                capture_id=capture.id,
                status=CaptureStatus.REVERTED,
                reverted_record_count=rec_cnt,
                rejected_fact_count=fact_cnt,
                cancelled_reminder_count=rem_cnt,
            )
            assert idem_row is not None
            await self.container.idempotency.complete(
                session,
                idem_row,
                status_code=200,
                response_body=resp.model_dump(mode="json", by_alias=True),
            )

        # MW-031: Purge all encrypted voice/image blobs after DB transaction commits
        for obj_key in dict.fromkeys(media_keys_to_delete):
            await self.container.storage.delete_object(object_key=obj_key)

        return resp, None

    # =========================================================================
    # Helpers
    # =========================================================================

    @staticmethod
    def _determine_record_kind(
        source: CaptureSource,
        capture: CaptureRow,
        *,
        has_chat_messages: bool = False,
    ) -> RecordKind:
        if source is CaptureSource.VOICE:
            return RecordKind.VOICE
        if source is CaptureSource.CHAT:
            return RecordKind.CHAT
        if source is CaptureSource.IMAGE and capture.image_object_key:
            return RecordKind.PHOTO
        if source is CaptureSource.IMAGE and has_chat_messages:
            return RecordKind.CHAT
        return RecordKind.NOTE

    def _capture_row_to_response(self, dek: bytes, row: CaptureRow) -> CaptureResponse:
        transcript = (
            self.container.cipher.decrypt_str(
                dek,
                row.transcript_enc,
                user_id=row.user_id,
                table="captures",
                column="transcript_enc",
                row_id=row.id,
            )
            if row.transcript_enc is not None
            else ""
        )
        transcript_html = (
            self.container.cipher.decrypt_str(
                dek,
                row.transcript_marked_enc,
                user_id=row.user_id,
                table="captures",
                column="transcript_marked_enc",
                row_id=row.id,
            )
            if row.transcript_marked_enc is not None
            else ""
        )

        splits: list[CaptureSplitDto] = []
        pending_count = 0
        inbox_item_ids: list[UUID] = []
        crisis_card: CrisisCardDto | None = None

        if row.splits_summary_enc is not None:
            summary_raw = self.container.cipher.decrypt_json(
                dek,
                row.splits_summary_enc,
                user_id=row.user_id,
                table="captures",
                column="splits_summary_enc",
                row_id=row.id,
            )
            if isinstance(summary_raw, dict):
                raw_splits = summary_raw.get("splits") or []
                splits = [CaptureSplitDto.model_validate(item) for item in raw_splits]
                pending_count = int(summary_raw.get("pendingCount") or 0)
                inbox_item_ids = [UUID(str(x)) for x in (summary_raw.get("inboxItemIds") or [])]
                if summary_raw.get("crisisCard"):
                    crisis_card = CrisisCardDto.model_validate(summary_raw["crisisCard"])

        try:
            resolved_status = CaptureStatus(row.status)
        except ValueError:
            resolved_status = (
                CaptureStatus.REVERTED
                if row.status in ("undone", "cancelled")
                else CaptureStatus.SAVED_AS_NOTE
            )

        return CaptureResponse(
            capture_id=row.id,
            source=CaptureSource(row.source),
            route_mode=RouteMode(row.route_mode),
            scoped_person_id=row.scoped_person_id,
            status=resolved_status,
            transcript=transcript,
            transcript_html=transcript_html,
            splits=splits,
            pending_count=pending_count,
            inbox_item_ids=inbox_item_ids,
            safety_category=SafetyCategory(row.safety_category),
            crisis_card=crisis_card,
            undo_deadline=row.undo_deadline,
            created_at=row.created_at,
            completed_at=row.completed_at,
        )


async def handle_process_capture_job(
    container: AppContainer,
    payload: Any,
) -> CaptureResponse:
    """Worker entrypoint for `TASK_PROCESS_CAPTURE` (`capture.process`).

    Accepts either a `dict[str, Any]` payload or a worker `ClaimedJob` instance.
    """
    raw_user_id = payload.get("user_id") if hasattr(payload, "get") else None
    if raw_user_id is None and hasattr(payload, "user_id"):
        raw_user_id = payload.user_id
    user_id = UUID(str(raw_user_id))
    capture_id = UUID(str(payload["capture_id"]))
    ephemeral_key_raw = payload.get("ephemeral_image_key") if hasattr(payload, "get") else None
    ephemeral_key = str(ephemeral_key_raw) if ephemeral_key_raw else None
    raw_ev_meta = payload.get("evidence_meta") if hasattr(payload, "get") else None
    ev_meta = dict(raw_ev_meta) if isinstance(raw_ev_meta, dict) else None
    raw_user_edited = payload.get("user_edited_transcript") if hasattr(payload, "get") else None
    user_edited = raw_user_edited if isinstance(raw_user_edited, bool) else None
    svc = CapturePipelineService(container)
    return await svc.process_capture_by_id(
        scope=UserScope(user_id=user_id),
        capture_id=capture_id,
        ephemeral_image_key=ephemeral_key,
        evidence_meta=ev_meta,
        user_edited_transcript=user_edited,
    )


def decode_optional_base64(
    value: str | None,
    *,
    field_name: str,
    max_decoded_bytes: int | None = None,
) -> bytes | None:
    if not value:
        return None
    if max_decoded_bytes is not None:
        max_b64_len = ((max_decoded_bytes + 2) // 3) * 4 + 64
        if len(value) > max_b64_len:
            raise PayloadTooLargeError(
                f"{field_name} exceeds maximum allowed size ({max_decoded_bytes} bytes)."
            )
    try:
        decoded = base64.b64decode(value, validate=True)
    except Exception as exc:
        raise ValidationFailedError(f"Invalid base64 encoding for {field_name}") from exc
    if max_decoded_bytes is not None and len(decoded) > max_decoded_bytes:
        raise PayloadTooLargeError(
            f"{field_name} exceeds maximum allowed size ({max_decoded_bytes} bytes)."
        )
    return decoded
