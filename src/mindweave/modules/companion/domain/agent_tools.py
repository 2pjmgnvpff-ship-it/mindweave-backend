"""Pure domain 5-tool `AgentMemorySandbox` & `CUPID_ATEM_TOOL_DECLARATIONS` (`< 15 ms` in-RAM).

Executes `memory.search`, `memory.trace_provenance`, `people.get_page`, `circles.get_page`, and
`actions.propose_card` strictly against per-turn DEK-decrypted in-RAM slices with zero open DB
transactions and deterministic `SentinelTaintTracker` enforcement.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, cast

from pydantic import ValidationError

from mindweave.modules.companion.domain.atem_protocol import AtemToolCall
from mindweave.modules.memory.domain.ephemeral_retriever import (
    DecryptedMemoryChildSlice,
    DecryptedMemorySlice,
    EphemeralHybridRetriever,
)
from mindweave.modules.memory.domain.living_pages import (
    CirclePage,
    PersonPage,
    format_circle_page_markdown,
    format_person_page_markdown,
)
from mindweave.modules.memory.domain.peer_representation import _canonical_rec_tag
from mindweave.modules.safety.domain.sentinel_taint import (
    ActionCardKindLiteral,
    ProposedActionCard,
    SentinelTaintTracker,
)
from mindweave.shared.enums import Tier

_VALID_ACTION_CARD_KINDS: Final[frozenset[str]] = frozenset(
    {"draft_reply", "hangout_plan", "memory_edit"}
)

_PRACTICAL_QUERY_CUE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"聚餐|吃饭|点菜|忌口|过敏|痛风|戒酒|喝酒|饮品|奶茶|咖啡|餐厅|火锅|烧烤|宵夜|早茶|甜品|做饭|订座|"
    r"送礼|礼物|买什么|生日|纪念日|约饭|约会|排期|日程|几号|哪天|预约|"
    r"\b(?:taboo|allerg\w*|diet\w*|dinner|lunch|meal|restaurant|food|drink|gift|present|"
    r"birthday|anniversary|date|schedule)\b"
    r")",
    re.IGNORECASE,
)

_PURE_DIETARY_MEMO_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:忌口|过敏|不吃|不能吃|少吃|戒糖|不加糖|不喝|禁酒|无麸质|乳糖不耐)",
    re.IGNORECASE,
)
_LIFE_STORY_CUE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:排练|露营|旅行|散步|通宵|演出|面试|搬家|毕业|合奏|看展|电影|吵架|和好|送机|深夜)"
)


def _make_tool_decl(
    *,
    name: str,
    description: str,
    properties: dict[str, Any],
    required: Sequence[str] = (),
) -> dict[str, Any]:
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }
    return {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": parameters,
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters,
        },
    }


CUPID_ATEM_TOOL_DECLARATIONS: Final[tuple[dict[str, Any], ...]] = (
    _make_tool_decl(
        name="memory.search",
        description=(
            "在当前会话允许范围内检索与好友相关的一手回忆片段与共同经历。"
            "默认聚焦真实生活故事；仅在餐饮、送礼或排期相关时开启 include_practical_notes。"
        ),
        properties={
            "query": {
                "type": "string",
                "description": "检索关键词、共同事件线索或话题短语。",
            },
            "person_ref": {
                "type": "string",
                "description": "可选：指定好友姓名、昵称备注或 person_id。",
            },
            "time_hint": {
                "type": "string",
                "description": "可选：时间线索（如 '2026-11' 或 '十一月'）。",
            },
            "include_practical_notes": {
                "type": "boolean",
                "description": "是否包含饮食忌口/纪念日等实用备忘（默认 false）。",
            },
            "top_k": {
                "type": "integer",
                "minimum": 1,
                "maximum": 12,
                "description": "最多返回的记忆条数（默认 6）。",
            },
        },
        required=("query",),
    ),
    _make_tool_decl(
        name="memory.trace_provenance",
        description="溯源单条记忆记录（rec_<uuid>）的完整原文、发生日期、发言人归属与关联已确认事实。",
        properties={
            "record_id": {
                "type": "string",
                "description": "待核验的记录 ID（支持 rec_<uuid> 或原始 ID）。",
            },
        },
        required=("record_id",),
    ),
    _make_tool_decl(
        name="people.get_page",
        description="读取指定好友的动态关系页（PersonPage），了解关系脉络、共同故事与留白未知项。",
        properties={
            "person_ref": {
                "type": "string",
                "description": "好友姓名、昵称备注或 person_id。",
            },
            "include_practical_notes": {
                "type": "boolean",
                "description": "仅在涉及请客吃饭、送礼或日期安排时设为 true（默认 false）。",
            },
        },
        required=("person_ref",),
    ),
    _make_tool_decl(
        name="circles.get_page",
        description="读取共同好友圈子页（CirclePage），查看圈子成员、整体氛围与群像互动经历。",
        properties={
            "circle_ref": {
                "type": "string",
                "description": "可选：圈子名称、slug 或 circle_id。",
            },
            "member_ref": {
                "type": "string",
                "description": "可选：按成员姓名、昵称或 person_id 查找其所在圈子。",
            },
        },
        required=(),
    ),
    _make_tool_decl(
        name="actions.propose_card",
        description=(
            "向用户提议一张需手动确认的应用内行动卡片（回复草稿、聚会约期或记忆修订），绝不自动外发。"
        ),
        properties={
            "kind": {
                "type": "string",
                "enum": ["draft_reply", "hangout_plan", "memory_edit"],
                "description": "卡片类型：draft_reply | hangout_plan | memory_edit。",
            },
            "title": {
                "type": "string",
                "description": "简明自然的卡片标题。",
            },
            "preview_body": {
                "type": "string",
                "description": "供用户预览和确认的正文草稿。",
            },
            "target_person_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "关联好友的 person_id 或姓名列表。",
            },
            "memory_fact_type": {
                "type": "string",
                "description": "当 kind='memory_edit' 时可选的事实类别。",
            },
            "memory_polarity": {
                "type": "string",
                "description": "当 kind='memory_edit' 时可选的情感/偏好极性。",
            },
        },
        required=("kind", "title", "preview_body"),
    ),
)


@dataclass(frozen=True, slots=True)
class SandboxRecordEntry:
    """In-RAM decrypted record metadata available to `AgentMemorySandbox` during a single turn."""

    record_id: str
    person_id: str
    person_name: str
    tier: Tier
    kind: str
    title: str
    body: str
    snippet: str
    happened_on: str | None
    source_speaker: str
    has_untrusted_quote: bool = False
    linked_facts: tuple[str, ...] = ()


def _has_practical_query_cues(text: str) -> bool:
    cleaned = text.strip()
    if not cleaned:
        return False
    return bool(_PRACTICAL_QUERY_CUE_RE.search(cleaned))


def _strip_rec_wrappers(raw_id: str) -> str:
    cleaned = raw_id.strip().strip("[]")
    if cleaned.lower().startswith("rec_"):
        return cleaned[4:]
    return cleaned


def _is_pure_practical_slice(
    sl: DecryptedMemorySlice,
    entry: SandboxRecordEntry | None,
) -> bool:
    if sl.is_taboo_or_allergy or sl.slot_key in ("dietary::allergy", "practical::note"):
        return True
    if entry is not None:
        combined = f"{entry.title} {entry.body}".strip()
        if (
            _PURE_DIETARY_MEMO_RE.search(combined)
            and len(combined) <= 64
            and not _LIFE_STORY_CUE_RE.search(combined)
        ):
            return True
    return False


class AgentMemorySandbox:
    """Bounded `<= 3`-round in-RAM execution sandbox for Cupid's 5 `ATEM` tools."""

    def __init__(
        self,
        mode: Literal["person", "global"],
        scoped_person_id: str | None,
        records: Mapping[str, SandboxRecordEntry],
        slices: Sequence[DecryptedMemorySlice],
        person_pages: Mapping[str, PersonPage],
        circle_pages: Mapping[str, CirclePage],
        person_aliases: Mapping[str, tuple[str, str]],
        sentinel: SentinelTaintTracker,
        max_rounds: int = 3,
        max_calls_per_round: int = 4,
        *,
        person_tiers: Mapping[str, Tier] | None = None,
    ) -> None:
        self.mode: Literal["person", "global"] = mode
        self.scoped_person_id: str | None = (
            scoped_person_id.strip() if scoped_person_id and scoped_person_id.strip() else None
        )
        self.sentinel: SentinelTaintTracker = sentinel
        self.max_rounds: int = max(1, int(max_rounds))
        self.max_calls_per_round: int = max(1, int(max_calls_per_round))

        self._records_by_key: dict[str, SandboxRecordEntry] = {}
        self._person_tiers: dict[str, Tier] = self.sentinel.known_person_tiers()
        self._person_names: dict[str, str] = {}
        self._ref_to_person_id: dict[str, str] = {}
        self._retriever_alias_map: dict[str, str] = {}
        self._silver_record_ids: set[str] = set()
        self._silver_record_owners: dict[str, str] = {}

        if person_tiers is not None:
            for raw_pid, ptier in person_tiers.items():
                clean_pid = str(raw_pid).strip()
                if clean_pid:
                    self._person_tiers[clean_pid] = ptier
                    self.sentinel.register_person_tier(clean_pid, ptier)
                    self._ref_to_person_id.setdefault(clean_pid.lower(), clean_pid)

        if self.scoped_person_id is not None:
            self._ref_to_person_id[self.scoped_person_id.lower()] = self.scoped_person_id
            self._person_tiers[self.scoped_person_id] = sentinel.scoped_tier
            self.sentinel.register_person_tier(self.scoped_person_id, sentinel.scoped_tier)

        for raw_key, entry in records.items():
            rec_id = entry.record_id.strip()
            for key_variant in {
                raw_key.strip(),
                rec_id,
                _strip_rec_wrappers(rec_id),
                _canonical_rec_tag(rec_id),
            }:
                if key_variant:
                    self._records_by_key[key_variant] = entry
                    self._records_by_key[key_variant.lower()] = entry

            pid = entry.person_id.strip()
            pname = entry.person_name.strip()
            if pid:
                self._person_tiers[pid] = entry.tier
                self.sentinel.register_person_tier(pid, entry.tier)
                self._ref_to_person_id[pid.lower()] = pid
            if pid and pname:
                self._person_names.setdefault(pid, pname)
                self._ref_to_person_id.setdefault(pname.lower(), pid)
                self._retriever_alias_map.setdefault(pname, pid)
                self._retriever_alias_map.setdefault(pname.lower(), pid)
            if entry.tier is Tier.SILVER and rec_id:
                self._silver_record_ids.add(rec_id)
                if pid:
                    self._silver_record_owners[rec_id] = pid

        self._person_pages: dict[str, PersonPage] = {}
        for raw_pid, page in person_pages.items():
            pid = page.person_id.strip() or raw_pid.strip()
            if pid:
                self._person_pages[pid] = page
                self._ref_to_person_id.setdefault(pid.lower(), pid)

        for raw_alias, (target_pid_raw, display_name_raw) in person_aliases.items():
            clean_alias = raw_alias.strip()
            clean_pid = str(target_pid_raw).strip()
            clean_display = str(display_name_raw).strip()
            if not clean_pid:
                continue
            self._ref_to_person_id.setdefault(clean_pid.lower(), clean_pid)
            if clean_display:
                self._person_names.setdefault(clean_pid, clean_display)
                self._ref_to_person_id.setdefault(clean_display.lower(), clean_pid)
                self._retriever_alias_map.setdefault(clean_display, clean_pid)
                self._retriever_alias_map.setdefault(clean_display.lower(), clean_pid)
            if clean_alias:
                self._ref_to_person_id[clean_alias.lower()] = clean_pid
                self._retriever_alias_map[clean_alias] = clean_pid
                self._retriever_alias_map[clean_alias.lower()] = clean_pid

        for sl in slices:
            sl_pid = str(sl.person_id).strip()
            sl_name = sl.person_name.strip()
            if sl_pid:
                self._ref_to_person_id.setdefault(sl_pid.lower(), sl_pid)
            if sl_pid and sl_name:
                self._person_names.setdefault(sl_pid, sl_name)
                self._ref_to_person_id.setdefault(sl_name.lower(), sl_pid)
                self._retriever_alias_map.setdefault(sl_name, sl_pid)
                self._retriever_alias_map.setdefault(sl_name.lower(), sl_pid)

        if slices:
            enriched_slices: list[DecryptedMemorySlice] = []
            for sl in slices:
                matched_entry = self._lookup_record(str(sl.record_id))
                if matched_entry is not None and matched_entry.happened_on:
                    new_text = (
                        f"{matched_entry.happened_on} {sl.text}".strip()
                        if matched_entry.happened_on not in sl.text
                        else sl.text
                    )
                    new_children = sl.children
                    if sl.children and all(
                        matched_entry.happened_on not in c.text for c in sl.children
                    ):
                        new_children = (
                            *sl.children,
                            DecryptedMemoryChildSlice(
                                child_id=f"{matched_entry.record_id}__date_meta",
                                text=f"{matched_entry.happened_on} {matched_entry.title}".strip(),
                                weight=0.8,
                            ),
                        )
                    enriched_slices.append(
                        DecryptedMemorySlice(
                            record_id=sl.record_id,
                            person_id=sl.person_id,
                            person_name=sl.person_name,
                            text=new_text,
                            children=new_children,
                            slot_key=sl.slot_key,
                            is_taboo_or_allergy=sl.is_taboo_or_allergy,
                            estimated_tokens=sl.estimated_tokens,
                        )
                    )
                else:
                    enriched_slices.append(sl)
            self._slices = tuple(enriched_slices)
        else:
            # Synthesize ephemeral slices automatically when caller supplies `records` with `slices=()`
            unique_entries = list({e.record_id: e for e in records.values()}.values())
            self._slices = tuple(
                DecryptedMemorySlice(
                    record_id=e.record_id,
                    person_id=e.person_id,
                    person_name=e.person_name,
                    text=f"{e.person_name} {e.happened_on or ''} {e.title} {e.body}".strip(),
                )
                for e in unique_entries
            )

        dedup_circles: dict[str, CirclePage] = {}
        for cpage in circle_pages.values():
            dedup_circles[cpage.circle_id] = cpage
        self._circles: tuple[CirclePage, ...] = tuple(dedup_circles.values())

        self._retriever = EphemeralHybridRetriever()
        self._rounds_executed: int = 0
        self._card_seq: int = 0
        self._discovered_record_ids: set[str] = set()
        self._proposed_cards: list[ProposedActionCard] = []

    @property
    def discovered_record_ids(self) -> frozenset[str]:
        """In-scope `record_id`s discovered dynamically via `memory.search` or `memory.trace_provenance`."""
        return frozenset(self._discovered_record_ids)

    @property
    def proposed_cards(self) -> tuple[ProposedActionCard, ...]:
        """Sentinel-verified `ProposedActionCard`s emitted during this turn."""
        return tuple(self._proposed_cards)

    @property
    def rounds_executed(self) -> int:
        """Number of non-empty tool rounds processed so far."""
        return self._rounds_executed

    def _resolve_person_ref(self, raw_ref: str) -> str | None:
        cleaned = raw_ref.strip().strip("@\"'“”‘’[]")
        if not cleaned:
            return None
        return self._ref_to_person_id.get(cleaned.lower())

    def _lookup_record(self, raw_record_id: str) -> SandboxRecordEntry | None:
        cleaned = raw_record_id.strip().strip("[]")
        if not cleaned:
            return None
        direct = self._records_by_key.get(cleaned) or self._records_by_key.get(cleaned.lower())
        if direct is not None:
            return direct
        stripped = _strip_rec_wrappers(cleaned)
        return self._records_by_key.get(stripped) or self._records_by_key.get(stripped.lower())

    def execute_round(
        self,
        calls: Sequence[AtemToolCall],
    ) -> list[tuple[AtemToolCall, dict[str, Any]]]:
        """Execute one tool round (`<= max_rounds`, `<= max_calls_per_round`)."""
        if not calls:
            return []

        self._rounds_executed += 1
        if self._rounds_executed > self.max_rounds:
            return [
                (
                    call,
                    {
                        "ok": False,
                        "blocked": True,
                        "error": "MAX_TOOL_ROUNDS_EXCEEDED",
                        "max_rounds": self.max_rounds,
                    },
                )
                for call in calls
            ]

        outputs: list[tuple[AtemToolCall, dict[str, Any]]] = []
        for idx, call in enumerate(calls):
            if idx >= self.max_calls_per_round:
                outputs.append(
                    (
                        call,
                        {
                            "ok": False,
                            "blocked": True,
                            "error": "MAX_CALLS_PER_ROUND_EXCEEDED",
                            "max_calls_per_round": self.max_calls_per_round,
                        },
                    )
                )
                continue
            outputs.append((call, self._dispatch_single_call(call)))
        return outputs

    def _dispatch_single_call(self, call: AtemToolCall) -> dict[str, Any]:
        args = call.arguments
        if call.name == "memory.search":
            return self._exec_memory_search(args)
        if call.name == "memory.trace_provenance":
            return self._exec_trace_provenance(args)
        if call.name == "people.get_page":
            return self._exec_people_get_page(args)
        if call.name == "circles.get_page":
            return self._exec_circles_get_page(args)
        if call.name == "actions.propose_card":
            return self._exec_propose_card(args)
        return {"ok": False, "error": "UNKNOWN_TOOL", "tool_name": call.name}

    def _exec_memory_search(self, args: Mapping[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        raw_person_ref = str(args.get("person_ref") or "").strip()
        time_hint = str(args.get("time_hint") or "").strip()
        raw_top_k = args.get("top_k", 6)
        try:
            top_k = max(1, min(12, int(raw_top_k)))
        except (TypeError, ValueError):
            top_k = 6

        include_practical = (
            bool(args.get("include_practical_notes", False))
            or _has_practical_query_cues(query)
            or _has_practical_query_cues(self.sentinel.raw_user_message)
        )

        target_pid: str | None = None
        if raw_person_ref:
            target_pid = self._resolve_person_ref(raw_person_ref)
            if self.mode == "person":
                probe_target = target_pid if target_pid is not None else raw_person_ref
                decision = self.sentinel.check_tool_access("memory.search", {probe_target})
                if not decision.allowed:
                    return {
                        "ok": False,
                        "blocked": True,
                        "reason_code": decision.reason_code,
                    }
            elif target_pid is None:
                return {"found": False, "guidance": "unnamed_over_guessed", "hits": []}

        candidate_slices: list[DecryptedMemorySlice] = []
        for sl in self._slices:
            sl_pid = str(sl.person_id).strip()
            if self.mode == "person" and self.scoped_person_id and sl_pid != self.scoped_person_id:
                continue
            if target_pid is not None and sl_pid != target_pid:
                continue
            entry = self._lookup_record(str(sl.record_id))
            if not include_practical and _is_pure_practical_slice(sl, entry):
                continue
            candidate_slices.append(sl)

        effective_query = f"{query} {time_hint}".strip() if time_hint else query
        if not effective_query or not candidate_slices:
            return {"found": False, "guidance": "unnamed_over_guessed", "hits": []}

        ranked = self._retriever.rank_across_circle(
            effective_query,
            candidate_slices,
            person_aliases=self._retriever_alias_map,
            top_k=top_k,
        )

        hits: list[dict[str, Any]] = []
        matched_pids: list[str] = []
        for item in ranked:
            raw_rid = str(item.slice.record_id).strip()
            entry = self._lookup_record(raw_rid)
            pid = entry.person_id if entry is not None else str(item.slice.person_id).strip()
            decision = self.sentinel.check_tool_access("memory.search", {pid})
            if not decision.allowed:
                continue

            canonical_rid = entry.record_id if entry is not None else raw_rid
            self._discovered_record_ids.add(canonical_rid)
            if pid not in matched_pids:
                matched_pids.append(pid)

            tier = entry.tier if entry is not None else self._person_tiers.get(pid, Tier.GOLD)
            has_untrusted = entry.has_untrusted_quote if entry is not None else False
            raw_snippet = (entry.snippet or entry.body) if entry is not None else item.slice.text
            raw_full = f"{entry.body}\n{entry.snippet}" if entry is not None else item.slice.text
            self.sentinel.record_data_read(
                tier=tier,
                has_untrusted_transcript_quote=has_untrusted,
                raw_quote_text=raw_full,
                person_id=pid,
            )

            rendered_snippet = (
                self.sentinel.wrap_untrusted_quote(raw_snippet) if has_untrusted else raw_snippet
            )
            hits.append(
                {
                    "record_id": canonical_rid,
                    "citation_tag": _canonical_rec_tag(canonical_rid),
                    "person_id": pid,
                    "person_name": (
                        entry.person_name if entry is not None else item.slice.person_name
                    ),
                    "tier": tier.value,
                    "kind": entry.kind if entry is not None else "note",
                    "title": entry.title if entry is not None else "",
                    "snippet": rendered_snippet,
                    "happened_on": entry.happened_on if entry is not None else None,
                    "score": round(item.total_score, 4),
                }
            )

        if not hits:
            return {"found": False, "guidance": "unnamed_over_guessed", "hits": []}

        response: dict[str, Any] = {
            "ok": True,
            "found": True,
            "hits": hits,
        }
        if include_practical:
            practical_by_person: dict[str, list[str]] = {}
            for pid in matched_pids:
                page = self._person_pages.get(pid)
                if page is not None and page.practical_notes:
                    practical_by_person[pid] = list(page.practical_notes)
            if practical_by_person:
                response["practical_notes"] = practical_by_person
        return response

    def _exec_trace_provenance(self, args: Mapping[str, Any]) -> dict[str, Any]:
        raw_rid = str(args.get("record_id") or "").strip()
        entry = self._lookup_record(raw_rid)
        if entry is None:
            return {"found": False, "guidance": "unnamed_over_guessed"}

        decision = self.sentinel.check_tool_access("memory.trace_provenance", {entry.person_id})
        if not decision.allowed:
            return {
                "ok": False,
                "blocked": True,
                "reason_code": decision.reason_code,
            }

        self._discovered_record_ids.add(entry.record_id)
        self.sentinel.record_data_read(
            tier=entry.tier,
            has_untrusted_transcript_quote=entry.has_untrusted_quote,
            raw_quote_text=f"{entry.body}\n{entry.snippet}",
            person_id=entry.person_id,
        )

        rendered_body = (
            self.sentinel.wrap_untrusted_quote(entry.body)
            if entry.has_untrusted_quote
            else entry.body
        )
        rendered_snippet = (
            self.sentinel.wrap_untrusted_quote(entry.snippet)
            if entry.has_untrusted_quote
            else entry.snippet
        )
        return {
            "ok": True,
            "found": True,
            "record_id": entry.record_id,
            "citation_tag": _canonical_rec_tag(entry.record_id),
            "person_id": entry.person_id,
            "person_name": entry.person_name,
            "tier": entry.tier.value,
            "kind": entry.kind,
            "title": entry.title,
            "body": rendered_body,
            "snippet": rendered_snippet,
            "happened_on": entry.happened_on,
            "source_speaker": entry.source_speaker,
            "has_untrusted_quote": entry.has_untrusted_quote,
            "linked_facts": list(entry.linked_facts),
        }

    def _exec_people_get_page(self, args: Mapping[str, Any]) -> dict[str, Any]:
        raw_ref = str(args.get("person_ref") or "").strip()
        resolved_pid = self._resolve_person_ref(raw_ref)

        if self.mode == "person":
            probe_target = resolved_pid if resolved_pid is not None else (raw_ref or "__unknown__")
            decision = self.sentinel.check_tool_access("people.get_page", {probe_target})
            if not decision.allowed:
                return {
                    "ok": False,
                    "blocked": True,
                    "reason_code": decision.reason_code,
                }

        if resolved_pid is None:
            return {"found": False, "guidance": "unnamed_over_guessed"}

        page = self._person_pages.get(resolved_pid)
        if page is None:
            return {"found": False, "guidance": "unnamed_over_guessed"}

        include_practical = (
            bool(args.get("include_practical_notes", False))
            or _has_practical_query_cues(str(args.get("query") or ""))
            or _has_practical_query_cues(self.sentinel.raw_user_message)
        )
        tier = self._person_tiers.get(resolved_pid, self.sentinel.scoped_tier)

        candidate_rids: list[str] = [ms.record_id for ms in page.shared_milestones]
        if page.peer_card is not None:
            for claim in (
                *page.peer_card.behavioral_contrasts,
                *page.peer_card.unspoken_needs,
                *page.peer_card.landmines,
            ):
                candidate_rids.extend(claim.evidence_record_ids)

        untrusted_quote_texts: list[str] = []
        sanitized_milestones = []
        for ms in page.shared_milestones:
            entry = self._lookup_record(str(ms.record_id))
            is_untrusted_ms = (
                entry is None
                or entry.has_untrusted_quote
                or entry.kind in ("chat", "voice")
                or entry.source_speaker in ("other", "mixed")
            )
            if is_untrusted_ms:
                untrusted_quote_texts.append(ms.summary)
                if entry is not None and entry.body:
                    untrusted_quote_texts.append(entry.body)
                sanitized_milestones.append(
                    ms.model_copy(
                        update={"summary": self.sentinel.wrap_untrusted_quote(ms.summary)}
                    )
                )
            else:
                sanitized_milestones.append(ms)

        for raw_rid in candidate_rids:
            entry = self._lookup_record(str(raw_rid))
            if entry is None:
                continue
            if (
                self.mode == "person"
                and self.scoped_person_id is not None
                and entry.person_id != self.scoped_person_id
            ):
                continue
            is_silver_entry = (
                entry.tier is Tier.SILVER
                or entry.record_id in self._silver_record_ids
                or self._person_tiers.get(entry.person_id) is Tier.SILVER
            )
            if is_silver_entry and entry.person_id != resolved_pid:
                continue
            if entry.has_untrusted_quote or entry.kind in ("chat", "voice"):
                if entry.body:
                    untrusted_quote_texts.append(entry.body)
            self._discovered_record_ids.add(entry.record_id)

        if untrusted_quote_texts:
            if page.relationship_arc:
                untrusted_quote_texts.append(page.relationship_arc)
            for note in page.practical_notes:
                if note:
                    untrusted_quote_texts.append(note)

        self.sentinel.record_data_read(
            tier=tier,
            has_untrusted_transcript_quote=bool(untrusted_quote_texts),
            raw_quote_text="\n".join(untrusted_quote_texts),
            person_id=resolved_pid,
        )

        safe_page = (
            page.model_copy(update={"shared_milestones": tuple(sanitized_milestones)})
            if untrusted_quote_texts
            else page
        )
        markdown = format_person_page_markdown(
            safe_page,
            include_practical_notes=include_practical,
        )
        result: dict[str, Any] = {
            "ok": True,
            "found": True,
            "person_id": safe_page.person_id,
            "person_name": self._person_names.get(safe_page.person_id, safe_page.person_id),
            "tier": tier.value,
            "relationship_arc": safe_page.relationship_arc,
            "epistemic_gaps": list(safe_page.epistemic_gaps),
            "markdown": markdown,
        }
        if include_practical:
            result["practical_notes"] = list(safe_page.practical_notes)
        return result

    def _exec_circles_get_page(self, args: Mapping[str, Any]) -> dict[str, Any]:
        raw_circle_ref = str(args.get("circle_ref") or "").strip()
        raw_member_ref = str(args.get("member_ref") or "").strip()

        member_pid: str | None = None
        if raw_member_ref:
            member_pid = self._resolve_person_ref(raw_member_ref)
            if self.mode == "person":
                probe_member = member_pid if member_pid is not None else raw_member_ref
                decision = self.sentinel.check_tool_access("circles.get_page", {probe_member})
                if not decision.allowed:
                    return {
                        "ok": False,
                        "blocked": True,
                        "reason_code": decision.reason_code,
                    }
            elif member_pid is None:
                return {"found": False, "guidance": "unnamed_over_guessed"}

        candidates: list[CirclePage] = []
        lowered_cref = raw_circle_ref.lower()
        for cpage in self._circles:
            if raw_circle_ref:
                cid_low = cpage.circle_id.lower()
                slug_low = cpage.slug.lower()
                name_low = cpage.display_name.lower()
                if not (
                    lowered_cref in (cid_low, slug_low, name_low)
                    or lowered_cref in slug_low
                    or lowered_cref in name_low
                ):
                    continue
            if member_pid is not None and member_pid not in cpage.member_person_ids:
                continue
            if (
                not raw_circle_ref
                and member_pid is None
                and self.mode == "person"
                and self.scoped_person_id
                and self.scoped_person_id not in cpage.member_person_ids
            ):
                continue
            candidates.append(cpage)

        if not candidates:
            return {"found": False, "guidance": "unnamed_over_guessed"}

        allowed_circles: list[dict[str, Any]] = []
        last_block_reason: str | None = None
        for cpage in candidates:
            # Physically exclude any circle that contains a Tier.SILVER member
            if any(self._person_tiers.get(mpid) is Tier.SILVER for mpid in cpage.member_person_ids):
                continue

            decision = self.sentinel.check_tool_access(
                "circles.get_page",
                set(cpage.member_person_ids),
            )
            if not decision.allowed:
                last_block_reason = decision.reason_code
                continue

            safe_episodes = []
            circle_untrusted_texts: list[str] = []
            for ep in cpage.shared_episodes:
                entry = self._lookup_record(str(ep.record_id))
                is_silver_entry = entry is not None and (
                    entry.tier is Tier.SILVER
                    or entry.record_id in self._silver_record_ids
                    or self._person_tiers.get(entry.person_id) is Tier.SILVER
                )
                if is_silver_entry:
                    continue
                is_untrusted_ep = (
                    entry is None
                    or entry.has_untrusted_quote
                    or entry.kind in ("chat", "voice")
                    or entry.source_speaker in ("other", "mixed")
                )
                if is_untrusted_ep:
                    circle_untrusted_texts.append(ep.summary)
                    if entry is not None and entry.body:
                        circle_untrusted_texts.append(entry.body)
                    safe_episodes.append(
                        ep.model_copy(
                            update={"summary": self.sentinel.wrap_untrusted_quote(ep.summary)}
                        )
                    )
                else:
                    safe_episodes.append(ep)

            circle_rids: list[str] = [ep.record_id for ep in safe_episodes]
            for dyn in cpage.group_dynamics:
                circle_rids.extend(dyn.evidence_record_ids)
            for raw_rid in circle_rids:
                entry = self._lookup_record(str(raw_rid))
                if entry is None:
                    continue
                if (
                    self.mode == "person"
                    and self.scoped_person_id is not None
                    and entry.person_id != self.scoped_person_id
                ):
                    continue
                is_silver_entry = (
                    entry.tier is Tier.SILVER
                    or entry.record_id in self._silver_record_ids
                    or self._person_tiers.get(entry.person_id) is Tier.SILVER
                )
                if is_silver_entry:
                    continue
                self._discovered_record_ids.add(entry.record_id)

            self.sentinel.record_data_read(
                tier=Tier.GOLD,
                has_untrusted_transcript_quote=bool(circle_untrusted_texts),
                raw_quote_text="\n".join(circle_untrusted_texts),
            )

            safe_cpage = cpage.model_copy(update={"shared_episodes": tuple(safe_episodes)})
            allowed_circles.append(
                {
                    "circle_id": safe_cpage.circle_id,
                    "slug": safe_cpage.slug,
                    "display_name": safe_cpage.display_name,
                    "member_person_ids": list(safe_cpage.member_person_ids),
                    "circle_vibe": safe_cpage.circle_vibe,
                    "markdown": format_circle_page_markdown(
                        safe_cpage,
                        member_names=self._person_names,
                    ),
                }
            )

        if not allowed_circles:
            if last_block_reason is not None:
                return {
                    "ok": False,
                    "blocked": True,
                    "reason_code": last_block_reason,
                }
            return {"found": False, "guidance": "unnamed_over_guessed"}

        return {
            "ok": True,
            "found": True,
            "circles": allowed_circles,
        }

    def _exec_propose_card(self, args: Mapping[str, Any]) -> dict[str, Any]:
        raw_kind = str(args.get("kind") or "").strip()
        if raw_kind not in _VALID_ACTION_CARD_KINDS:
            return {"ok": False, "error": "INVALID_CARD_KIND", "kind": raw_kind}

        title = str(args.get("title") or "").strip()
        preview_body = str(args.get("preview_body") or args.get("draft_body") or "").strip()
        raw_targets = args.get("target_person_ids")
        if raw_targets is None:
            raw_targets = args.get("target_ids", ())

        resolved_targets: list[str] = []
        if isinstance(raw_targets, Sequence) and not isinstance(raw_targets, str | bytes):
            for item in raw_targets:
                raw_t = str(item).strip()
                if not raw_t:
                    continue
                resolved = self._resolve_person_ref(raw_t)
                final_pid = resolved if resolved is not None else raw_t
                if final_pid not in resolved_targets:
                    resolved_targets.append(final_pid)
        elif isinstance(raw_targets, str) and raw_targets.strip():
            resolved = self._resolve_person_ref(raw_targets.strip())
            resolved_targets.append(resolved if resolved is not None else raw_targets.strip())

        if self.mode == "person" and not resolved_targets and self.scoped_person_id is not None:
            resolved_targets.append(self.scoped_person_id)

        self._card_seq += 1
        raw_card_id = str(args.get("card_id") or "").strip() or f"card-{self._card_seq}"
        fact_type_raw = args.get("memory_fact_type")
        polarity_raw = args.get("memory_polarity")

        try:
            candidate = ProposedActionCard(
                card_id=raw_card_id,
                kind=cast(ActionCardKindLiteral, raw_kind),
                title=title,
                preview_body=preview_body,
                target_person_ids=tuple(resolved_targets),
                memory_fact_type=(
                    str(fact_type_raw).strip()
                    if isinstance(fact_type_raw, str) and fact_type_raw.strip()
                    else None
                ),
                memory_polarity=(
                    str(polarity_raw).strip()
                    if isinstance(polarity_raw, str) and polarity_raw.strip()
                    else None
                ),
            )
        except ValidationError:
            return {"ok": False, "error": "INVALID_CARD_PAYLOAD"}

        decision, verified = self.sentinel.validate_proposed_card(
            candidate,
            silver_record_ids=self._silver_record_ids,
            silver_record_owners=self._silver_record_owners,
        )
        if not decision.allowed or verified is None:
            return {
                "ok": False,
                "blocked": True,
                "reason_code": decision.reason_code,
            }

        self._proposed_cards.append(verified)
        return {
            "ok": True,
            "proposed": True,
            "card": verified.model_dump(mode="json"),
        }
