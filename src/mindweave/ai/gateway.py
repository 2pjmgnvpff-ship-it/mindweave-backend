"""AI Model Gateway implementing `ModelGatewayPort` with Organ-0 Decision Radar, Cupid 7-Layer Soul,
reversible PII Vault v2, NeMo pre-SSE streaming guard, 3-bucket Gemini waterfall, vLLM LoRA xgrammar
routing, retries, circuit breaker, fallback, JSON repair, and zero-PII metering.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar
from uuid import UUID

import yaml
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from mindweave.ai.adapters.base import (
    AdapterCallRequest,
    AdapterCallResponse,
    AdapterError,
    AdapterPermanentError,
    AdapterTransientError,
    ProviderAdapter,
    ThinkingLevel,
)
from mindweave.ai.adapters.fake import FakeAdapter
from mindweave.ai.adapters.gemini import GeminiAdapter, filter_safe_asr_contact_hotwords
from mindweave.ai.adapters.gemini_decision import (
    GeminiDecisionAdapter,
    HeuristicSocialRadar,
)
from mindweave.ai.adapters.openai_compatible import OpenAICompatibleAdapter
from mindweave.ai.extract_normalizer import normalize_extract_record_output
from mindweave.ai.metering import AiCallMeter, estimate_token_count
from mindweave.ai.ports import ModelGatewayPort
from mindweave.ai.prompts.registry import PromptRegistry, RenderedPrompt
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    CompanionChatOutput,
    ConsolidateMemoryInput,
    ConsolidateMemoryOutput,
    ConversationTurn,
    DreamPeerCardInput,
    DreamPeerCardOutput,
    ExtractRecordInput,
    ExtractRecordOutput,
    SafetyClassifyOutput,
    ScreenshotParseOutput,
    SocialRadarAssessment,
    TranscribeInput,
    TranscribeOutput,
    format_extract_calendar_context,
)
from mindweave.ai.validators.citations import (
    StreamingCitationProcessor,
    enforce_companion_citations,
)
from mindweave.ai.validators.json_repair import (
    StructuredOutputValidationError,
    build_json_repair_prompt,
    parse_and_validate_json,
)
from mindweave.ai.validators.output_guard import enforce_companion_output_guard
from mindweave.ai.validators.stream_guard import (
    DEFAULT_SAFE_REPLACEMENT,
    SILVER_SAFE_REPLACEMENT,
    StreamingSentenceGuard,
)
from mindweave.ai.validators.stream_reply import StreamingReplyExtractor
from mindweave.core.clock import Clock, SystemClock
from mindweave.core.config import Settings
from mindweave.core.dto import strip_forbidden_dev_jargon
from mindweave.core.errors import UpstreamAIError
from mindweave.core.logging import get_logger
from mindweave.modules.companion.domain.agent_tools import (
    CUPID_ATEM_TOOL_DECLARATIONS,
    AgentMemorySandbox,
    SandboxRecordEntry,
)
from mindweave.modules.companion.domain.atem_protocol import (
    AtemStreamingParser,
    format_atem_function_results,
)
from mindweave.modules.companion.domain.cupid_lorebook import (
    build_cupid_static_system_instruction,
    select_situational_exemplars,
)
from mindweave.modules.companion.domain.turn_director import (
    compile_depth1_turn_director,
)
from mindweave.modules.memory.domain.ephemeral_retriever import (
    DecryptedMemoryChildSlice,
    DecryptedMemorySlice,
)
from mindweave.modules.safety.domain.sentinel_taint import (
    ProposedActionCard,
    SentinelTaintTracker,
)
from mindweave.shared.enums import FactType, Tier
from mindweave.shared.pii import (
    PiiVaultMap,
    mask_hard_pii,
    mask_pii_with_vault,
    redact_pii,
    rehydrate_pii_tokens,
)
from mindweave.shared.scopes import UserScope

logger = get_logger(__name__)

SchemaT = TypeVar("SchemaT", bound=BaseModel)

_PROD_CN_FORBIDDEN_PROVIDERS: frozenset[str] = frozenset({"gemini", "fake"})
_ORGAN1_LORA_EXTRACT_TASKS: frozenset[str] = frozenset(
    {
        "parse_screenshot",
        "extract_record",
        "consolidate_memory",
        "safety_classify",
        "summarize_thread",
    }
)
_PII_FIELD_BOUNDARY: str = "\n\u2063||MW:BOUNDARY||\u2063\n"
_BUCKET_A_FACT_TYPES: frozenset[FactType] = frozenset(
    {FactType.TABOO, FactType.DATE, FactType.PREFERENCE, FactType.WISH}
)
_FACT_SHORT_LABELS: dict[FactType, str] = {
    FactType.TABOO: "忌",
    FactType.DATE: "期",
    FactType.WISH: "愿",
    FactType.PROMISE: "约",
    FactType.EVENT: "事",
}


class CompanionStreamIterator(AsyncIterator[str]):
    """AsyncIterator for companion reply chunks carrying parsed structured output on completion."""

    def __init__(self, inner: AsyncIterator[str]) -> None:
        self._inner = inner
        self.companion_output: CompanionChatOutput | None = None

    def __aiter__(self) -> CompanionStreamIterator:
        return self

    async def __anext__(self) -> str:
        return await self._inner.__anext__()


@dataclass(frozen=True, slots=True)
class CompanionAgentStreamEvent:
    """Normalized streaming event yielded by `ModelGateway.stream_companion_agent_turn`."""

    kind: Literal["commentary", "action_card", "discovered_records", "user_delta"]
    text: str = ""
    step: int = 0
    tool_names: tuple[str, ...] = ()
    card: ProposedActionCard | None = None
    discovered_record_ids: frozenset[UUID] = frozenset()


@dataclass(slots=True)
class CompanionAgentTurnResult:
    """Completed multi-step `ATEM` agent turn result."""

    output: CompanionChatOutput
    prompt_version: str
    model_profile: str
    allowed_record_ids: frozenset[UUID]
    commentary_steps: list[str] = field(default_factory=list)
    proposed_cards: list[ProposedActionCard] = field(default_factory=list)


class CompanionAgentStreamIterator(AsyncIterator[CompanionAgentStreamEvent]):
    """AsyncIterator for multi-step `ATEM` events carrying `turn_result` upon completion."""

    def __init__(self, inner: AsyncIterator[CompanionAgentStreamEvent]) -> None:
        self._inner = inner
        self.turn_result: CompanionAgentTurnResult | None = None

    def __aiter__(self) -> CompanionAgentStreamIterator:
        return self

    async def __anext__(self) -> CompanionAgentStreamEvent:
        return await self._inner.__anext__()


@dataclass
class CircuitBreaker:
    """Per-provider circuit breaker preventing cascading stalls on degraded upstream APIs."""

    provider_name: str
    failure_threshold: int = 3
    recovery_timeout_seconds: float = 30.0
    clock: Clock = field(default_factory=SystemClock)
    _consecutive_failures: int = 0
    _opened_at_epoch: float | None = None

    @property
    def state(self) -> str:
        if self._opened_at_epoch is None:
            return "closed"
        elapsed = self.clock.now().timestamp() - self._opened_at_epoch
        if elapsed >= self.recovery_timeout_seconds:
            return "half_open"
        return "open"

    def allow_request(self) -> bool:
        return self.state in ("closed", "half_open")

    def record_success(self) -> None:
        self._consecutive_failures = 0
        self._opened_at_epoch = None

    def record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.failure_threshold:
            self._opened_at_epoch = self.clock.now().timestamp()


@dataclass(frozen=True, slots=True)
class TaskRouteSpec:
    prompt_id: str
    temperature: float
    timeout_seconds: float
    models: dict[str, str]


@dataclass(frozen=True, slots=True)
class RoutingConfig:
    semantic_cache_enabled: bool
    cb_failure_threshold: int
    cb_recovery_timeout_seconds: float
    retry_max_attempts: int
    retry_initial_wait_seconds: float
    retry_max_wait_seconds: float
    retry_jitter_seconds: float
    tasks: dict[str, TaskRouteSpec]
    fallback_providers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _PreparedCompanionExecution:
    task_name: str
    is_global: bool
    masked_payload: CompanionChatInput
    pii_vault: PiiVaultMap
    rendered_prompt: RenderedPrompt
    system_instruction: str
    thinking_level: ThinkingLevel
    radar: SocialRadarAssessment
    memguard_markdown: str = ""


def _build_compact_lora_companion_prompt(
    prep: _PreparedCompanionExecution,
    *,
    has_sandbox: bool,
) -> tuple[str, str]:
    """Build compact `(system_instruction, user_prompt)` for 8K-ctx `lora` (`:8009`) without 4.7K lorebook."""
    payload = prep.masked_payload
    tier = payload.tier
    if prep.is_global:
        tier_rule = (
            "当前为全局友圈视图：可跨好友综合核对忌口、日程与往来，逐人标明【姓名】，"
            "alternative_perspectives 固定返回 []。"
        )
    elif tier is Tier.SILVER:
        tier_rule = (
            "当前为【银箭 · 边界】100% 护主铁证同盟：坚定站用户立场，零劝和零换位开脱，"
            "按时间线与客观凭证核对事实，alternative_perspectives 固定返回 []。"
        )
    elif tier is Tier.GOLD:
        tier_rule = (
            "当前为【金箭 · 挚友】深度共情模式：先温暖接住情绪，再结合一手事实反差给出自然短句建议；"
            "有小误会时可在 alternative_perspectives 提供 1-2 条温和参考视角，纯查事则填 []。"
        )
    else:
        tier_rule = (
            "当前为【水晶箭 · 日常】清爽分寸模式：两三句直击往来要点并给体面礼貌回复，"
            "alternative_perspectives 固定返回 []。"
        )

    tool_hint = (
        "如需查证未展示的细节，请通过工具检索，严禁编造任何未出现过的记录编号。"
        if has_sandbox
        else "请仅基于下方记忆上下文直接输出合法 CompanionChatOutput JSON，严禁编造未出现的记录编号。"
    )
    sys_parts = [
        "你是心络（MindWeave）的知心关系记忆死党「丘比特」。",
        tier_rule,
        (
            "铁律：只引用上下文中真实存在的 record UUID 并在 cited_record_ids 中一一对应；"
            "未记录细节须坦诚说明并设 has_unrecorded_gap=true；自然当代中文死党口语，"
            "零模板寒暄、零分点说教、零 AI 味套话。"
        ),
        tool_hint,
    ]
    if payload.soul_prefs_hint.strip():
        sys_parts.append(f"# User Soul Preferences\n{payload.soul_prefs_hint.strip()}")
    compact_sys = "\n".join(sys_parts)

    user_sections: list[str] = []
    if prep.memguard_markdown.strip():
        user_sections.append(
            f"<memory_context>\n{prep.memguard_markdown.strip()}\n</memory_context>"
        )
    if payload.safety_override.value != "normal":
        user_sections.append(f"<safety_override>{payload.safety_override.value}</safety_override>")
    if payload.recent_turns:
        turns_block = "\n".join(
            f"- {turn.role}: {turn.content}" for turn in payload.recent_turns[-8:]
        )
        user_sections.append(f"<recent_turns>\n{turns_block}\n</recent_turns>")
    user_sections.append(f"<user_query>{payload.user_message}</user_query>")
    return compact_sys, "\n\n".join(user_sections)


def load_routing_config(routing_path: Path | None = None) -> RoutingConfig:
    path = routing_path or (Path(__file__).resolve().parent / "routing.yaml")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid routing config in {path}")
    if bool(raw.get("semantic_cache_enabled", False)):
        raise ValueError(
            "Invariant I9 / Not-To-Do #6 violation: semantic response caching is strictly prohibited"
        )

    cb = raw.get("circuit_breaker") or {}
    rt = raw.get("retry") or {}
    fb_raw = raw.get("fallback_providers") or ()
    fallback_providers = tuple(
        str(p).strip() for p in fb_raw if str(p).strip() and str(p).strip() != "none"
    )
    tasks_raw = raw.get("tasks") or {}
    tasks: dict[str, TaskRouteSpec] = {}
    for task_name, t_cfg in tasks_raw.items():
        tasks[str(task_name)] = TaskRouteSpec(
            prompt_id=str(t_cfg["prompt_id"]),
            temperature=float(t_cfg.get("temperature", 0.2)),
            timeout_seconds=float(t_cfg.get("timeout_seconds", 18.0)),
            models={str(k): str(v) for k, v in (t_cfg.get("models") or {}).items()},
        )

    return RoutingConfig(
        semantic_cache_enabled=False,
        cb_failure_threshold=int(cb.get("failure_threshold", 3)),
        cb_recovery_timeout_seconds=float(cb.get("recovery_timeout_seconds", 30.0)),
        retry_max_attempts=int(rt.get("max_attempts", 3)),
        retry_initial_wait_seconds=float(rt.get("initial_wait_seconds", 0.05)),
        retry_max_wait_seconds=float(rt.get("max_wait_seconds", 0.5)),
        retry_jitter_seconds=float(rt.get("jitter_seconds", 0.05)),
        tasks=tasks,
        fallback_providers=fallback_providers,
    )


def _mask_fields_with_shared_vault(fields: Sequence[str]) -> tuple[list[str], PiiVaultMap]:
    """Mask multiple strings in one shared `PiiVaultMap` pass so `[PHONE_k]` indices never collide."""
    if not fields:
        return [], {}
    if all(not f for f in fields):
        return list(fields), {}
    if any(_PII_FIELD_BOUNDARY in f for f in fields):
        # Defensive fallback if a synthetic input literally contains the boundary token
        combined_vault: PiiVaultMap = {}
        out_fields: list[str] = []
        for item in fields:
            m_text, sub_vault = mask_pii_with_vault(item)
            out_fields.append(m_text)
            for k, v in sub_vault.items():
                combined_vault.setdefault(k, v)
        return out_fields, combined_vault

    joined = _PII_FIELD_BOUNDARY.join(fields)
    masked_joined, vault = mask_pii_with_vault(joined)
    split_fields = masked_joined.split(_PII_FIELD_BOUNDARY)
    if len(split_fields) != len(fields):
        return [redact_pii(f) for f in fields], {}
    return split_fields, vault


def _mask_extract_payload_with_vault(
    payload: ExtractRecordInput,
) -> tuple[ExtractRecordInput, PiiVaultMap]:
    raw_fields: list[str] = [payload.text, *[p.role_tag for p in payload.known_persons]]
    masked_fields, vault = _mask_fields_with_shared_vault(raw_fields)
    masked_text = masked_fields[0]
    masked_persons = [
        person.model_copy(update={"role_tag": masked_fields[idx + 1]})
        for idx, person in enumerate(payload.known_persons)
    ]
    return (
        payload.model_copy(
            update={
                "text": masked_text,
                "known_persons": masked_persons,
            }
        ),
        vault,
    )


def _rehydrate_extract_output(
    output: ExtractRecordOutput,
    vault: Mapping[str, str],
) -> ExtractRecordOutput:
    if not vault or (not output.facts and not output.person_journals):
        return output
    rehydrated_facts = [
        fact.model_copy(
            update={
                "title": rehydrate_pii_tokens(fact.title, vault),
                "content": rehydrate_pii_tokens(fact.content, vault),
            }
        )
        for fact in output.facts
    ]
    rehydrated_journals = [
        journal.model_copy(
            update={
                "card_title": rehydrate_pii_tokens(journal.card_title, vault),
                "journal_body": rehydrate_pii_tokens(journal.journal_body, vault),
            }
        )
        for journal in output.person_journals
    ]
    return output.model_copy(
        update={
            "facts": rehydrated_facts,
            "person_journals": rehydrated_journals,
        }
    )


def _is_global_companion_payload(
    payload: CompanionChatInput,
    *,
    is_global_scope: bool = False,
) -> bool:
    role_lower = payload.role_tag.lower()
    return (
        bool(is_global_scope)
        or bool(payload.is_global_scope)
        or payload.person_name in ("全部好友", "全局友圈", "所有朋友")
        or "全局友圈" in payload.role_tag
        or "global" in role_lower
        or "cross_friend" in role_lower
    )


def _mask_companion_payload_with_vault(
    payload: CompanionChatInput,
    *,
    is_global: bool,
) -> tuple[CompanionChatInput, PiiVaultMap]:
    raw_fields: list[str] = [
        payload.person_name,
        payload.role_tag,
        payload.rolling_summary or "",
        payload.user_message,
        payload.soul_prefs_hint,
    ]
    traits_start = len(raw_fields)
    raw_fields.extend(payload.traits)

    facts_start = len(raw_fields)
    raw_fields.extend(f.content for f in payload.confirmed_facts)

    mats_start = len(raw_fields)
    for m in payload.referenced_materials:
        raw_fields.append(m.title)
        raw_fields.append(m.body)

    turns_start = len(raw_fields)
    raw_fields.extend(t.content for t in payload.recent_turns)

    masked_fields, vault = _mask_fields_with_shared_vault(raw_fields)

    masked_person_name = masked_fields[0]
    masked_role_tag = masked_fields[1]
    if is_global and not masked_role_tag.strip():
        masked_role_tag = "全局友圈速览"
    masked_rolling = masked_fields[2] if payload.rolling_summary else None
    masked_user_msg = masked_fields[3]
    masked_soul_prefs_hint = masked_fields[4]

    masked_traits = masked_fields[traits_start:facts_start]
    masked_facts = [
        fact.model_copy(update={"content": masked_fields[facts_start + idx]})
        for idx, fact in enumerate(payload.confirmed_facts)
    ]
    masked_mats = [
        mat.model_copy(
            update={
                "title": masked_fields[mats_start + idx * 2],
                "body": masked_fields[mats_start + idx * 2 + 1],
            }
        )
        for idx, mat in enumerate(payload.referenced_materials)
    ]
    masked_turns = [
        ConversationTurn(
            role=turn.role,
            content=masked_fields[turns_start + idx],
        )
        for idx, turn in enumerate(payload.recent_turns)
    ]

    return (
        payload.model_copy(
            update={
                "person_name": masked_person_name,
                "role_tag": masked_role_tag,
                "traits": masked_traits,
                "confirmed_facts": masked_facts,
                "referenced_materials": masked_mats,
                "rolling_summary": masked_rolling,
                "recent_turns": masked_turns,
                "user_message": masked_user_msg,
                "is_global_scope": is_global,
                "soul_prefs_hint": masked_soul_prefs_hint,
            }
        ),
        vault,
    )


def _format_companion_memguard_markdown(
    payload: CompanionChatInput,
    *,
    is_global: bool,
) -> tuple[str, bool]:
    """Render 4-bucket flat-Markdown memory context (`MemGuard` + `Airi` MIT, zero ORM coupling)."""
    role_suffix = f"/{payload.role_tag}" if payload.role_tag else ""
    clean_traits = [tr.strip() for tr in payload.traits if tr.strip()]

    bucket_a: list[str] = ["[Bucket A]"]
    if not is_global:
        trait_tail = f" {'；'.join(clean_traits)}" if clean_traits else ""
        bucket_a.append(f"- {payload.person_name}({payload.tier.value}{role_suffix}){trait_tail}")
    else:
        for tr in clean_traits:
            bucket_a.append(f"- {tr}")

    bucket_c: list[str] = ["[Bucket C]"]
    for fact in payload.confirmed_facts:
        tag = _FACT_SHORT_LABELS.get(fact.fact_type, "")
        meta = " ".join(part for part in (fact.happened_on, tag) if part)
        prefix = f"{meta} " if meta else ""
        line = f"- [rec_{fact.record_id}] {prefix}{fact.content}"
        if fact.fact_type in _BUCKET_A_FACT_TYPES:
            bucket_a.append(line)
        else:
            bucket_c.append(line)

    if payload.rolling_summary and payload.rolling_summary.strip():
        bucket_c.append(f"- 摘:{payload.rolling_summary.strip()}")

    distinct_recs: list[tuple[UUID, str]] = []
    seen_rec_ids: set[UUID] = set()
    if not is_global:
        for fact in payload.confirmed_facts:
            if fact.record_id not in seen_rec_ids and fact.content.strip():
                seen_rec_ids.add(fact.record_id)
                distinct_recs.append((fact.record_id, fact.content.strip()[:36]))
        for mat in payload.referenced_materials:
            if mat.record_id not in seen_rec_ids and mat.title.strip():
                seen_rec_ids.add(mat.record_id)
                distinct_recs.append((mat.record_id, mat.title.strip()[:36]))

    has_peer_card = len(distinct_recs) >= 2
    bucket_b: list[str] = ["[Bucket B]"]
    if has_peer_card:
        (rid_1, snip_1), (rid_2, snip_2) = distinct_recs[0], distinct_recs[1]
        bucket_b.append(f"- 一手记录交叉锚点：{snip_1} [rec_{rid_1}]；{snip_2} [rec_{rid_2}]")

    bucket_d: list[str] = ["[Bucket D]"]
    for mat in payload.referenced_materials:
        m_date = f"{mat.happened_on} " if mat.happened_on else ""
        bucket_d.append(f"- [rec_{mat.record_id}] {m_date}{mat.title}:{mat.body}")

    return "\n".join([*bucket_a, *bucket_b, *bucket_c, *bucket_d]), has_peer_card


def _scrub_and_rehydrate_short_field(
    text: str,
    *,
    tier: Tier,
    vault: Mapping[str, str],
) -> str:
    if not text or not text.strip():
        return ""
    guard = StreamingSentenceGuard(
        tier=tier,
        pii_vault=vault,
        fallback_on_empty=False,
    )
    cleaned = (guard.push(text) + guard.flush()).strip()
    if vault and cleaned:
        cleaned = rehydrate_pii_tokens(cleaned, vault)
    return cleaned


_DIETARY_TABOO_CUE_RE = re.compile(
    r"(?:花生|坚果|海鲜|香菜|辣|过敏|忌口|乳糖|麸质|吃|喝|酒|芒果|牛奶|鸡蛋|痛风|戒糖|素食|葱|姜|蒜|饮食|"
    r"\b(?:allerg\w*|diet\w*|peanut|nut|seafood|gluten|lactose|cilantro|spicy|alcohol|food|drink)\b)",
    re.IGNORECASE,
)
_GLOBAL_PERSON_PREFIX_RE = re.compile(r"^【([^【】]{1,24})】")


def _build_ephemeral_payload_sandbox(
    payload: CompanionChatInput,
    *,
    is_global_scope: bool = False,
) -> AgentMemorySandbox:
    """Synthesize a zero-DB read-only `AgentMemorySandbox` from inline `CompanionChatInput` facts.

    - Distinguishes dietary/allergy taboos (`slot_key="dietary::allergy"`, `is_taboo_or_allergy=True`)
      from emotional/social boundary taboos (`slot_key="boundary::taboo"`, `is_taboo_or_allergy=False`)
      so `_is_pure_practical_slice` never hides non-dietary boundary taboos during emotional chats.
    - Preserves per-person attribution when `is_global_scope=True` (using a record/fact's own
      `person_id`/`person_name` or leading `【姓名】` prefix when present instead of collapsing all
      records onto `payload.person_id`).
    """
    pid_str = str(payload.person_id)
    pname = payload.person_name.strip() or "当前好友"
    mode: Literal["person", "global"] = "global" if is_global_scope else "person"

    facts_by_rec: dict[UUID, list[Any]] = {}
    ordered_rec_ids: list[UUID] = []
    for f_item in payload.confirmed_facts:
        if f_item.record_id not in facts_by_rec:
            ordered_rec_ids.append(f_item.record_id)
            facts_by_rec[f_item.record_id] = []
        facts_by_rec[f_item.record_id].append(f_item)

    mats_by_rec = {m_item.record_id: m_item for m_item in payload.referenced_materials}
    for m_id in mats_by_rec:
        if m_id not in facts_by_rec:
            ordered_rec_ids.append(m_id)

    person_tiers: dict[str, Tier] = {pid_str: payload.tier}
    person_aliases: dict[str, tuple[str, str]] = {pname: (pid_str, pname)}
    records_map: dict[str, SandboxRecordEntry] = {}
    slices_list: list[DecryptedMemorySlice] = []

    for rec_uuid in ordered_rec_ids:
        rec_str = str(rec_uuid)
        mat = mats_by_rec.get(rec_uuid)
        rec_facts = facts_by_rec.get(rec_uuid, [])
        linked_texts = tuple(str(f.content) for f in rec_facts if str(f.content).strip())
        body = mat.body if mat is not None else "；".join(linked_texts)
        title = mat.title if mat is not None else (linked_texts[0][:40] if linked_texts else pname)
        happened_on = (mat.happened_on if mat is not None else None) or next(
            (f.happened_on for f in rec_facts if f.happened_on),
            None,
        )
        kind = mat.kind if mat is not None else "note"

        explicit_pid = getattr(mat, "person_id", None) if mat is not None else None
        if explicit_pid is None:
            explicit_pid = next(
                (
                    getattr(f, "person_id", None)
                    for f in rec_facts
                    if getattr(f, "person_id", None) is not None
                ),
                None,
            )
        explicit_pname = getattr(mat, "person_name", None) if mat is not None else None
        if not explicit_pname:
            explicit_pname = next(
                (
                    getattr(f, "person_name", None)
                    for f in rec_facts
                    if getattr(f, "person_name", None)
                ),
                None,
            )

        inferred_pname = ""
        if is_global_scope and not explicit_pname:
            for candidate_text in (title, body, *linked_texts):
                m_prefix = _GLOBAL_PERSON_PREFIX_RE.match(candidate_text.strip())
                if m_prefix is not None:
                    inferred_pname = m_prefix.group(1).strip()
                    break

        rec_person_name = (
            (str(explicit_pname).strip() if explicit_pname else "") or inferred_pname or pname
        )
        if explicit_pid is not None:
            rec_person_id_obj: UUID | str = (
                explicit_pid if isinstance(explicit_pid, UUID) else str(explicit_pid).strip()
            )
        elif is_global_scope and rec_person_name != pname:
            rec_person_id_obj = f"global::{rec_person_name}"
        else:
            rec_person_id_obj = payload.person_id

        rec_pid_str = str(rec_person_id_obj)
        raw_tier = (getattr(mat, "tier", None) if mat is not None else None) or next(
            (getattr(f, "tier", None) for f in rec_facts if getattr(f, "tier", None) is not None),
            None,
        )
        rec_tier = raw_tier if isinstance(raw_tier, Tier) else payload.tier
        person_tiers.setdefault(rec_pid_str, rec_tier)
        person_aliases.setdefault(rec_person_name, (rec_pid_str, rec_person_name))

        taboo_facts = [f for f in rec_facts if f.fact_type is FactType.TABOO]
        is_taboo = bool(taboo_facts)
        is_dietary_taboo = is_taboo and any(
            _DIETARY_TABOO_CUE_RE.search(str(f.content)) for f in taboo_facts
        )
        slot_key = (
            "dietary::allergy" if is_dietary_taboo else ("boundary::taboo" if is_taboo else None)
        )

        entry = SandboxRecordEntry(
            record_id=rec_str,
            person_id=rec_pid_str,
            person_name=rec_person_name,
            tier=rec_tier,
            kind=kind,
            title=title,
            body=body,
            snippet=body[:140],
            happened_on=happened_on,
            source_speaker="narrator",
            has_untrusted_quote=False,
            linked_facts=linked_texts,
        )
        records_map[rec_str] = entry
        children = tuple(
            DecryptedMemoryChildSlice(child_id=str(f.fact_id), text=str(f.content))
            for f in rec_facts
            if str(f.content).strip()
        )
        slices_list.append(
            DecryptedMemorySlice(
                record_id=rec_uuid,
                person_id=rec_person_id_obj,
                person_name=rec_person_name,
                text=f"{title} {body}".strip(),
                children=children,
                slot_key=slot_key,
                is_taboo_or_allergy=is_dietary_taboo,
            )
        )

    sentinel = SentinelTaintTracker(
        mode=mode,
        scoped_person_id=None if is_global_scope else pid_str,
        scoped_tier=payload.tier,
        raw_user_message=payload.user_message,
        person_tiers=person_tiers,
    )
    return AgentMemorySandbox(
        mode=mode,
        scoped_person_id=None if is_global_scope else pid_str,
        records=records_map,
        slices=slices_list,
        person_pages={},
        circle_pages={},
        person_aliases=person_aliases,
        sentinel=sentinel,
        max_rounds=1,
        person_tiers=person_tiers,
    )


def _finalize_companion_output(
    output: CompanionChatOutput,
    *,
    allowed_ids: set[UUID],
    tier: Tier,
    is_global: bool,
    vault: Mapping[str, str],
    streamed_reply_text: str | None = None,
) -> CompanionChatOutput:
    verified = enforce_companion_citations(output, allowed_ids)
    if streamed_reply_text is not None and streamed_reply_text.strip():
        guarded_reply = streamed_reply_text.strip()
    else:
        reply_guard = StreamingSentenceGuard(
            tier=tier,
            pii_vault=vault,
            fallback_on_empty=True,
        )
        guarded_reply = (reply_guard.push(verified.reply_text) + reply_guard.flush()).strip()
        if vault and guarded_reply:
            guarded_reply = rehydrate_pii_tokens(guarded_reply, vault)

    raw_perspectives = [] if is_global else verified.alternative_perspectives
    cleaned_perspectives = [
        cleaned
        for item in raw_perspectives
        if (cleaned := _scrub_and_rehydrate_short_field(item, tier=tier, vault=vault))
    ]
    cleaned_suggestions = [
        cleaned
        for item in verified.actionable_suggestions
        if (cleaned := _scrub_and_rehydrate_short_field(item, tier=tier, vault=vault))
    ]
    cleaned_whisper = (
        _scrub_and_rehydrate_short_field(verified.whisper_note, tier=tier, vault=vault) or None
        if verified.whisper_note
        else None
    )

    rehydrated = verified.model_copy(
        update={
            "reply_text": guarded_reply,
            "whisper_note": cleaned_whisper,
            "alternative_perspectives": cleaned_perspectives,
            "actionable_suggestions": cleaned_suggestions,
        }
    )
    guarded = enforce_companion_output_guard(rehydrated, tier=tier)
    if is_global and guarded.alternative_perspectives:
        guarded = guarded.model_copy(update={"alternative_perspectives": []})
    return guarded


class ModelGateway(ModelGatewayPort):
    """Vendor-neutral AI Model Gateway with PII Vault v2, Cupid 7-Layer Soul, and zero-PII metering."""

    def __init__(
        self,
        settings: Settings,
        *,
        prompts: PromptRegistry | None = None,
        meter: AiCallMeter | None = None,
        clock: Clock | None = None,
        adapters: dict[str, ProviderAdapter] | None = None,
        decision_adapter: GeminiDecisionAdapter | None = None,
        routing_path: Path | None = None,
    ) -> None:
        self._settings = settings
        self._clock = clock or SystemClock()
        self._prompts = prompts or PromptRegistry(settings.prompts_dir)
        self._meter = meter or AiCallMeter()
        self._routing = load_routing_config(routing_path)

        self._heuristic_radar = HeuristicSocialRadar()
        self._has_custom_decision_adapter = decision_adapter is not None
        self._has_custom_gemini_adapter = bool(adapters and "gemini" in adapters)
        self._has_custom_lora_adapter = bool(adapters and "lora" in adapters)
        self._has_custom_lora_extract_adapter = bool(adapters and "lora_extract" in adapters)
        self._decision_adapter = decision_adapter or GeminiDecisionAdapter(
            api_key=settings.gemini_api_key,
            model=settings.gemini_decision_model,
            environment=settings.environment,
        )

        default_adapters: dict[str, ProviderAdapter] = {
            "fake": FakeAdapter(),
            "gemini": GeminiAdapter(
                api_key=settings.gemini_api_key,
                fallback_models=settings.gemini_fallback_models,
            ),
            "dashscope": OpenAICompatibleAdapter(
                provider_name="dashscope",
                api_key=settings.dashscope_api_key,
                base_url=settings.dashscope_base_url,
                default_model=settings.dashscope_extract_model,
            ),
            "ark": OpenAICompatibleAdapter(
                provider_name="ark",
                api_key=settings.ark_api_key,
                base_url=settings.ark_base_url,
                default_model=settings.ark_chat_model,
            ),
            "deepseek": OpenAICompatibleAdapter(
                provider_name="deepseek",
                api_key=settings.deepseek_api_key,
                base_url=settings.deepseek_base_url,
                default_model=settings.deepseek_chat_model,
            ),
            "lora": OpenAICompatibleAdapter(
                provider_name="lora",
                api_key=settings.lora_api_key,
                base_url=settings.lora_base_url,
                default_model=settings.lora_cupid_model,
            ),
        }
        if (
            settings.lora_extract_base_url.strip()
            or settings.ai_primary_provider == "lora_extract"
            or settings.ai_fallback_provider == "lora_extract"
        ):
            default_adapters["lora_extract"] = OpenAICompatibleAdapter(
                provider_name="lora_extract",
                api_key=settings.lora_api_key,
                base_url=settings.lora_extract_base_url,
                default_model=settings.lora_extract_model,
            )
        if adapters:
            default_adapters.update(adapters)
        self._adapters = default_adapters

        self._breakers: dict[str, CircuitBreaker] = {
            name: CircuitBreaker(
                provider_name=name,
                failure_threshold=self._routing.cb_failure_threshold,
                recovery_timeout_seconds=self._routing.cb_recovery_timeout_seconds,
                clock=self._clock,
            )
            for name in self._adapters
        }

    @property
    def prompts(self) -> PromptRegistry:
        return self._prompts

    @property
    def meter(self) -> AiCallMeter:
        return self._meter

    @property
    def semantic_cache_enabled(self) -> bool:
        return False

    def get_circuit_breaker(self, provider: str) -> CircuitBreaker:
        return self._breakers[provider]

    async def assess_social_radar(
        self,
        text: str,
        *,
        tier: Tier | str = "crystal",
        is_global: bool = False,
    ) -> SocialRadarAssessment:
        """Run Organ-0 `GeminiDecisionAdapter` (`0` output tokens) with offline `HeuristicSocialRadar` fallback."""
        masked_text = mask_hard_pii(text or "").masked_text
        decision_model_norm = self._settings.gemini_decision_model.strip().lower()
        use_live_decision = (
            self._settings.environment != "prod_cn"
            and self._settings.ai_primary_provider == "gemini"
            and decision_model_norm not in ("", "none", "heuristic", "disabled")
            and (
                self._has_custom_decision_adapter
                or (
                    bool(self._settings.gemini_api_key.strip())
                    and not self._has_custom_gemini_adapter
                )
            )
        )
        if use_live_decision:
            try:
                return await self._decision_adapter.assess_turn(
                    masked_text,
                    tier=tier,
                    is_global=is_global,
                )
            except Exception:
                return self._heuristic_radar.assess_turn(
                    masked_text,
                    tier=tier,
                    is_global=is_global,
                )
        return self._heuristic_radar.assess_turn(
            masked_text,
            tier=tier,
            is_global=is_global,
        )

    def _assert_provider_allowed(self, provider_name: str) -> None:
        normalized = provider_name.strip().lower()
        if self._settings.environment == "prod_cn" and normalized in _PROD_CN_FORBIDDEN_PROVIDERS:
            raise UpstreamAIError(
                f"Compliance Gate M6: provider '{provider_name}' is prohibited in prod_cn",
                extensions={"provider": provider_name, "environment": "prod_cn"},
            )

    def _is_organ2_lora_configured(self) -> bool:
        return bool(self._has_custom_lora_adapter or self._settings.lora_base_url.strip())

    def _is_organ1_lora_extract_configured(self) -> bool:
        return bool(
            self._has_custom_lora_extract_adapter or self._settings.lora_extract_base_url.strip()
        )

    def _adapter_key_for_task(self, task: str, provider_name: str) -> str:
        if provider_name == "lora_extract":
            return "lora_extract"
        if (
            provider_name == "lora"
            and task in _ORGAN1_LORA_EXTRACT_TASKS
            and self._is_organ1_lora_extract_configured()
            and "lora_extract" in self._adapters
        ):
            return "lora_extract"
        return provider_name

    def _assert_provider_configured(
        self,
        provider_name: str,
        *,
        adapter_key: str | None = None,
    ) -> None:
        if provider_name in ("lora", "lora_extract"):
            if adapter_key == "lora_extract" or provider_name == "lora_extract":
                if (
                    not self._has_custom_lora_extract_adapter
                    and not self._settings.lora_extract_base_url.strip()
                ):
                    raise AdapterPermanentError("LoRA extract base_url is not configured")
                return
            if not self._has_custom_lora_adapter and not self._settings.lora_base_url.strip():
                raise AdapterPermanentError("LoRA base_url is not configured")

    def _provider_chain(self) -> list[str]:
        chain: list[str] = [self._settings.ai_primary_provider]
        fb = self._settings.ai_fallback_provider
        if fb != "none" and fb not in chain:
            chain.append(fb)
        for route_fb in self._routing.fallback_providers:
            if route_fb not in chain:
                chain.append(route_fb)
        for provider_name in chain:
            self._assert_provider_allowed(provider_name)
        return chain

    def _provider_chain_for_task(self, task: str) -> list[str]:
        chain = self._provider_chain()
        if task == "transcribe":
            # Audio ASR MUST NEVER route to text-only Organ-2 (`:8009`) or VLM Organ-1 LoRA endpoints.
            asr_chain = [p for p in chain if p not in ("lora", "lora_extract")]
            if not asr_chain and self._settings.dashscope_api_key.strip():
                self._assert_provider_allowed("dashscope")
                asr_chain = ["dashscope"]
            return asr_chain

        if task in _ORGAN1_LORA_EXTRACT_TASKS:
            organ1_chain: list[str] = []
            for p in chain:
                if p == "lora_extract":
                    if self._is_organ1_lora_extract_configured():
                        organ1_chain.append(p)
                    elif self._is_organ2_lora_configured() and "lora" not in organ1_chain:
                        organ1_chain.append("lora")
                    else:
                        organ1_chain.append(p)
                elif p not in organ1_chain:
                    organ1_chain.append(p)
            return organ1_chain

        non_organ1_chain: list[str] = []
        for p in chain:
            if p == "lora_extract":
                if self._is_organ2_lora_configured() and "lora" not in non_organ1_chain:
                    non_organ1_chain.append("lora")
                continue
            if p == "lora" and not self._is_organ2_lora_configured():
                continue
            if p not in non_organ1_chain:
                non_organ1_chain.append(p)
        return non_organ1_chain

    def _resolve_model(self, task: str, provider: str) -> str:
        s = self._settings
        spec = self._routing.tasks.get(task)
        if provider == "gemini":
            if task in ("ask_relationship", "ask_global_circle"):
                return s.gemini_model_chat
            if task in ("extract_record", "consolidate_memory"):
                if s.gemini_extract_model.strip():
                    return s.gemini_extract_model.strip()
                if spec and "gemini" in spec.models:
                    return spec.models["gemini"]
                return s.gemini_model_chat
            if task == "transcribe":
                return s.gemini_transcribe_model
            if task == "parse_screenshot":
                if s.gemini_vision_model.strip():
                    return s.gemini_vision_model.strip()
                if spec and "gemini" in spec.models:
                    return spec.models["gemini"]
                return s.gemini_model_chat
            return s.gemini_model_fast
        if provider == "dashscope":
            if task == "transcribe":
                return s.dashscope_asr_model
            if task == "parse_screenshot":
                return s.dashscope_vision_model
            return s.dashscope_extract_model
        if provider in ("lora", "lora_extract"):
            if provider == "lora_extract" or task in _ORGAN1_LORA_EXTRACT_TASKS:
                if (
                    task == "parse_screenshot"
                    and spec
                    and "lora" in spec.models
                    and spec.models["lora"]
                    not in ("mw-extract-safety-lora", "mw-extract-safety-lora-v2")
                ):
                    return spec.models["lora"]
                return s.lora_extract_model
            if task in ("ask_relationship", "ask_global_circle", "dream_peer_card"):
                return s.lora_cupid_model
            if task == "transcribe":
                return (
                    spec.models["lora"] if spec and "lora" in spec.models else s.dashscope_asr_model
                )
        if provider == "ark":
            return s.ark_chat_model
        if provider == "deepseek":
            return s.deepseek_chat_model

        if spec and provider in spec.models:
            return spec.models[provider]
        return f"{provider}-default"

    def _resolve_timeout(self, task: str) -> float:
        if task == "safety_classify":
            return self._settings.safety_timeout_seconds
        return self._settings.ai_timeout_seconds

    def _fallback_models_for(self, task: str, provider_name: str) -> tuple[str, ...]:
        if provider_name == "gemini" and task in ("ask_relationship", "ask_global_circle"):
            return tuple(self._settings.gemini_fallback_models)
        return ()

    @staticmethod
    def _json_schema_for(
        provider_name: str,
        schema_cls: type[BaseModel] | None,
    ) -> dict[str, Any] | None:
        if provider_name in ("lora", "lora_extract") and schema_cls is not None:
            return schema_cls.model_json_schema()
        return None

    async def _call_adapter_with_retries(
        self,
        adapter: ProviderAdapter,
        breaker: CircuitBreaker,
        request: AdapterCallRequest,
    ) -> AdapterCallResponse:
        self._assert_provider_allowed(adapter.provider_name)
        self._assert_provider_configured(
            adapter.provider_name,
            adapter_key=breaker.provider_name,
        )

        # Self-hosted vLLM LoRA endpoints use 1-shot fast failover (<50ms) without sleep backoff
        is_fast_fail_lora = adapter.provider_name in ("lora", "lora_extract")
        max_attempts = 1 if is_fast_fail_lora else max(1, self._routing.retry_max_attempts)

        def _on_before_sleep(_retry_state: Any) -> None:
            breaker.record_failure()

        retrying = AsyncRetrying(
            stop=stop_after_attempt(max_attempts),
            wait=wait_exponential_jitter(
                initial=self._routing.retry_initial_wait_seconds,
                max=self._routing.retry_max_wait_seconds,
                jitter=self._routing.retry_jitter_seconds,
            ),
            retry=retry_if_exception_type(AdapterTransientError),
            before_sleep=_on_before_sleep,
            reraise=True,
        )

        try:
            async for attempt in retrying:
                with attempt:
                    resp = await adapter.complete(request)
                    breaker.record_success()
                    return resp
        except AdapterTransientError:
            breaker.record_failure()
            raise

        raise UpstreamAIError("Unreachable retry exhaustion state")

    async def _execute_structured(
        self,
        *,
        scope: UserScope,
        task: str,
        rendered_prompt: RenderedPrompt,
        schema_cls: type[SchemaT],
        structured_context: dict[str, Any],
        media_bytes: bytes | None = None,
        media_mime_type: str | None = None,
        system_instruction: str | None = None,
        thinking_level: ThinkingLevel | None = None,
        custom_vocabulary: tuple[str, ...] = (),
        session: AsyncSession | None = None,
    ) -> tuple[SchemaT, str, str]:
        spec = self._routing.tasks[task]
        timeout_sec = self._resolve_timeout(task)
        provider_chain = self._provider_chain_for_task(task)
        last_error_code = (
            "no_asr_provider"
            if (task == "transcribe" and not provider_chain)
            else "all_providers_failed"
        )

        for provider_name in provider_chain:
            adapter_key = self._adapter_key_for_task(task, provider_name)
            adapter = self._adapters.get(adapter_key)
            if adapter is None:
                continue
            breaker = self._breakers[adapter_key]
            model_name = self._resolve_model(task, provider_name)

            if not breaker.allow_request():
                await self._meter.record(
                    scope=scope,
                    task=task,
                    provider=provider_name,
                    model=model_name,
                    prompt_id=rendered_prompt.prompt_id,
                    prompt_version=rendered_prompt.version,
                    prompt_hash=rendered_prompt.sha256,
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=0,
                    outcome="circuit_open",
                    session=session,
                )
                last_error_code = "circuit_open"
                continue

            enriched_ctx = dict(structured_context)
            enriched_ctx.setdefault("current_local_date", self._clock.now().date().isoformat())
            req = AdapterCallRequest(
                task=task,
                model=model_name,
                prompt=rendered_prompt.rendered_text,
                temperature=spec.temperature,
                timeout_seconds=timeout_sec,
                response_schema=schema_cls,
                media_bytes=media_bytes,
                media_mime_type=media_mime_type,
                structured_context=enriched_ctx,
                system_instruction=system_instruction,
                thinking_level=thinking_level,
                fallback_models=self._fallback_models_for(task, provider_name),
                custom_vocabulary=custom_vocabulary,
                json_schema=self._json_schema_for(provider_name, schema_cls),
            )

            t0 = time.perf_counter()
            try:
                resp = await self._call_adapter_with_retries(adapter, breaker, req)
            except (AdapterError, TimeoutError) as exc:
                lat_ms = int((time.perf_counter() - t0) * 1000)
                outcome = "timeout" if isinstance(exc, TimeoutError) else "upstream_error"
                await self._meter.record(
                    scope=scope,
                    task=task,
                    provider=provider_name,
                    model=model_name,
                    prompt_id=rendered_prompt.prompt_id,
                    prompt_version=rendered_prompt.version,
                    prompt_hash=rendered_prompt.sha256,
                    input_tokens=estimate_token_count(rendered_prompt.rendered_text),
                    output_tokens=0,
                    latency_ms=lat_ms,
                    outcome=outcome,
                    session=session,
                )
                logger.warning(
                    "ai_provider_call_failed",
                    user_id=str(scope.user_id),
                    task=task,
                    provider=provider_name,
                    model=model_name,
                    error_type=type(exc).__name__,
                )
                last_error_code = outcome
                continue

            lat_ms = int((time.perf_counter() - t0) * 1000)
            try:
                parsed = parse_and_validate_json(resp.text, schema_cls)
                if (
                    isinstance(parsed, TranscribeOutput)
                    and resp.transcript_segments
                    and not parsed.segments
                ):
                    parsed = parsed.model_copy(update={"segments": list(resp.transcript_segments)})
                await self._meter.record(
                    scope=scope,
                    task=task,
                    provider=provider_name,
                    model=resp.model,
                    prompt_id=rendered_prompt.prompt_id,
                    prompt_version=rendered_prompt.version,
                    prompt_hash=rendered_prompt.sha256,
                    input_tokens=resp.input_tokens,
                    output_tokens=resp.output_tokens,
                    latency_ms=lat_ms,
                    outcome="ok",
                    session=session,
                )
                return (
                    parsed,
                    rendered_prompt.version_tag,
                    f"{provider_name}:{resp.model}",
                )
            except StructuredOutputValidationError as val_err:
                await self._meter.record(
                    scope=scope,
                    task=task,
                    provider=provider_name,
                    model=resp.model,
                    prompt_id=rendered_prompt.prompt_id,
                    prompt_version=rendered_prompt.version,
                    prompt_hash=rendered_prompt.sha256,
                    input_tokens=resp.input_tokens,
                    output_tokens=resp.output_tokens,
                    latency_ms=lat_ms,
                    outcome="validation_failed",
                    session=session,
                )

                # 1-Shot JSON Repair Retry on same provider
                repair_prompt_str = build_json_repair_prompt(
                    broken_output=resp.text,
                    schema_cls=schema_cls,
                    validation_error=val_err,
                )
                repair_req = AdapterCallRequest(
                    task=task,
                    model=model_name,
                    prompt=repair_prompt_str,
                    temperature=0.0,
                    timeout_seconds=timeout_sec,
                    response_schema=schema_cls,
                    structured_context=structured_context,
                    fallback_models=self._fallback_models_for(task, provider_name),
                    json_schema=self._json_schema_for(provider_name, schema_cls),
                )
                t_rep = time.perf_counter()
                try:
                    rep_resp = await self._call_adapter_with_retries(adapter, breaker, repair_req)
                    rep_lat = int((time.perf_counter() - t_rep) * 1000)
                    repaired = parse_and_validate_json(rep_resp.text, schema_cls)
                    if (
                        isinstance(repaired, TranscribeOutput)
                        and rep_resp.transcript_segments
                        and not repaired.segments
                    ):
                        repaired = repaired.model_copy(
                            update={"segments": list(rep_resp.transcript_segments)}
                        )
                    await self._meter.record(
                        scope=scope,
                        task=task,
                        provider=provider_name,
                        model=rep_resp.model,
                        prompt_id=rendered_prompt.prompt_id,
                        prompt_version=rendered_prompt.version,
                        prompt_hash=rendered_prompt.sha256,
                        input_tokens=rep_resp.input_tokens,
                        output_tokens=rep_resp.output_tokens,
                        latency_ms=rep_lat,
                        outcome="repaired_ok",
                        session=session,
                    )
                    return (
                        repaired,
                        rendered_prompt.version_tag,
                        f"{provider_name}:{rep_resp.model}",
                    )
                except UpstreamAIError:
                    raise
                except Exception as rep_exc:
                    rep_lat = int((time.perf_counter() - t_rep) * 1000)
                    await self._meter.record(
                        scope=scope,
                        task=task,
                        provider=provider_name,
                        model=model_name,
                        prompt_id=rendered_prompt.prompt_id,
                        prompt_version=rendered_prompt.version,
                        prompt_hash=rendered_prompt.sha256,
                        input_tokens=estimate_token_count(repair_prompt_str),
                        output_tokens=0,
                        latency_ms=rep_lat,
                        outcome="repair_failed",
                        session=session,
                    )
                    logger.warning(
                        "ai_json_repair_failed",
                        user_id=str(scope.user_id),
                        task=task,
                        provider=provider_name,
                        error_type=type(rep_exc).__name__,
                    )
                    last_error_code = "repair_failed"
                    continue

        raise UpstreamAIError(
            f"AI task '{task}' failed across configured providers ({last_error_code})",
            extensions={"reason": last_error_code, "task": task},
        )

    # -----------------------------------------------------------------------
    # ModelGatewayPort public methods
    # -----------------------------------------------------------------------

    async def transcribe(
        self,
        *,
        scope: UserScope,
        payload: TranscribeInput,
        session: AsyncSession | None = None,
    ) -> TranscribeOutput:
        masked_names = filter_safe_asr_contact_hotwords(
            [cleaned for n in payload.known_person_names if (cleaned := redact_pii(n).strip())]
        )
        masked_payload = payload.model_copy(update={"known_person_names": masked_names})
        rendered = self._prompts.render(
            "transcribe_audio",
            language=masked_payload.language,
            known_person_names_json=masked_names,
        )
        out, _, _ = await self._execute_structured(
            scope=scope,
            task="transcribe",
            rendered_prompt=rendered,
            schema_cls=TranscribeOutput,
            structured_context={"payload": masked_payload.model_dump()},
            media_bytes=masked_payload.audio_bytes,
            media_mime_type=masked_payload.mime_type,
            custom_vocabulary=tuple(masked_names),
            session=session,
        )
        return out

    async def parse_screenshot(
        self,
        *,
        scope: UserScope,
        image_bytes: bytes,
        mime_type: str,
        target_person_name: str | None = None,
        session: AsyncSession | None = None,
    ) -> ScreenshotParseOutput:
        masked_target = redact_pii(target_person_name).strip() if target_person_name else None
        rendered = self._prompts.render(
            "parse_screenshot",
            target_person_name=masked_target,
        )
        out, _, _ = await self._execute_structured(
            scope=scope,
            task="parse_screenshot",
            rendered_prompt=rendered,
            schema_cls=ScreenshotParseOutput,
            structured_context={"target_person_name": masked_target},
            media_bytes=image_bytes,
            media_mime_type=mime_type,
            session=session,
        )
        return out

    async def extract_record(
        self,
        *,
        scope: UserScope,
        payload: ExtractRecordInput,
        session: AsyncSession | None = None,
        media_bytes: bytes | None = None,
        media_mime_type: str | None = None,
    ) -> tuple[ExtractRecordOutput, str, str]:
        masked_payload, vault = _mask_extract_payload_with_vault(payload)
        known_json = [
            {
                "person_id": str(p.person_id),
                "display_name": p.display_name,
                "aliases": p.aliases,
                "tier": p.tier.value,
                "role_tag": p.role_tag,
            }
            for p in masked_payload.known_persons
        ]
        rendered = self._prompts.render(
            "extract_record",
            current_date=format_extract_calendar_context(masked_payload.current_date),
            route_mode=masked_payload.route_mode,
            input_source=masked_payload.input_source,
            scoped_person_id=(
                str(masked_payload.scoped_person_id)
                if masked_payload.scoped_person_id is not None
                else None
            ),
            scoped_person_tier=(
                masked_payload.scoped_person_tier.value
                if masked_payload.scoped_person_tier is not None
                else None
            ),
            known_persons_json=known_json,
            user_input=masked_payload.text,
        )
        out, prompt_ver, model_profile = await self._execute_structured(
            scope=scope,
            task="extract_record",
            rendered_prompt=rendered,
            schema_cls=ExtractRecordOutput,
            structured_context={"payload": masked_payload.model_dump(mode="json")},
            media_bytes=media_bytes,
            media_mime_type=media_mime_type,
            session=session,
        )
        rehydrated = _rehydrate_extract_output(out, vault)
        return normalize_extract_record_output(payload, rehydrated), prompt_ver, model_profile

    async def _prepare_companion_execution(
        self,
        payload: CompanionChatInput,
        *,
        is_global_scope: bool = False,
        turn_director: str | None = None,
    ) -> _PreparedCompanionExecution:
        is_global = _is_global_companion_payload(payload, is_global_scope=is_global_scope)
        task_name = "ask_global_circle" if is_global else "ask_relationship"
        masked_payload, vault = _mask_companion_payload_with_vault(payload, is_global=is_global)
        tier_str = masked_payload.tier.value

        radar = await self.assess_social_radar(
            masked_payload.user_message,
            tier=tier_str,
            is_global=is_global,
        )
        memguard_md, has_peer_card = _format_companion_memguard_markdown(
            masked_payload,
            is_global=is_global,
        )
        evidence_count = len(self._allowed_record_ids(masked_payload))

        compiled_director, dir_thinking_level = compile_depth1_turn_director(
            emotional_need=radar.emotional_need,
            tier=tier_str,
            person_name=None if is_global else masked_payload.person_name,
            has_peer_card=has_peer_card,
            turn_count=len(masked_payload.recent_turns),
            is_global=is_global,
            evidence_count=evidence_count,
        )
        if turn_director and "<cupid_turn_director>" in turn_director:
            effective_director = turn_director
        elif "<cupid_turn_director>" in masked_payload.user_message:
            effective_director = ""
        else:
            effective_director = compiled_director

        locked_thinking: ThinkingLevel = (
            "high"
            if (dir_thinking_level == "high" or radar.recommended_thinking_level == "high")
            else dir_thinking_level
        )
        max_tl = self._settings.gemini_max_thinking_level
        uses_gemini = (
            self._settings.ai_primary_provider == "gemini"
            or self._settings.ai_fallback_provider == "gemini"
        )
        if max_tl != "auto" and uses_gemini:
            rank_map: dict[ThinkingLevel, int] = {"minimal": 0, "low": 1, "medium": 2, "high": 3}
            if rank_map[locked_thinking] > rank_map[max_tl]:
                locked_thinking = max_tl

        rendered = self._render_companion_prompt(
            masked_payload,
            is_global=is_global,
            memguard_markdown=memguard_md,
            turn_director=effective_director,
        )
        static_sys = build_cupid_static_system_instruction(
            tier=tier_str,
            is_global=is_global,
        )
        if masked_payload.soul_prefs_hint.strip():
            static_sys = (
                f"{static_sys}\n\n# User Soul Preferences\n{masked_payload.soul_prefs_hint.strip()}"
            )
        return _PreparedCompanionExecution(
            task_name=task_name,
            is_global=is_global,
            masked_payload=masked_payload,
            pii_vault=vault,
            rendered_prompt=rendered,
            system_instruction=static_sys,
            thinking_level=locked_thinking,
            radar=radar,
            memguard_markdown=memguard_md,
        )

    async def generate_companion_reply(
        self,
        *,
        scope: UserScope,
        payload: CompanionChatInput,
        session: AsyncSession | None = None,
        is_global_scope: bool = False,
        provider_override: str | None = None,
    ) -> tuple[CompanionChatOutput, str, str]:
        comp_task = (
            "ask_global_circle"
            if _is_global_companion_payload(payload, is_global_scope=is_global_scope)
            else "ask_relationship"
        )
        if provider_override is not None or "lora" in self._provider_chain_for_task(comp_task):
            turn_res = await self.run_companion_agent_turn(
                scope=scope,
                payload=payload,
                sandbox=None,
                is_global_scope=is_global_scope,
                session=session,
                provider_override=provider_override,
            )
            return turn_res.output, turn_res.prompt_version, turn_res.model_profile

        prep = await self._prepare_companion_execution(
            payload,
            is_global_scope=is_global_scope,
        )
        raw_out, prompt_ver, model_profile = await self._execute_structured(
            scope=scope,
            task=prep.task_name,
            rendered_prompt=prep.rendered_prompt,
            schema_cls=CompanionChatOutput,
            structured_context={
                "current_local_date": self._clock.now().date().isoformat(),
                "soul_prefs_hint": prep.masked_payload.soul_prefs_hint,
                "payload": prep.masked_payload.model_dump(mode="json"),
            },
            system_instruction=prep.system_instruction,
            thinking_level=prep.thinking_level,
            session=session,
        )
        allowed_ids = self._allowed_record_ids(prep.masked_payload)
        final_out = _finalize_companion_output(
            raw_out,
            allowed_ids=allowed_ids,
            tier=prep.masked_payload.tier,
            is_global=prep.is_global,
            vault=prep.pii_vault,
        )
        return final_out, prompt_ver, model_profile

    def stream_companion_reply(
        self,
        *,
        scope: UserScope,
        payload: CompanionChatInput,
        session: AsyncSession | None = None,
        is_global_scope: bool = False,
    ) -> CompanionStreamIterator:
        holder: list[CompanionStreamIterator] = []

        async def _gen() -> AsyncIterator[str]:
            prep = await self._prepare_companion_execution(
                payload,
                is_global_scope=is_global_scope,
            )
            task_name = prep.task_name
            masked_payload = prep.masked_payload
            rendered = prep.rendered_prompt
            spec = self._routing.tasks[task_name]
            timeout_sec = self._resolve_timeout(task_name)
            allowed_ids = self._allowed_record_ids(masked_payload)

            last_err: Exception | None = None
            for provider_name in self._provider_chain_for_task(task_name):
                self._assert_provider_allowed(provider_name)
                adapter_key = self._adapter_key_for_task(task_name, provider_name)
                adapter = self._adapters.get(adapter_key)
                if adapter is None:
                    continue
                self._assert_provider_allowed(adapter.provider_name)
                breaker = self._breakers[adapter_key]
                model_name = self._resolve_model(task_name, provider_name)
                if not breaker.allow_request():
                    await self._meter.record(
                        scope=scope,
                        task=task_name,
                        provider=provider_name,
                        model=model_name,
                        prompt_id=rendered.prompt_id,
                        prompt_version=rendered.version,
                        prompt_hash=rendered.sha256,
                        input_tokens=0,
                        output_tokens=0,
                        latency_ms=0,
                        outcome="circuit_open",
                        session=session,
                    )
                    continue

                if provider_name == "lora":
                    eff_sys, eff_prompt = _build_compact_lora_companion_prompt(
                        prep,
                        has_sandbox=False,
                    )
                else:
                    eff_sys = prep.system_instruction
                    eff_prompt = rendered.rendered_text

                req = AdapterCallRequest(
                    task=task_name,
                    model=model_name,
                    prompt=eff_prompt,
                    temperature=spec.temperature,
                    timeout_seconds=timeout_sec,
                    response_schema=CompanionChatOutput,
                    structured_context={
                        "current_local_date": self._clock.now().date().isoformat(),
                        "soul_prefs_hint": masked_payload.soul_prefs_hint,
                        "payload": masked_payload.model_dump(mode="json"),
                    },
                    system_instruction=eff_sys,
                    thinking_level=prep.thinking_level,
                    fallback_models=self._fallback_models_for(task_name, provider_name),
                    json_schema=self._json_schema_for(provider_name, CompanionChatOutput),
                )
                extractor = StreamingReplyExtractor()
                processor = StreamingCitationProcessor(allowed_record_ids=allowed_ids)
                sentence_guard = StreamingSentenceGuard(
                    tier=masked_payload.tier,
                    pii_vault=prep.pii_vault,
                )
                emitted_parts: list[str] = []
                emitted_chars = 0
                t0 = time.perf_counter()
                try:
                    self._assert_provider_configured(
                        adapter.provider_name,
                        adapter_key=adapter_key,
                    )
                    raw_stream = adapter.stream(req)
                    try:
                        async for raw_chunk in raw_stream:
                            body_chunk = extractor.feed(raw_chunk)
                            if body_chunk:
                                cit_chunk = processor.feed(body_chunk)
                                if cit_chunk:
                                    safe_chunk = sentence_guard.push(cit_chunk)
                                    if safe_chunk:
                                        emitted_parts.append(safe_chunk)
                                        emitted_chars += len(safe_chunk)
                                        yield safe_chunk
                    finally:
                        aclose_fn = getattr(raw_stream, "aclose", None)
                        if callable(aclose_fn):
                            await aclose_fn()
                    rem_body = extractor.finalize()
                    cit_tail = (processor.feed(rem_body) if rem_body else "") + processor.flush()
                    safe_tail = (
                        sentence_guard.push(cit_tail) if cit_tail else ""
                    ) + sentence_guard.flush()
                    if safe_tail:
                        emitted_parts.append(safe_tail)
                        emitted_chars += len(safe_tail)
                        yield safe_tail

                    parsed = extractor.parse_structured_output(
                        default_safety=masked_payload.safety_override,
                    )
                    if parsed is not None:
                        guarded_out = _finalize_companion_output(
                            parsed,
                            allowed_ids=allowed_ids,
                            tier=masked_payload.tier,
                            is_global=prep.is_global,
                            vault=prep.pii_vault,
                            streamed_reply_text="".join(emitted_parts),
                        )
                        if holder:
                            holder[0].companion_output = guarded_out

                    breaker.record_success()
                    lat_ms = int((time.perf_counter() - t0) * 1000)
                    await self._meter.record(
                        scope=scope,
                        task=task_name,
                        provider=provider_name,
                        model=model_name,
                        prompt_id=rendered.prompt_id,
                        prompt_version=rendered.version,
                        prompt_hash=rendered.sha256,
                        input_tokens=estimate_token_count(rendered.rendered_text),
                        output_tokens=max(1, (emitted_chars + 1) // 2),
                        latency_ms=lat_ms,
                        outcome="stream_ok",
                        session=session,
                    )
                    return
                except UpstreamAIError:
                    raise
                except Exception as exc:
                    last_err = exc
                    breaker.record_failure()
                    lat_ms = int((time.perf_counter() - t0) * 1000)
                    await self._meter.record(
                        scope=scope,
                        task=task_name,
                        provider=provider_name,
                        model=model_name,
                        prompt_id=rendered.prompt_id,
                        prompt_version=rendered.version,
                        prompt_hash=rendered.sha256,
                        input_tokens=estimate_token_count(rendered.rendered_text),
                        output_tokens=max(0, emitted_chars // 2),
                        latency_ms=lat_ms,
                        outcome="stream_error",
                        session=session,
                    )
                    if emitted_chars > 0:
                        # Cannot seamlessly restart mid-stream on fallback if bytes already yielded
                        break

            raise UpstreamAIError(
                "Streaming companion reply failed across configured providers"
            ) from last_err

        wrapper = CompanionStreamIterator(_gen())
        holder.append(wrapper)
        return wrapper

    @staticmethod
    def _parse_discovered_record_uuids(raw_ids: AbstractSet[str]) -> set[UUID]:
        parsed: set[UUID] = set()
        for raw in raw_ids:
            cleaned = str(raw).strip().strip("[]")
            if cleaned.lower().startswith("rec_"):
                cleaned = cleaned[4:].strip()
            try:
                parsed.add(UUID(cleaned))
            except ValueError:
                continue
        return parsed

    @staticmethod
    def _mask_text_merging_vault(text: str, vault: PiiVaultMap) -> str:
        if not text:
            return text
        masked, sub_vault = mask_pii_with_vault(text)
        if not sub_vault:
            return masked
        if not vault:
            vault.update(sub_vault)
            return masked

        reverse_existing = {val: tok for tok, val in vault.items()}
        next_idx = len(vault) + 50
        remapped = masked
        for sub_tok, raw_val in sub_vault.items():
            existing_tok = reverse_existing.get(raw_val)
            if existing_tok is not None:
                if existing_tok != sub_tok:
                    remapped = remapped.replace(sub_tok, existing_tok)
                continue
            if sub_tok not in vault:
                vault[sub_tok] = raw_val
                reverse_existing[raw_val] = sub_tok
            else:
                kind_prefix = sub_tok.strip("[]").split("_", 1)[0]
                fresh_tok = f"[{kind_prefix}_{next_idx}]"
                next_idx += 1
                vault[fresh_tok] = raw_val
                reverse_existing[raw_val] = fresh_tok
                remapped = remapped.replace(sub_tok, fresh_tok)
        return remapped

    @staticmethod
    def _clean_and_rehydrate_commentary(
        raw_commentary: str,
        vault: Mapping[str, str],
    ) -> str:
        cleaned = " ".join(raw_commentary.split()).strip()
        if not cleaned:
            return ""
        if vault:
            cleaned = rehydrate_pii_tokens(cleaned, vault)
        cleaned = strip_forbidden_dev_jargon(cleaned)
        return cleaned[:160].strip()

    @staticmethod
    def _rehydrate_proposed_card(
        card: ProposedActionCard,
        vault: Mapping[str, str],
    ) -> ProposedActionCard:
        title = rehydrate_pii_tokens(card.title, vault) if vault else card.title
        body = rehydrate_pii_tokens(card.preview_body, vault) if vault else card.preview_body
        clean_title = strip_forbidden_dev_jargon(title).strip() or card.title
        clean_body = strip_forbidden_dev_jargon(body).strip() or card.preview_body
        return card.model_copy(
            update={
                "title": clean_title,
                "preview_body": clean_body,
            }
        )

    def _parse_user_channel_companion_output(
        self,
        raw_user_text: str,
        *,
        default_safety: Any,
    ) -> CompanionChatOutput:
        cleaned = raw_user_text.strip()
        try:
            return parse_and_validate_json(cleaned, CompanionChatOutput)
        except StructuredOutputValidationError:
            extractor = StreamingReplyExtractor()
            extractor.feed(cleaned)
            extractor.finalize()
            parsed = extractor.parse_structured_output(
                default_safety=default_safety,
                fallback_reply=cleaned,
            )
            if parsed is not None:
                return parsed
            raise

    async def run_companion_agent_turn(
        self,
        *,
        scope: UserScope,
        payload: CompanionChatInput,
        sandbox: AgentMemorySandbox | None = None,
        initial_allowed_record_ids: AbstractSet[UUID] | None = None,
        is_global_scope: bool = False,
        session: AsyncSession | None = None,
        provider_override: str | None = None,
    ) -> CompanionAgentTurnResult:
        """Execute bounded `<= 3`-round `ATEM` companion loop (non-streaming JSON path)."""
        prep = await self._prepare_companion_execution(
            payload,
            is_global_scope=is_global_scope,
        )
        task_name = prep.task_name
        masked_payload = prep.masked_payload
        rendered = prep.rendered_prompt
        spec = self._routing.tasks[task_name]
        timeout_sec = self._resolve_timeout(task_name)
        base_allowed_ids = set(
            initial_allowed_record_ids
            if initial_allowed_record_ids is not None
            else self._allowed_record_ids(masked_payload)
        )
        max_tool_rounds = sandbox.max_rounds if sandbox is not None else 0
        tool_decls = CUPID_ATEM_TOOL_DECLARATIONS if sandbox is not None else ()
        last_error_code = "all_providers_failed"

        if provider_override is not None:
            self._assert_provider_allowed(provider_override)
            provider_chain = [provider_override]
        else:
            provider_chain = self._provider_chain_for_task(task_name)

        for provider_name in provider_chain:
            adapter_key = self._adapter_key_for_task(task_name, provider_name)
            adapter = self._adapters.get(adapter_key)
            if adapter is None:
                continue
            breaker = self._breakers[adapter_key]
            model_name = self._resolve_model(task_name, provider_name)

            if not breaker.allow_request():
                await self._meter.record(
                    scope=scope,
                    task=task_name,
                    provider=provider_name,
                    model=model_name,
                    prompt_id=rendered.prompt_id,
                    prompt_version=rendered.version,
                    prompt_hash=rendered.sha256,
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=0,
                    outcome="circuit_open",
                    session=session,
                )
                last_error_code = "circuit_open"
                continue

            if provider_name == "lora":
                eff_sys, eff_prompt = _build_compact_lora_companion_prompt(
                    prep,
                    has_sandbox=sandbox is not None,
                )
            else:
                eff_sys = prep.system_instruction
                eff_prompt = rendered.rendered_text

            allowed_ids = set(base_allowed_ids)
            turn_vault: PiiVaultMap = dict(prep.pii_vault)
            commentary_steps: list[str] = []
            proposed_cards: list[ProposedActionCard] = []
            conversation_messages: list[dict[str, Any]] = [{"role": "user", "content": eff_prompt}]
            total_in_tok = 0
            total_out_tok = 0
            t0 = time.perf_counter()
            final_user_text = ""
            final_resp_model = model_name
            provider_failed = False
            use_raw_atem = (provider_name == "lora") and (sandbox is not None)
            for round_idx in range(max_tool_rounds + 1):
                is_final_forced_round = round_idx == max_tool_rounds and round_idx > 0
                active_tools = () if is_final_forced_round else tool_decls
                if is_final_forced_round:
                    forced_msg = (
                        "已达最大工具检索轮次，请直接基于现有证据在 <|channel|>user 输出最终 JSON 回复。"
                        if provider_name == "lora"
                        else "已达最大工具检索轮次，请直接基于现有证据输出符合 CompanionChatOutput 的合法 JSON 回复。"
                    )
                    conversation_messages.append({"role": "user", "content": forced_msg})

                req = AdapterCallRequest(
                    task=task_name,
                    model=model_name,
                    prompt=eff_prompt,
                    temperature=spec.temperature,
                    timeout_seconds=timeout_sec,
                    response_schema=CompanionChatOutput,
                    structured_context={
                        "current_local_date": self._clock.now().date().isoformat(),
                        "soul_prefs_hint": masked_payload.soul_prefs_hint,
                        "payload": masked_payload.model_dump(mode="json"),
                    },
                    system_instruction=eff_sys,
                    thinking_level=prep.thinking_level,
                    fallback_models=self._fallback_models_for(task_name, provider_name),
                    json_schema=(
                        None
                        if use_raw_atem
                        else self._json_schema_for(provider_name, CompanionChatOutput)
                    ),
                    messages=tuple(conversation_messages),
                    tools=active_tools,
                    raw_atem_passthrough=use_raw_atem,
                )

                try:
                    resp = await self._call_adapter_with_retries(adapter, breaker, req)
                except (AdapterError, TimeoutError) as exc:
                    lat_ms = int((time.perf_counter() - t0) * 1000)
                    outcome = "timeout" if isinstance(exc, TimeoutError) else "upstream_error"
                    await self._meter.record(
                        scope=scope,
                        task=task_name,
                        provider=provider_name,
                        model=model_name,
                        prompt_id=rendered.prompt_id,
                        prompt_version=rendered.version,
                        prompt_hash=rendered.sha256,
                        input_tokens=max(
                            total_in_tok, estimate_token_count(rendered.rendered_text)
                        ),
                        output_tokens=total_out_tok,
                        latency_ms=lat_ms,
                        outcome=outcome,
                        session=session,
                    )
                    last_error_code = outcome
                    provider_failed = True
                    break

                total_in_tok += resp.input_tokens
                total_out_tok += resp.output_tokens
                final_resp_model = resp.model

                parser = AtemStreamingParser()
                if resp.tool_calls:
                    parser.ingest_openai_tool_calls(resp.tool_calls)
                parser.feed(resp.text)
                parsed_round = parser.finalize()

                if parsed_round.commentary_text.strip():
                    clean_comm = self._clean_and_rehydrate_commentary(
                        parsed_round.commentary_text,
                        turn_vault,
                    )
                    if clean_comm:
                        commentary_steps.append(clean_comm)

                active_sandbox = sandbox
                synthesized_ephemeral = False
                if (
                    active_sandbox is None
                    and parsed_round.tool_calls
                    and not parsed_round.user_text.strip()
                    and not is_final_forced_round
                ):
                    active_sandbox = _build_ephemeral_payload_sandbox(
                        masked_payload,
                        is_global_scope=prep.is_global,
                    )
                    synthesized_ephemeral = True

                if (
                    parsed_round.tool_calls
                    and active_sandbox is not None
                    and not is_final_forced_round
                ):
                    prev_card_count = len(active_sandbox.proposed_cards)
                    tool_results = active_sandbox.execute_round(parsed_round.tool_calls)
                    discovered = self._parse_discovered_record_uuids(
                        active_sandbox.discovered_record_ids
                    )
                    allowed_ids.update(discovered)

                    for raw_card in active_sandbox.proposed_cards[prev_card_count:]:
                        proposed_cards.append(self._rehydrate_proposed_card(raw_card, turn_vault))

                    if not parsed_round.user_text.strip():
                        raw_results_xml = format_atem_function_results(tool_results)
                        masked_results_xml = self._mask_text_merging_vault(
                            raw_results_xml,
                            turn_vault,
                        )
                        assistant_turn_content = resp.text
                        if not assistant_turn_content.strip() and parsed_round.tool_calls:
                            assistant_turn_content = (
                                "<atem:function_calls>"
                                + json.dumps(
                                    [
                                        {
                                            "id": tc.call_id,
                                            "name": tc.name,
                                            "arguments": dict(tc.arguments),
                                        }
                                        for tc in parsed_round.tool_calls
                                    ],
                                    ensure_ascii=False,
                                )
                                + "</atem:function_calls>"
                            )
                        conversation_messages.append(
                            {"role": "assistant", "content": assistant_turn_content}
                        )
                        conversation_messages.append(
                            {"role": "tool", "content": masked_results_xml}
                        )
                        if synthesized_ephemeral:
                            is_lora_target = (
                                provider_name == "lora" or adapter.provider_name == "lora"
                            )
                            forced_ephemeral_msg = (
                                "已返回手帐检索结果，请直接基于现有证据在 <|channel|>user 输出最终 JSON 回复。"
                                if is_lora_target
                                else "已返回手帐检索结果，请直接基于现有证据输出符合 CompanionChatOutput 的合法 JSON 回复。"
                            )
                            conversation_messages.append(
                                {"role": "user", "content": forced_ephemeral_msg}
                            )
                            followup_req = AdapterCallRequest(
                                task=task_name,
                                model=model_name,
                                prompt=eff_prompt,
                                temperature=spec.temperature,
                                timeout_seconds=timeout_sec,
                                response_schema=CompanionChatOutput,
                                structured_context={
                                    "current_local_date": self._clock.now().date().isoformat(),
                                    "soul_prefs_hint": masked_payload.soul_prefs_hint,
                                    "payload": masked_payload.model_dump(mode="json"),
                                },
                                system_instruction=eff_sys,
                                thinking_level=prep.thinking_level,
                                fallback_models=self._fallback_models_for(task_name, provider_name),
                                json_schema=self._json_schema_for(
                                    provider_name,
                                    CompanionChatOutput,
                                ),
                                messages=tuple(conversation_messages),
                                tools=(),
                                raw_atem_passthrough=False,
                                chat_template_kwargs=(
                                    {"force_user_channel_prefill": True} if is_lora_target else None
                                ),
                            )
                            try:
                                followup_resp = await self._call_adapter_with_retries(
                                    adapter,
                                    breaker,
                                    followup_req,
                                )
                            except (AdapterError, TimeoutError) as exc:
                                lat_ms = int((time.perf_counter() - t0) * 1000)
                                outcome = (
                                    "timeout" if isinstance(exc, TimeoutError) else "upstream_error"
                                )
                                await self._meter.record(
                                    scope=scope,
                                    task=task_name,
                                    provider=provider_name,
                                    model=model_name,
                                    prompt_id=rendered.prompt_id,
                                    prompt_version=rendered.version,
                                    prompt_hash=rendered.sha256,
                                    input_tokens=max(
                                        total_in_tok,
                                        estimate_token_count(rendered.rendered_text),
                                    ),
                                    output_tokens=total_out_tok,
                                    latency_ms=lat_ms,
                                    outcome=outcome,
                                    session=session,
                                )
                                last_error_code = outcome
                                provider_failed = True
                                break

                            total_in_tok += followup_resp.input_tokens
                            total_out_tok += followup_resp.output_tokens
                            final_resp_model = followup_resp.model
                            followup_parser = AtemStreamingParser()
                            followup_parser.feed(followup_resp.text)
                            followup_parsed = followup_parser.finalize()
                            if followup_parsed.commentary_text.strip():
                                clean_comm = self._clean_and_rehydrate_commentary(
                                    followup_parsed.commentary_text,
                                    turn_vault,
                                )
                                if clean_comm:
                                    commentary_steps.append(clean_comm)
                            final_user_text = (
                                followup_parsed.user_text.strip() or followup_resp.text.strip()
                            )
                            break
                        continue

                final_user_text = parsed_round.user_text.strip() or resp.text.strip()
                break

            if provider_failed:
                continue

            lat_ms = int((time.perf_counter() - t0) * 1000)
            try:
                raw_out = self._parse_user_channel_companion_output(
                    final_user_text,
                    default_safety=masked_payload.safety_override,
                )
                await self._meter.record(
                    scope=scope,
                    task=task_name,
                    provider=provider_name,
                    model=final_resp_model,
                    prompt_id=rendered.prompt_id,
                    prompt_version=rendered.version,
                    prompt_hash=rendered.sha256,
                    input_tokens=total_in_tok,
                    output_tokens=total_out_tok,
                    latency_ms=lat_ms,
                    outcome="ok",
                    session=session,
                )
            except StructuredOutputValidationError as val_err:
                await self._meter.record(
                    scope=scope,
                    task=task_name,
                    provider=provider_name,
                    model=final_resp_model,
                    prompt_id=rendered.prompt_id,
                    prompt_version=rendered.version,
                    prompt_hash=rendered.sha256,
                    input_tokens=total_in_tok,
                    output_tokens=total_out_tok,
                    latency_ms=lat_ms,
                    outcome="validation_failed",
                    session=session,
                )
                repair_prompt_str = build_json_repair_prompt(
                    broken_output=final_user_text,
                    schema_cls=CompanionChatOutput,
                    validation_error=val_err,
                )
                repair_req = AdapterCallRequest(
                    task=task_name,
                    model=model_name,
                    prompt=repair_prompt_str,
                    temperature=0.0,
                    timeout_seconds=timeout_sec,
                    response_schema=CompanionChatOutput,
                    structured_context={
                        "current_local_date": self._clock.now().date().isoformat(),
                        "soul_prefs_hint": masked_payload.soul_prefs_hint,
                        "payload": masked_payload.model_dump(mode="json"),
                    },
                    fallback_models=self._fallback_models_for(task_name, provider_name),
                    json_schema=self._json_schema_for(provider_name, CompanionChatOutput),
                )
                t_rep = time.perf_counter()
                try:
                    rep_resp = await self._call_adapter_with_retries(adapter, breaker, repair_req)
                    rep_lat = int((time.perf_counter() - t_rep) * 1000)
                    raw_out = parse_and_validate_json(rep_resp.text, CompanionChatOutput)
                    final_resp_model = rep_resp.model
                    await self._meter.record(
                        scope=scope,
                        task=task_name,
                        provider=provider_name,
                        model=rep_resp.model,
                        prompt_id=rendered.prompt_id,
                        prompt_version=rendered.version,
                        prompt_hash=rendered.sha256,
                        input_tokens=rep_resp.input_tokens,
                        output_tokens=rep_resp.output_tokens,
                        latency_ms=rep_lat,
                        outcome="repaired_ok",
                        session=session,
                    )
                except UpstreamAIError:
                    raise
                except Exception:
                    last_error_code = "repair_failed"
                    continue

            final_out = _finalize_companion_output(
                raw_out,
                allowed_ids=allowed_ids,
                tier=masked_payload.tier,
                is_global=prep.is_global,
                vault=turn_vault,
            )
            return CompanionAgentTurnResult(
                output=final_out,
                prompt_version=rendered.version_tag,
                model_profile=f"{provider_name}:{final_resp_model}",
                allowed_record_ids=frozenset(allowed_ids),
                commentary_steps=commentary_steps,
                proposed_cards=proposed_cards,
            )

        raise UpstreamAIError(
            f"AI task '{task_name}' failed across configured providers ({last_error_code})",
            extensions={"reason": last_error_code, "task": task_name},
        )

    def stream_companion_agent_turn(
        self,
        *,
        scope: UserScope,
        payload: CompanionChatInput,
        sandbox: AgentMemorySandbox | None = None,
        initial_allowed_record_ids: AbstractSet[UUID] | None = None,
        is_global_scope: bool = False,
        session: AsyncSession | None = None,
        provider_override: str | None = None,
    ) -> CompanionAgentStreamIterator:
        """Stream bounded `<= 3`-round `ATEM` events (`commentary`, `action_card`, `user_delta`)."""
        holder: list[CompanionAgentStreamIterator] = []

        async def _gen() -> AsyncIterator[CompanionAgentStreamEvent]:
            prep = await self._prepare_companion_execution(
                payload,
                is_global_scope=is_global_scope,
            )
            task_name = prep.task_name
            masked_payload = prep.masked_payload
            rendered = prep.rendered_prompt
            spec = self._routing.tasks[task_name]
            timeout_sec = self._resolve_timeout(task_name)
            base_allowed_ids = set(
                initial_allowed_record_ids
                if initial_allowed_record_ids is not None
                else self._allowed_record_ids(masked_payload)
            )
            max_tool_rounds = sandbox.max_rounds if sandbox is not None else 0
            tool_decls = CUPID_ATEM_TOOL_DECLARATIONS if sandbox is not None else ()

            if provider_override is not None:
                self._assert_provider_allowed(provider_override)
                provider_chain = [provider_override]
            else:
                provider_chain = self._provider_chain_for_task(task_name)

            # Preserve completed tool rounds across pre-user_delta provider failover
            allowed_ids = set(base_allowed_ids)
            turn_vault: PiiVaultMap = dict(prep.pii_vault)
            commentary_steps: list[str] = []
            proposed_cards: list[ProposedActionCard] = []
            conversation_messages: list[dict[str, Any]] = [
                {"role": "user", "content": rendered.rendered_text}
            ]
            commentary_step_seq = 0
            start_round = 0
            effective_max_tool_rounds = max_tool_rounds
            ephemeral_followup_active = False

            last_err: Exception | None = None
            last_error_code = "all_providers_failed"
            for provider_name in provider_chain:
                self._assert_provider_allowed(provider_name)
                adapter_key = self._adapter_key_for_task(task_name, provider_name)
                adapter = self._adapters.get(adapter_key)
                if adapter is None:
                    continue
                self._assert_provider_allowed(adapter.provider_name)
                breaker = self._breakers[adapter_key]
                model_name = self._resolve_model(task_name, provider_name)
                if not breaker.allow_request():
                    await self._meter.record(
                        scope=scope,
                        task=task_name,
                        provider=provider_name,
                        model=model_name,
                        prompt_id=rendered.prompt_id,
                        prompt_version=rendered.version,
                        prompt_hash=rendered.sha256,
                        input_tokens=0,
                        output_tokens=0,
                        latency_ms=0,
                        outcome="circuit_open",
                        session=session,
                    )
                    last_error_code = "circuit_open"
                    continue

                if provider_name == "lora":
                    eff_sys, eff_prompt = _build_compact_lora_companion_prompt(
                        prep,
                        has_sandbox=sandbox is not None,
                    )
                else:
                    eff_sys = prep.system_instruction
                    eff_prompt = rendered.rendered_text

                if start_round == 0:
                    conversation_messages = [{"role": "user", "content": eff_prompt}]

                extractor = StreamingReplyExtractor()
                processor = StreamingCitationProcessor(allowed_record_ids=allowed_ids)
                sentence_guard = StreamingSentenceGuard(
                    tier=masked_payload.tier,
                    pii_vault=turn_vault,
                )
                emitted_parts: list[str] = []
                emitted_chars = 0
                total_in_tok = estimate_token_count(eff_prompt)
                total_out_tok = 0
                t0 = time.perf_counter()
                is_lora_target = provider_name == "lora" or adapter.provider_name == "lora"
                use_raw_atem = (provider_name == "lora") and (sandbox is not None)

                try:
                    self._assert_provider_configured(
                        adapter.provider_name,
                        adapter_key=adapter_key,
                    )
                    round_idx = start_round
                    while round_idx <= effective_max_tool_rounds:
                        is_final_forced_round = (
                            round_idx == effective_max_tool_rounds and round_idx > 0
                        )
                        active_tools = (
                            ()
                            if (is_final_forced_round or ephemeral_followup_active)
                            else tool_decls
                        )
                        round_raw_atem = use_raw_atem and not ephemeral_followup_active
                        round_chat_template_kwargs = (
                            {"force_user_channel_prefill": True}
                            if (ephemeral_followup_active and is_lora_target)
                            else None
                        )

                        round_messages = list(conversation_messages)
                        if is_final_forced_round:
                            if ephemeral_followup_active:
                                forced_msg = (
                                    "已返回手帐检索结果，请直接基于现有证据在 <|channel|>user 输出最终 JSON 回复。"
                                    if is_lora_target
                                    else "已返回手帐检索结果，请直接基于现有证据输出符合 CompanionChatOutput 的合法 JSON 回复。"
                                )
                            else:
                                forced_msg = (
                                    "已达最大工具检索轮次，请直接基于现有证据在 <|channel|>user 输出最终 JSON 回复。"
                                    if is_lora_target
                                    else "已达最大工具检索轮次，请直接基于现有证据输出符合 CompanionChatOutput 的合法 JSON 回复。"
                                )
                            round_messages.append({"role": "user", "content": forced_msg})
                            total_in_tok += estimate_token_count(forced_msg)

                        req = AdapterCallRequest(
                            task=task_name,
                            model=model_name,
                            prompt=eff_prompt,
                            temperature=spec.temperature,
                            timeout_seconds=timeout_sec,
                            response_schema=CompanionChatOutput,
                            structured_context={
                                "current_local_date": self._clock.now().date().isoformat(),
                                "soul_prefs_hint": masked_payload.soul_prefs_hint,
                                "payload": masked_payload.model_dump(mode="json"),
                            },
                            system_instruction=eff_sys,
                            thinking_level=prep.thinking_level,
                            fallback_models=self._fallback_models_for(task_name, provider_name),
                            json_schema=(
                                None
                                if round_raw_atem
                                else self._json_schema_for(provider_name, CompanionChatOutput)
                            ),
                            messages=tuple(round_messages),
                            tools=active_tools,
                            raw_atem_passthrough=round_raw_atem,
                            chat_template_kwargs=round_chat_template_kwargs,
                        )

                        atem_parser = AtemStreamingParser()
                        raw_round_chunks: list[str] = []
                        round_comm_parts: list[str] = []
                        round_comm_emitted = False
                        streamed_user_raw_len = 0

                        raw_stream = adapter.stream(req)
                        try:
                            async for raw_chunk in raw_stream:
                                if not raw_chunk:
                                    continue
                                raw_round_chunks.append(raw_chunk)
                                step_delta = atem_parser.feed(raw_chunk)
                                if step_delta.commentary_delta:
                                    round_comm_parts.append(step_delta.commentary_delta)
                                if step_delta.user_delta:
                                    if round_comm_parts and not round_comm_emitted:
                                        round_comm_emitted = True
                                        clean_comm = self._clean_and_rehydrate_commentary(
                                            "".join(round_comm_parts),
                                            turn_vault,
                                        )
                                        if clean_comm:
                                            commentary_step_seq += 1
                                            commentary_steps.append(clean_comm)
                                            yield CompanionAgentStreamEvent(
                                                kind="commentary",
                                                step=commentary_step_seq,
                                                text=clean_comm,
                                                tool_names=(),
                                            )

                                    streamed_user_raw_len += len(step_delta.user_delta)
                                    body_chunk = extractor.feed(step_delta.user_delta)
                                    if body_chunk:
                                        cit_chunk = processor.feed(body_chunk)
                                        if cit_chunk:
                                            safe_chunk = sentence_guard.push(cit_chunk)
                                            if safe_chunk:
                                                emitted_parts.append(safe_chunk)
                                                emitted_chars += len(safe_chunk)
                                                yield CompanionAgentStreamEvent(
                                                    kind="user_delta",
                                                    text=safe_chunk,
                                                )
                        finally:
                            aclose_fn = getattr(raw_stream, "aclose", None)
                            if callable(aclose_fn):
                                await aclose_fn()

                        total_out_tok += estimate_token_count("".join(raw_round_chunks))
                        parsed_round = atem_parser.finalize()
                        if len(parsed_round.user_text) > streamed_user_raw_len:
                            unflushed_user = parsed_round.user_text[streamed_user_raw_len:]
                            body_chunk = extractor.feed(unflushed_user)
                            if body_chunk:
                                cit_chunk = processor.feed(body_chunk)
                                if cit_chunk:
                                    safe_chunk = sentence_guard.push(cit_chunk)
                                    if safe_chunk:
                                        emitted_parts.append(safe_chunk)
                                        emitted_chars += len(safe_chunk)
                                        yield CompanionAgentStreamEvent(
                                            kind="user_delta",
                                            text=safe_chunk,
                                        )

                        tool_names_tuple = tuple(c.name for c in parsed_round.tool_calls)
                        if parsed_round.commentary_text.strip() and not round_comm_emitted:
                            round_comm_emitted = True
                            clean_comm = self._clean_and_rehydrate_commentary(
                                parsed_round.commentary_text,
                                turn_vault,
                            )
                            if clean_comm:
                                commentary_step_seq += 1
                                commentary_steps.append(clean_comm)
                                yield CompanionAgentStreamEvent(
                                    kind="commentary",
                                    step=commentary_step_seq,
                                    text=clean_comm,
                                    tool_names=tool_names_tuple,
                                )

                        active_sandbox = sandbox
                        synthesized_ephemeral = False
                        if (
                            active_sandbox is None
                            and parsed_round.tool_calls
                            and not parsed_round.user_text.strip()
                            and not is_final_forced_round
                        ):
                            active_sandbox = _build_ephemeral_payload_sandbox(
                                masked_payload,
                                is_global_scope=prep.is_global,
                            )
                            synthesized_ephemeral = True

                        if (
                            parsed_round.tool_calls
                            and active_sandbox is not None
                            and not is_final_forced_round
                        ):
                            prev_card_count = len(active_sandbox.proposed_cards)
                            tool_results = active_sandbox.execute_round(parsed_round.tool_calls)
                            discovered = (
                                self._parse_discovered_record_uuids(
                                    active_sandbox.discovered_record_ids
                                )
                                - allowed_ids
                            )
                            if discovered:
                                allowed_ids.update(discovered)
                                processor.allowed_record_ids.update(discovered)
                                yield CompanionAgentStreamEvent(
                                    kind="discovered_records",
                                    discovered_record_ids=frozenset(discovered),
                                )

                            for raw_card in active_sandbox.proposed_cards[prev_card_count:]:
                                clean_card = self._rehydrate_proposed_card(raw_card, turn_vault)
                                proposed_cards.append(clean_card)
                                yield CompanionAgentStreamEvent(
                                    kind="action_card",
                                    card=clean_card,
                                )

                            if not parsed_round.user_text.strip():
                                raw_results_xml = format_atem_function_results(tool_results)
                                masked_results_xml = self._mask_text_merging_vault(
                                    raw_results_xml,
                                    turn_vault,
                                )
                                sentence_guard.update_pii_vault(turn_vault)
                                total_in_tok += estimate_token_count(masked_results_xml)
                                conversation_messages.append(
                                    {"role": "assistant", "content": "".join(raw_round_chunks)}
                                )
                                conversation_messages.append(
                                    {"role": "tool", "content": masked_results_xml}
                                )
                                if synthesized_ephemeral:
                                    ephemeral_followup_active = True
                                    effective_max_tool_rounds = max(
                                        effective_max_tool_rounds, round_idx + 1
                                    )
                                start_round = round_idx + 1
                                round_idx += 1
                                continue

                        break

                    rem_body = extractor.finalize()
                    cit_tail = (processor.feed(rem_body) if rem_body else "") + processor.flush()
                    safe_tail = (
                        sentence_guard.push(cit_tail) if cit_tail else ""
                    ) + sentence_guard.flush()
                    if safe_tail:
                        emitted_parts.append(safe_tail)
                        emitted_chars += len(safe_tail)
                        yield CompanionAgentStreamEvent(
                            kind="user_delta",
                            text=safe_tail,
                        )

                    assembled_reply = "".join(emitted_parts)
                    parsed_out = extractor.parse_structured_output(
                        default_safety=masked_payload.safety_override,
                        fallback_reply=assembled_reply,
                    )
                    if emitted_chars == 0:
                        recovered_text = (
                            parsed_out.reply_text.strip()
                            if parsed_out is not None and parsed_out.reply_text.strip()
                            else ""
                        )
                        if recovered_text:
                            rec_proc = StreamingCitationProcessor(allowed_record_ids=allowed_ids)
                            rec_guard = StreamingSentenceGuard(
                                tier=masked_payload.tier,
                                pii_vault=turn_vault,
                                fallback_on_empty=True,
                            )
                            rec_cit = rec_proc.feed(recovered_text) + rec_proc.flush()
                            rec_safe = (rec_guard.push(rec_cit) + rec_guard.flush()).strip()
                            if rec_safe:
                                emitted_parts.append(rec_safe)
                                emitted_chars += len(rec_safe)
                                assembled_reply = rec_safe
                                yield CompanionAgentStreamEvent(
                                    kind="user_delta",
                                    text=rec_safe,
                                )

                    if emitted_chars == 0:
                        fallback_reply = (
                            SILVER_SAFE_REPLACEMENT
                            if masked_payload.tier is Tier.SILVER
                            else DEFAULT_SAFE_REPLACEMENT
                        )
                        emitted_parts.append(fallback_reply)
                        emitted_chars = len(fallback_reply)
                        assembled_reply = fallback_reply
                        yield CompanionAgentStreamEvent(
                            kind="user_delta",
                            text=fallback_reply,
                        )

                    if parsed_out is None:
                        parsed_out = CompanionChatOutput(
                            safety_flag=masked_payload.safety_override,
                            reply_text=assembled_reply,
                        )

                    guarded_out = _finalize_companion_output(
                        parsed_out,
                        allowed_ids=allowed_ids,
                        tier=masked_payload.tier,
                        is_global=prep.is_global,
                        vault=turn_vault,
                        streamed_reply_text=assembled_reply,
                    )
                    if holder:
                        holder[0].turn_result = CompanionAgentTurnResult(
                            output=guarded_out,
                            prompt_version=rendered.version_tag,
                            model_profile=f"{provider_name}:{model_name}",
                            allowed_record_ids=frozenset(allowed_ids),
                            commentary_steps=commentary_steps,
                            proposed_cards=proposed_cards,
                        )

                    breaker.record_success()
                    lat_ms = int((time.perf_counter() - t0) * 1000)
                    await self._meter.record(
                        scope=scope,
                        task=task_name,
                        provider=provider_name,
                        model=model_name,
                        prompt_id=rendered.prompt_id,
                        prompt_version=rendered.version,
                        prompt_hash=rendered.sha256,
                        input_tokens=total_in_tok,
                        output_tokens=max(1, total_out_tok or ((emitted_chars + 1) // 2)),
                        latency_ms=lat_ms,
                        outcome="stream_ok",
                        session=session,
                    )
                    return
                except asyncio.CancelledError:
                    lat_ms = int((time.perf_counter() - t0) * 1000)
                    logger.info(
                        "ai_agent_stream_cancelled",
                        user_id=str(scope.user_id),
                        task=task_name,
                        provider=provider_name,
                        latency_ms=lat_ms,
                    )
                    raise
                except UpstreamAIError:
                    raise
                except Exception as exc:
                    last_err = exc
                    breaker.record_failure()
                    outcome = "timeout" if isinstance(exc, TimeoutError) else "stream_error"
                    last_error_code = outcome
                    lat_ms = int((time.perf_counter() - t0) * 1000)
                    await self._meter.record(
                        scope=scope,
                        task=task_name,
                        provider=provider_name,
                        model=model_name,
                        prompt_id=rendered.prompt_id,
                        prompt_version=rendered.version,
                        prompt_hash=rendered.sha256,
                        input_tokens=total_in_tok,
                        output_tokens=max(0, total_out_tok or (emitted_chars // 2)),
                        latency_ms=lat_ms,
                        outcome=outcome,
                        session=session,
                    )
                    if emitted_chars > 0:
                        break

            raise UpstreamAIError(
                f"Streaming companion agent turn failed across configured providers ({last_error_code})",
                extensions={"reason": last_error_code, "task": task_name},
            ) from last_err

        wrapper = CompanionAgentStreamIterator(_gen())
        holder.append(wrapper)
        return wrapper

    async def classify_safety(
        self,
        *,
        scope: UserScope,
        text: str,
        session: AsyncSession | None = None,
    ) -> SafetyClassifyOutput:
        masked_text = redact_pii(text)
        rendered = self._prompts.render("safety_classify", user_text=masked_text)
        out, _, _ = await self._execute_structured(
            scope=scope,
            task="safety_classify",
            rendered_prompt=rendered,
            schema_cls=SafetyClassifyOutput,
            structured_context={"text": masked_text},
            session=session,
        )
        return out

    async def summarize_thread(
        self,
        *,
        scope: UserScope,
        person_name: str,
        previous_summary: str | None,
        turns_text: str,
        session: AsyncSession | None = None,
    ) -> str:
        masked_fields, vault = _mask_fields_with_shared_vault(
            [person_name, previous_summary or "", turns_text]
        )
        masked_person = masked_fields[0]
        masked_prev = masked_fields[1] if previous_summary else None
        masked_turns = masked_fields[2]
        rendered = self._prompts.render(
            "summarize_thread",
            person_name=masked_person,
            previous_summary=masked_prev,
            turns_text=masked_turns,
        )
        spec = self._routing.tasks["summarize_thread"]
        timeout_sec = self._resolve_timeout("summarize_thread")

        for provider_name in self._provider_chain_for_task("summarize_thread"):
            self._assert_provider_allowed(provider_name)
            adapter_key = self._adapter_key_for_task("summarize_thread", provider_name)
            adapter = self._adapters.get(adapter_key)
            if adapter is None:
                continue
            self._assert_provider_allowed(adapter.provider_name)
            breaker = self._breakers[adapter_key]
            model_name = self._resolve_model("summarize_thread", provider_name)
            if not breaker.allow_request():
                continue
            req = AdapterCallRequest(
                task="summarize_thread",
                model=model_name,
                prompt=rendered.rendered_text,
                temperature=spec.temperature,
                timeout_seconds=timeout_sec,
                structured_context={
                    "person_name": masked_person,
                    "previous_summary": masked_prev,
                    "turns_text": masked_turns,
                },
            )
            t0 = time.perf_counter()
            try:
                resp = await self._call_adapter_with_retries(adapter, breaker, req)
                lat_ms = int((time.perf_counter() - t0) * 1000)
                await self._meter.record(
                    scope=scope,
                    task="summarize_thread",
                    provider=provider_name,
                    model=resp.model,
                    prompt_id=rendered.prompt_id,
                    prompt_version=rendered.version,
                    prompt_hash=rendered.sha256,
                    input_tokens=resp.input_tokens,
                    output_tokens=resp.output_tokens,
                    latency_ms=lat_ms,
                    outcome="ok",
                    session=session,
                )
                return rehydrate_pii_tokens(resp.text.strip(), vault)
            except UpstreamAIError:
                raise
            except Exception as exc:
                lat_ms = int((time.perf_counter() - t0) * 1000)
                await self._meter.record(
                    scope=scope,
                    task="summarize_thread",
                    provider=provider_name,
                    model=model_name,
                    prompt_id=rendered.prompt_id,
                    prompt_version=rendered.version,
                    prompt_hash=rendered.sha256,
                    input_tokens=estimate_token_count(rendered.rendered_text),
                    output_tokens=0,
                    latency_ms=lat_ms,
                    outcome="upstream_error",
                    session=session,
                )
                logger.warning(
                    "ai_summarize_failed",
                    user_id=str(scope.user_id),
                    provider=provider_name,
                    error_type=type(exc).__name__,
                )
                continue

        raise UpstreamAIError("Thread summarization failed across configured providers")

    async def consolidate_memory(
        self,
        *,
        scope: UserScope,
        payload: ConsolidateMemoryInput,
        session: AsyncSession | None = None,
    ) -> tuple[ConsolidateMemoryOutput, str, str]:
        masked_fields, vault = _mask_fields_with_shared_vault(
            [
                payload.person_name,
                payload.indexed_existing_facts,
                payload.new_fact_candidate,
            ]
        )
        masked_payload = payload.model_copy(
            update={
                "person_name": masked_fields[0],
                "indexed_existing_facts": masked_fields[1],
                "new_fact_candidate": masked_fields[2],
            }
        )
        rendered = self._prompts.render(
            "consolidate_memory",
            current_timestamp=masked_payload.current_timestamp,
            person_name=masked_payload.person_name,
            candidate_slot_key=masked_payload.candidate_slot_key or "auto",
            indexed_existing_facts=masked_payload.indexed_existing_facts,
            new_fact_candidate=masked_payload.new_fact_candidate,
        )
        out, prompt_ver, model_profile = await self._execute_structured(
            scope=scope,
            task="consolidate_memory",
            rendered_prompt=rendered,
            schema_cls=ConsolidateMemoryOutput,
            structured_context={"payload": masked_payload.model_dump(mode="json")},
            session=session,
        )
        if vault and out.reason:
            out = out.model_copy(update={"reason": rehydrate_pii_tokens(out.reason, vault)})
        return out, prompt_ver, model_profile

    async def dream_peer_card(
        self,
        *,
        scope: UserScope,
        payload: DreamPeerCardInput,
        session: AsyncSession | None = None,
    ) -> tuple[DreamPeerCardOutput, str, str]:
        masked_fields, vault = _mask_fields_with_shared_vault(
            [payload.person_name, payload.first_hand_records]
        )
        masked_payload = payload.model_copy(
            update={
                "person_name": masked_fields[0],
                "first_hand_records": masked_fields[1],
            }
        )
        rendered = self._prompts.render(
            "dream_peer_card",
            person_name=masked_payload.person_name,
            tier=masked_payload.tier.value,
            source_cursor_seq=masked_payload.source_cursor_seq,
            first_hand_records=masked_payload.first_hand_records,
        )
        out, prompt_ver, model_profile = await self._execute_structured(
            scope=scope,
            task="dream_peer_card",
            rendered_prompt=rendered,
            schema_cls=DreamPeerCardOutput,
            structured_context={"payload": masked_payload.model_dump(mode="json")},
            session=session,
        )
        if vault:
            out = out.model_copy(
                update={
                    "surface_persona": rehydrate_pii_tokens(out.surface_persona, vault),
                    "behavioral_contrasts": [
                        c.model_copy(update={"claim": rehydrate_pii_tokens(c.claim, vault)})
                        for c in out.behavioral_contrasts
                    ],
                    "unspoken_needs": [
                        c.model_copy(update={"claim": rehydrate_pii_tokens(c.claim, vault)})
                        for c in out.unspoken_needs
                    ],
                    "landmines": [
                        c.model_copy(update={"claim": rehydrate_pii_tokens(c.claim, vault)})
                        for c in out.landmines
                    ],
                }
            )
        return out, prompt_ver, model_profile

    def _render_companion_prompt(
        self,
        masked_payload: CompanionChatInput,
        *,
        is_global: bool | None = None,
        memguard_markdown: str | None = None,
        turn_director: str | None = None,
    ) -> RenderedPrompt:
        resolved_global = (
            _is_global_companion_payload(masked_payload) if is_global is None else is_global
        )
        prompt_id = "ask_global_circle" if resolved_global else "ask_relationship"
        tier_str = masked_payload.tier.value

        flat_md = (
            memguard_markdown
            if memguard_markdown is not None
            else _format_companion_memguard_markdown(
                masked_payload,
                is_global=resolved_global,
            )[0]
        )
        recent_ctx = "\n".join(f"{t.role}: {t.content}" for t in masked_payload.recent_turns[-4:])
        situational_md = select_situational_exemplars(
            masked_payload.user_message,
            tier=tier_str,
            recent_context=recent_ctx,
            max_entries=2,
        )
        turns_arr = [{"role": t.role, "content": t.content} for t in masked_payload.recent_turns]

        return self._prompts.render(
            prompt_id,
            tier=tier_str,
            is_global=resolved_global,
            flat_memory_markdown=flat_md,
            situational_exemplars=situational_md,
            turn_director=turn_director or "",
            rolling_summary=masked_payload.rolling_summary,
            recent_turns_json=turns_arr,
            safety_override=masked_payload.safety_override.value,
            user_query=masked_payload.user_message,
        )

    @staticmethod
    def _allowed_record_ids(payload: CompanionChatInput) -> set[UUID]:
        allowed = {f.record_id for f in payload.confirmed_facts}
        allowed.update(m.record_id for m in payload.referenced_materials)
        return allowed
