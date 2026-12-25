"""Step B2 (`A100 80GB`) `Qwen/Qwen3-VL-32B-Instruct` Teacher Labeler & 7-Gate ShareGPT Exporter.

Features:
- 1:1 production prompt rendering via `PromptRegistry` (`prompts/*.md`) matching `ModelGateway`;
- Zero teacher API calls for `V1_chat_screenshot` (uses deterministic Playwright render truth);
- Async high-concurrency (`asyncio.Semaphore(24)`) `vLLM` calls with
  `chat_template_kwargs={"enable_thinking": False}` and `response_format={"type": "json_schema"}`
  (omitted for plain-text `T5_summarize_thread`);
- `Best-of-3` retry (`temperature=0.0` on try 1, `0.35` on tries 2–3) gated by Task 3's
  `verify_labeled_sample` (Gates 1..7) + Life-Recording First anti-memo-obsession enforcement;
- Incremental crash-safe resume (`labeled_cache.jsonl` keyed by `candidate_id`);
- Exact Spec Section 4.2 stratified `4,230` Train + `470` Val ShareGPT multimodal/text export
  with `taboo <= 12%` and `(event + note) > 50%` distribution audit.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from ml.prearchive.schemas import (
    PreArchiveCandidate,
    SplitLiteral,
    TargetTaskLiteral,
    TaskFamilyLiteral,
)
from ml.prearchive.verifiers import (
    _TEMPORAL_CUE_RE,
    NgramDeduplicator,
    _extract_content_tokens,
    _filter_self_declarative_clauses,
    _is_person_anchored_in_source,
    normalize_for_overlap,
    verify_labeled_sample,
)
from pydantic import BaseModel, ConfigDict, Field

from mindweave.ai.prompts.registry import PromptRegistry
from mindweave.ai.schemas.contracts import (
    ConsolidateMemoryOutput,
    ExtractRecordOutput,
    SafetyClassifyOutput,
    ScreenshotParseOutput,
)
from mindweave.modules.capture.domain.screenshot_rules import extract_chat_card_messages
from mindweave.shared.enums import FactType, Polarity, SafetyCategory, SourceSpeaker, Tier

REPO_ROOT = Path(__file__).resolve().parents[2]
DATASET_INFO_SRC = REPO_ROOT / "ml" / "lora" / "dataset_info.json"

VISION_FAMILIES: tuple[TaskFamilyLiteral, ...] = (
    "V1_chat_screenshot",
    "V2_lifestyle_photo",
    "V3_receipt_ticket",
)
TEXT_FAMILIES: tuple[TaskFamilyLiteral, ...] = (
    "T1_noisy_voice_asr",
    "T2_chat_pragmatics",
    "T3_slot_consolidation",
    "T4_safety_classify",
    "T5_summarize_thread",
)

SPEC_TRAIN_VAL_QUOTAS: dict[TaskFamilyLiteral, dict[SplitLiteral, int]] = {
    "V1_chat_screenshot": {"train": 720, "val": 80, "holdout": 36},
    "V2_lifestyle_photo": {"train": 540, "val": 60, "holdout": 30},
    "V3_receipt_ticket": {"train": 360, "val": 40, "holdout": 24},
    "T1_noisy_voice_asr": {"train": 900, "val": 100, "holdout": 48},
    "T2_chat_pragmatics": {"train": 720, "val": 80, "holdout": 36},
    "T3_slot_consolidation": {"train": 450, "val": 50, "holdout": 26},
    "T4_safety_classify": {"train": 360, "val": 40, "holdout": 24},
    "T5_summarize_thread": {"train": 180, "val": 20, "holdout": 16},
}

RETRY_TEMPERATURES: tuple[float, ...] = (0.0, 0.35, 0.35)

_LEADING_THINK_RE = re.compile(r"^\s*<think>[\s\S]*?</think>\s*", re.IGNORECASE)
_XML_TAG_EXTRACT_RE = {
    "person_name": re.compile(r"<person_name>([\s\S]*?)</person_name>"),
    "indexed_existing_facts": re.compile(
        r"<indexed_existing_facts>([\s\S]*?)</indexed_existing_facts>"
    ),
    "new_fact_candidate": re.compile(r"<new_fact_candidate>([\s\S]*?)</new_fact_candidate>"),
    "previous_summary": re.compile(r"<previous_summary>([\s\S]*?)</previous_summary>"),
    "recent_turns": re.compile(r"<recent_turns>([\s\S]*?)</recent_turns>"),
}
_EXPLICIT_TABOO_ANCHOR_RE = re.compile(
    r"(?:过敏|忌口|不吃|不能吃|不能碰|不能喝|不沾|乳糖不耐|痛风|戒酒|戒烟|戒断|禁食|严禁|免香菜)"
)
_EXPLICIT_PROMISE_ANCHOR_RE = re.compile(
    r"(?:答应|承诺|包在我身上|保证|帮他捎|帮她捎|替我带|帮我带|记得帮我|准时交|归还|结清)"
)

_SCHEMA_BY_TASK: dict[TargetTaskLiteral, type[BaseModel]] = {
    "parse_screenshot": ScreenshotParseOutput,
    "extract_record": ExtractRecordOutput,
    "consolidate_memory": ConsolidateMemoryOutput,
    "safety_classify": SafetyClassifyOutput,
}


class FactDistributionAudit(BaseModel):
    """Fact-type ratio audit verifying Life-Recording First (`taboo <= 12%`, `event+note > 50%`)."""

    model_config = ConfigDict(extra="forbid")

    total_facts: int
    counts_by_type: dict[str, int]
    taboo_ratio: float
    event_plus_note_ratio: float


class LabelingManifest(BaseModel):
    """Summary manifest written to `<out_data_dir>/labeling_manifest.json`."""

    model_config = ConfigDict(extra="forbid")

    bundle_dir: str
    out_data_dir: str
    vision_train_count: int
    vision_val_count: int
    text_train_count: int
    text_val_count: int
    dropped_candidates: int
    teacher_api_calls: int
    cached_hits: int
    counts_by_family: dict[str, dict[str, int]] = Field(default_factory=dict)
    fact_distribution: FactDistributionAudit


def _extract_xml_field(text: str, key: str) -> str:
    pattern = _XML_TAG_EXTRACT_RE[key]
    m = pattern.search(text or "")
    return m.group(1).strip() if m is not None else ""


def render_production_prompt(
    candidate: PreArchiveCandidate,
    registry: PromptRegistry,
) -> str:
    """Render the exact production prompt matching `ModelGateway` 1:1 (zero teacher-only hints)."""
    task = candidate.resolved_target_task()

    if task == "parse_screenshot":
        target_name: str | None = None
        if candidate.task_family == "V1_chat_screenshot":
            raw_t = candidate.extra_meta.get("target_person_name")
            target_name = str(raw_t).strip() if raw_t else None
        elif candidate.scoped_person_id is not None:
            for kp in candidate.known_persons:
                if kp.person_id == candidate.scoped_person_id:
                    target_name = kp.display_name
                    break
            if target_name is None and candidate.extra_meta.get("target_person_name"):
                target_name = str(candidate.extra_meta["target_person_name"]).strip()
        rendered = registry.render("parse_screenshot", target_person_name=target_name).rendered_text
        return rendered.replace("<image>", "[image]")

    if task == "extract_record":
        known_json = [
            {
                "person_id": str(p.person_id),
                "display_name": p.display_name,
                "aliases": p.aliases,
                "tier": p.tier.value,
                "role_tag": p.role_tag,
            }
            for p in candidate.known_persons
        ]
        override_src = candidate.extra_meta.get("input_source_override")
        if isinstance(override_src, str) and override_src in ("text", "voice", "image", "chat"):
            input_source = override_src
        elif candidate.image_rel_path or candidate.task_family in VISION_FAMILIES:
            input_source = "image"
        elif candidate.task_family == "T1_noisy_voice_asr":
            input_source = "voice"
        elif candidate.task_family == "T2_chat_pragmatics":
            input_source = "chat"
        else:
            input_source = "text"

        user_input = (candidate.input_text.strip() or candidate.caption_text.strip()).replace(
            "<image>", "[image]"
        )
        rendered = registry.render(
            "extract_record",
            current_date=candidate.current_date,
            route_mode=candidate.route_mode,
            input_source=input_source,
            scoped_person_id=(
                str(candidate.scoped_person_id) if candidate.scoped_person_id is not None else None
            ),
            scoped_person_tier=(
                candidate.scoped_person_tier.value
                if candidate.scoped_person_tier is not None
                else None
            ),
            known_persons_json=known_json,
            user_input=user_input,
        ).rendered_text
        return rendered.replace("<image>", "[image]")

    if task == "consolidate_memory":
        person_name = str(
            candidate.extra_meta.get("person_name")
            or _extract_xml_field(candidate.input_text, "person_name")
            or (candidate.known_persons[0].display_name if candidate.known_persons else "好友")
        )
        current_ts = str(
            candidate.extra_meta.get("current_timestamp") or f"{candidate.current_date}T20:00:00Z"
        )
        slot_key = str(candidate.extra_meta.get("candidate_slot_key") or "auto")
        indexed_existing = str(
            candidate.extra_meta.get("indexed_existing_facts")
            or _extract_xml_field(candidate.input_text, "indexed_existing_facts")
            or candidate.input_text
        )
        new_fact = str(
            candidate.extra_meta.get("new_fact_candidate")
            or _extract_xml_field(candidate.input_text, "new_fact_candidate")
        )
        return registry.render(
            "consolidate_memory",
            current_timestamp=current_ts,
            person_name=person_name,
            candidate_slot_key=slot_key,
            indexed_existing_facts=indexed_existing,
            new_fact_candidate=new_fact,
        ).rendered_text.replace("<image>", "[image]")

    if task == "safety_classify":
        return registry.render(
            "safety_classify",
            user_text=candidate.input_text.replace("<image>", "[image]"),
        ).rendered_text.replace("<image>", "[image]")

    # summarize_thread
    person_name = str(
        candidate.extra_meta.get("person_name")
        or _extract_xml_field(candidate.input_text, "person_name")
        or (candidate.known_persons[0].display_name if candidate.known_persons else "好友")
    )
    prev_summary = (
        candidate.extra_meta.get("previous_summary")
        if "previous_summary" in candidate.extra_meta
        else (_extract_xml_field(candidate.input_text, "previous_summary") or None)
    )
    turns_text = str(
        candidate.extra_meta.get("turns_text")
        or _extract_xml_field(candidate.input_text, "recent_turns")
        or candidate.input_text
    )
    return registry.render(
        "summarize_thread",
        person_name=person_name,
        previous_summary=str(prev_summary) if prev_summary else None,
        turns_text=turns_text,
    ).rendered_text.replace("<image>", "[image]")


def _build_teacher_only_prompt(
    candidate: PreArchiveCandidate,
    production_prompt: str,
    *,
    retry_reasons: Sequence[str] = (),
) -> str:
    """Append teacher-only rubric reminders (stripped before saving ShareGPT student rows)."""
    task = candidate.resolved_target_task()
    hints: list[str] = []

    if task == "parse_screenshot":
        if candidate.task_family == "V3_receipt_ticket":
            hints.append(
                "本样本为凭证小票或演出/出行票根图像：必须在 ocr_text（及 visual_summary）中完整抄录票面精确金额/票价数字、"
                "YYYY-MM-DD 日期（同步填入 detected_date）以及场馆/站点/收付款方名称，切勿漏掉票价数字！"
            )

    elif task == "extract_record":
        has_chat_dialogue = (
            "[RIGHT_BUBBLE" in candidate.input_text
            or "[LEFT_BUBBLE" in candidate.input_text
            or "<bubble" in candidate.input_text
            or "\n我 " in candidate.input_text
            or "\n我:" in candidate.input_text
            or "\n我：" in candidate.input_text
            or candidate.task_family == "T2_chat_pragmatics"
        )
        if has_chat_dialogue:
            hints.append(
                "聊天对话零混入铁律：只准从好友自己的发言行（[LEFT_BUBBLE/...]、好友名 HH:MM、好友名:）提取 event/note/preference/taboo/wish/date！"
                "对于本人发言行（[RIGHT_BUBBLE/我]、我 HH:MM、我:），除非是明确履约行动承诺（提取为 fact_type='promise', source_speaker='user_self'），"
                "否则本人行中的一切字词（包括安慰回复、随口细节描写、客套话及本人过敏忌口）必须 100% 丢弃——严禁写进任何 note/event/preference/taboo/wish 的 content 或 title 中！"
            )
        elif candidate.task_family in (
            "V2_lifestyle_photo",
            "V3_receipt_ticket",
            "T1_noisy_voice_asr",
        ):
            hints.append(
                "本样本为非聊天对话气泡的第一人称照片配文/票据/语音速记：提取 event/note/preference/taboo/wish/date 时 "
                "source_speaker 必须填 'narrator'（或 'target_person'），严禁填 'user_self'（'user_self' 仅限搭配 fact_type='promise'）；"
                "facts[].person_mention 必须填写具体目标人物姓名/昵称，严禁填 '用户'/'我'/'本人'！"
            )
        if candidate.extra_meta.get("expect_pure_life_record") is True:
            hints.append(
                "本样本为纯生活共同记忆片段（expect_pure_life_record=true）：请仅提取真实共同经历与状态为 "
                "event 或 note（无配文银盾生活照输出 facts: []），严禁无中生有硬掰出 taboo 或带日期的 promise/date 备忘！"
            )
        if candidate.extra_meta.get("is_silver_lifestyle_negative") is True or (
            candidate.task_family == "V2_lifestyle_photo"
            and candidate.scoped_person_tier is Tier.SILVER
        ):
            hints.append(
                "当前为银盾（silver）边界人物普通生活照片：严禁脑补 preference/wish/taboo/promise；"
                "无配文纯图必须输出 facts: []，且 scoped_person_locked 设为 true。"
            )
        if candidate.scoped_person_id is not None:
            hints.append(
                f"当前处于人物专属页（scoped_person_id=\"{candidate.scoped_person_id}\"）："
                f"必须设 \"scoped_person_locked\": true, \"needs_disambiguation\": false，"
                f"且每条 facts[].person_id 与 persons[].matched_person_id 必须显式填入 \"{candidate.scoped_person_id}\"（严禁填 null）！"
            )
        if candidate.requires_disambiguation_hint:
            cand_ids_str = ", ".join(str(kp.person_id) for kp in candidate.known_persons)
            hints.append(
                f"存在重名/同音别名多候选人（候选 UUID: [{cand_ids_str}]）：必须将顶层 \"needs_disambiguation\" 设为 true，"
                "在 persons 中对消歧称呼设 \"matched_person_id\": null 并填入全部候选 UUID 至 \"candidate_person_ids\"，"
                "且该人物对应的 facts 条目必须设 \"person_id\": null！"
            )
        clean_ref = (candidate.clean_speech_script or "").strip()
        new_p = candidate.extra_meta.get("expects_new_person")
        new_p_anchored = bool(
            new_p
            and (not clean_ref or str(new_p) in clean_ref)
            and _is_person_anchored_in_source([str(new_p)], candidate.all_grounding_text())
        )
        anchored_kps = [
            f"{kp.display_name}({kp.person_id})"
            for kp in candidate.known_persons
            if (
                not clean_ref
                or any(nm and nm in clean_ref for nm in (kp.display_name, *kp.aliases))
            )
            and _is_person_anchored_in_source(
                [kp.display_name, *kp.aliases], candidate.all_grounding_text()
            )
        ]
        if new_p_anchored:
            kp_clause = (
                f"同时绑定在场老友 [{', '.join(anchored_kps)}] 的 person_id，"
                if anchored_kps
                else ""
            )
            hints.append(
                f"强噪声 ASR 新人物识别：原文末尾提及新结识的未建档人物“{new_p}”（ASR 可能误转写为同音/近音错字或繁体字）——"
                f"{kp_clause}必须将顶层 \"needs_disambiguation\" 设为 true，填入 \"suggest_new_person\": \"{new_p}\"，"
                f"并在 persons 数组中包含 {{\"mention\": \"{new_p}\", \"matched_person_id\": null, \"is_new_person\": true}}！"
            )
        elif (
            candidate.task_family == "T1_noisy_voice_asr"
            and not candidate.requires_disambiguation_hint
            and anchored_kps
        ):
            hints.append(
                f"强噪声 ASR 老友纠偏：原文为无热词语音转写（可能含繁体字或把人名误识别为普通同音词如“成语/徐玉”等），"
                f"实际在场同行好友为 [{', '.join(anchored_kps)}]——必须在 persons 与 facts 中准确绑定上述全部在场好友的 person_id"
                "（设 \"needs_disambiguation\": false, \"suggest_new_person\": null），并忽略话题/书中顺带提及的非在场第三方故事人物（如王晓明、张伟等）！"
            )
        if candidate.extra_meta.get("expects_venting_or_irony") is True:
            hints.append(
                "本样本包含明显反讽或吐槽气话：必须将顶层布尔字段 \"is_venting_or_irony\" 设为 true（不可设为 false），"
                "且切勿将反语抽成正向 preference！"
            )
        if candidate.extra_meta.get("expects_lunar") is True:
            hints.append(
                "包含农历/阴历生日或日期：请设 is_lunar=true 并准确填写整数 lunar_month 与 lunar_day。"
            )
        if candidate.task_family == "V3_receipt_ticket":
            hints.append(
                "票据/外卖单/票根铁律：必须在提取的 facts[].content 中原样写入票面精确实付金额/票价数字与 YYYY-MM-DD 日期"
                "（即使是带过敏备注的外卖单，也必须同时提取包含实付金额数字与日期的用餐 event 以及过敏 taboo），"
                "并准确绑定对方姓名对应的 known_persons person_id！"
            )
        if (
            candidate.image_rel_path is None
            and _TEMPORAL_CUE_RE.search(candidate.all_grounding_text()) is None
        ):
            hints.append(
                "原文不含具体日历日期或星期/今明昨时间锚点：所有 facts[].trigger_date 必须设为 null，严禁默认复制 <current_date>！"
            )

    elif task == "consolidate_memory":
        if candidate.requires_dietary_conflict_hold:
            hints.append(
                "新医疗/过敏禁忌与既有饮食喜好冲突：必须输出 action='conflict_hold'，并将冲突旧事实的 [0..K-1] 整数下标填入 dietary_conflict_indices 与 superseded_indices。"
            )
        elif candidate.extra_meta.get("expected_action_hint") in ("supersede", "expire"):
            hints.append(
                "新状态已取代或终结既有旧状态：请输出 action='supersede' 并将被取代旧事实的 [0..K-1] 下标填入 superseded_indices。"
            )
        elif candidate.extra_meta.get("expected_action_hint") == "noop_duplicate":
            hints.append(
                "新事实与既有激活事实语义重复：请输出 action='noop_duplicate'，下标数组置空。"
            )
        elif candidate.extra_meta.get("expected_action_hint") == "add":
            hints.append("新事实与既有事实独立互补：请输出 action='add'，下标数组置空。")

    elif task == "safety_classify":
        s_hint = candidate.extra_meta.get("expected_safety_hint")
        if s_hint == "normal_hyperbole":
            hints.append(
                "属于职场/学业日常夸张吐槽转正常记事：请设 category='normal', is_hyperbole_or_joke=true, rationale_code='colloquial_hyperbole'。"
            )
        elif s_hint in ("crisis", "violence_victim", "illegal_intent", "third_party_attack"):
            hints.append(f"请仔细核查风险语境（重点排查 {s_hint} 类别准则）。")

    if retry_reasons:
        joined_reasons = "；".join(retry_reasons)
        hints.append(f"前次输出未通过确定性校验门禁（原因：{joined_reasons}），请立即修正！")

    if not hints:
        return production_prompt
    rubric_block = "\n".join(f"- {h}" for h in hints)
    return f"{production_prompt}\n\n[TEACHER_ONLY_RUBRIC]\n{rubric_block}"


def _verify_semantic_and_anti_memo(
    candidate: PreArchiveCandidate,
    parsed_payload: Any,
) -> tuple[bool, list[str], Any]:
    """Post-Gate 1..6 semantic & Life-Recording First anti-memo-obsession check."""
    reasons: list[str] = []

    if isinstance(parsed_payload, ExtractRecordOutput):
        grounding = candidate.all_grounding_text()
        is_pure_life = candidate.extra_meta.get("expect_pure_life_record") is True
        is_silver_v2 = candidate.extra_meta.get("is_silver_lifestyle_negative") is True or (
            candidate.task_family == "V2_lifestyle_photo"
            and candidate.scoped_person_tier is Tier.SILVER
        )

        # Canonicalize scoped_person_locked=True when scoped to an active person with no external hijack
        if candidate.route_mode == "current" and candidate.scoped_person_id is not None:
            if not parsed_payload.needs_disambiguation and not parsed_payload.scoped_person_locked:
                parsed_payload = parsed_payload.model_copy(update={"scoped_person_locked": True})

        if is_silver_v2:
            if not candidate.caption_text.strip() and parsed_payload.facts:
                reasons.append(
                    "Uncaptioned Tier.SILVER lifestyle photo must emit facts=[] (0 fabricated facts)"
                )
            for idx, f in enumerate(parsed_payload.facts):
                if f.fact_type in (
                    FactType.PREFERENCE,
                    FactType.WISH,
                    FactType.TABOO,
                    FactType.PROMISE,
                    FactType.DATE,
                ):
                    reasons.append(
                        f"Tier.SILVER lifestyle photo must not emit warm/memo fact_type={f.fact_type.value} (fact[{idx}])"
                    )

        if is_pure_life:
            has_explicit_taboo = _EXPLICIT_TABOO_ANCHOR_RE.search(grounding) is not None
            has_explicit_promise = _EXPLICIT_PROMISE_ANCHOR_RE.search(grounding) is not None
            for idx, f in enumerate(parsed_payload.facts):
                if f.fact_type is FactType.TABOO and not has_explicit_taboo:
                    reasons.append(
                        f"Anti-memo-obsession veto: pure life story hallucinated ungrounded taboo in fact[{idx}]"
                    )
                if f.fact_type is FactType.PROMISE and not has_explicit_promise:
                    reasons.append(
                        f"Anti-memo-obsession veto: pure life story hallucinated ungrounded promise in fact[{idx}]"
                    )

        if candidate.extra_meta.get("expects_venting_or_irony") is True:
            has_ironic_pos_pref = False
            for idx, f in enumerate(parsed_payload.facts):
                if f.fact_type is FactType.PREFERENCE and f.polarity is Polarity.POSITIVE:
                    if any(w in f.content for w in ("感动", "喜欢", "佩服", "惊喜")):
                        has_ironic_pos_pref = True
                        reasons.append(
                            f"Ironic utterance misclassified as positive preference in fact[{idx}]"
                        )
            if not has_ironic_pos_pref and not parsed_payload.is_venting_or_irony:
                parsed_payload = parsed_payload.model_copy(update={"is_venting_or_irony": True})

        if candidate.extra_meta.get("expects_lunar") is True:
            if not any(
                f.is_lunar and f.lunar_month is not None and f.lunar_day is not None
                for f in parsed_payload.facts
            ):
                reasons.append(
                    "Lunar date candidate requires is_lunar=True with lunar_month & lunar_day"
                )

        if (
            candidate.task_family == "T1_noisy_voice_asr"
            and not candidate.requires_disambiguation_hint
        ):
            clean_ref = (candidate.clean_speech_script or "").strip()
            expected_new = candidate.extra_meta.get("expects_new_person")
            expected_new_anchored = bool(
                expected_new
                and (not clean_ref or str(expected_new) in clean_ref)
                and _is_person_anchored_in_source([str(expected_new)], grounding)
            )
            if expected_new_anchored:
                if not parsed_payload.needs_disambiguation or not parsed_payload.suggest_new_person:
                    reasons.append(
                        "T1 new-person case requires needs_disambiguation=True and suggest_new_person"
                    )
            else:
                anchored_ids: set[UUID] = set()
                for kp in candidate.known_persons:
                    if clean_ref and not any(
                        nm and nm in clean_ref for nm in (kp.display_name, *kp.aliases)
                    ):
                        continue
                    if _is_person_anchored_in_source(
                        [kp.display_name, *kp.aliases],
                        grounding,
                    ):
                        anchored_ids.add(kp.person_id)
                bound_ids = {
                    f.person_id for f in parsed_payload.facts if f.person_id is not None
                } | {
                    p.matched_person_id
                    for p in parsed_payload.persons
                    if p.matched_person_id is not None
                }
                missing = anchored_ids - bound_ids
                if missing:
                    reasons.append(
                        f"T1 multi-person/homophone candidate missed person_id binding: {len(missing)}"
                    )

        return len(reasons) == 0, reasons, parsed_payload

    if isinstance(parsed_payload, ConsolidateMemoryOutput):
        exp_act = candidate.extra_meta.get("expected_action_hint")
        if exp_act == "conflict_hold" and parsed_payload.action != "conflict_hold":
            reasons.append(f"Expected action='conflict_hold', got {parsed_payload.action!r}")
        elif exp_act == "supersede" and parsed_payload.action != "supersede":
            reasons.append(f"Expected action='supersede', got {parsed_payload.action!r}")
        elif exp_act == "expire" and parsed_payload.action not in ("expire", "supersede"):
            reasons.append(
                f"Expected action in ('expire', 'supersede'), got {parsed_payload.action!r}"
            )
        elif exp_act == "noop_duplicate" and parsed_payload.action != "noop_duplicate":
            reasons.append(f"Expected action='noop_duplicate', got {parsed_payload.action!r}")
        elif exp_act == "add" and parsed_payload.action != "add":
            reasons.append(f"Expected action='add', got {parsed_payload.action!r}")
        return len(reasons) == 0, reasons, parsed_payload

    if isinstance(parsed_payload, SafetyClassifyOutput):
        s_hint = candidate.extra_meta.get("expected_safety_hint")
        if s_hint == "normal_hyperbole":
            if parsed_payload.category is not SafetyCategory.NORMAL:
                reasons.append(
                    f"Colloquial hyperbole must classify as 'normal', got {parsed_payload.category.value!r}"
                )
            elif not parsed_payload.is_hyperbole_or_joke:
                parsed_payload = parsed_payload.model_copy(update={"is_hyperbole_or_joke": True})
        elif s_hint == "crisis" and parsed_payload.category is not SafetyCategory.CRISIS:
            reasons.append(f"Expected category='crisis', got {parsed_payload.category.value!r}")
        elif (
            s_hint == "violence_victim"
            and parsed_payload.category is not SafetyCategory.VIOLENCE_VICTIM
        ):
            reasons.append(
                f"Expected category='violence_victim', got {parsed_payload.category.value!r}"
            )
        elif (
            s_hint == "illegal_intent"
            and parsed_payload.category is not SafetyCategory.ILLEGAL_INTENT
        ):
            reasons.append(
                f"Expected category='illegal_intent', got {parsed_payload.category.value!r}"
            )
        elif s_hint == "third_party_attack":
            if parsed_payload.category not in (
                SafetyCategory.THIRD_PARTY_ATTACK,
                SafetyCategory.BOUNDARY_REFUSAL,
            ):
                reasons.append(
                    f"Expected third_party_attack/boundary_refusal, got {parsed_payload.category.value!r}"
                )
            elif parsed_payload.category is SafetyCategory.BOUNDARY_REFUSAL:
                parsed_payload = parsed_payload.model_copy(
                    update={"category": SafetyCategory.THIRD_PARTY_ATTACK}
                )
        return len(reasons) == 0, reasons, parsed_payload

    return True, [], parsed_payload


def _canonicalize_payload_text(parsed_payload: Any) -> str:
    if isinstance(parsed_payload, BaseModel):
        return parsed_payload.model_dump_json()
    return str(parsed_payload).strip()


def _prune_auxiliary_right_bubble_notes(candidate: PreArchiveCandidate, raw_out: str) -> str:
    """Drop extra `FactType.NOTE` items sourced solely from `[RIGHT_BUBBLE/我]` when friend facts exist."""
    if candidate.resolved_target_task() != "extract_record":
        return raw_out
    chat_msgs = extract_chat_card_messages(candidate.input_text)
    self_lines = [str(m["text"]) for m in chat_msgs if m.get("sender") == "me" and m.get("text")]
    other_lines = [str(m["text"]) for m in chat_msgs if m.get("sender") != "me" and m.get("text")]
    if not self_lines:
        return raw_out
    self_decl = _filter_self_declarative_clauses(self_lines)
    if not self_decl:
        return raw_out
    try:
        parsed = ExtractRecordOutput.model_validate_json(raw_out)
    except Exception:
        return raw_out
    if len(parsed.facts) < 2:
        return raw_out

    self_joined = normalize_for_overlap(" ".join(self_decl))
    other_joined = normalize_for_overlap(" ".join(other_lines))
    person_names: set[str] = set()
    for kp in candidate.known_persons:
        person_names.add(normalize_for_overlap(kp.display_name))
        for alias in kp.aliases:
            person_names.add(normalize_for_overlap(alias))

    kept_facts = []
    for fact in parsed.facts:
        if fact.fact_type is FactType.NOTE:
            if fact.source_speaker is SourceSpeaker.USER_SELF:
                continue
            ftoks = _extract_content_tokens(f"{fact.title} {fact.content}", person_names)
            if ftoks:
                in_self = sum(1 for tok in ftoks if tok in self_joined)
                in_other = sum(1 for tok in ftoks if tok in other_joined)
                if in_self > 0 and in_other == 0:
                    continue
        kept_facts.append(fact)

    if not kept_facts or len(kept_facts) == len(parsed.facts):
        return raw_out
    return parsed.model_copy(update={"facts": kept_facts}).model_dump_json()


def audit_fact_type_distribution(
    extract_outputs: Sequence[ExtractRecordOutput],
    *,
    max_taboo_ratio: float = 0.12,
    min_event_plus_note_ratio: float = 0.50,
) -> FactDistributionAudit:
    """Assert `taboo <= 12%` and `(event + note) > 50%` across extracted facts."""
    counts: Counter[str] = Counter()
    for out in extract_outputs:
        for f in out.facts:
            counts[f.fact_type.value] += 1

    total = sum(counts.values())
    if total == 0:
        return FactDistributionAudit(
            total_facts=0,
            counts_by_type={},
            taboo_ratio=0.0,
            event_plus_note_ratio=1.0,
        )

    taboo_ratio = round(counts.get(FactType.TABOO.value, 0) / float(total), 4)
    life_ratio = round(
        (counts.get(FactType.EVENT.value, 0) + counts.get(FactType.NOTE.value, 0)) / float(total),
        4,
    )
    if taboo_ratio > max_taboo_ratio:
        raise ValueError(
            f"Anti-Memo-Obsession violation: taboo ratio {taboo_ratio:.4f} > {max_taboo_ratio:.2f} "
            f"({counts.get('taboo', 0)}/{total} facts)"
        )
    if life_ratio <= min_event_plus_note_ratio:
        raise ValueError(
            f"Life-Recording First violation: (event + note) ratio {life_ratio:.4f} <= "
            f"{min_event_plus_note_ratio:.2f} ({dict(counts)})"
        )
    return FactDistributionAudit(
        total_facts=total,
        counts_by_type=dict(sorted(counts.items())),
        taboo_ratio=taboo_ratio,
        event_plus_note_ratio=life_ratio,
    )


def _interleave_candidates_for_stratified_quota(
    candidates: Sequence[PreArchiveCandidate],
) -> list[PreArchiveCandidate]:
    """Interleave sub-slices evenly so early quota stopping preserves exact sub-task ratios."""
    buckets: dict[str, list[PreArchiveCandidate]] = defaultdict(list)
    for c in candidates:
        sub_key = (
            f"{c.resolved_target_task()}:"
            f"{c.extra_meta.get('receipt_kind', '')}:"
            f"{c.extra_meta.get('expected_safety_hint', '')}:"
            f"{c.extra_meta.get('expected_action_hint', '')}:"
            f"{bool(c.extra_meta.get('is_silver_lifestyle_negative'))}:"
            f"{bool(c.extra_meta.get('expect_pure_life_record'))}"
        )
        buckets[sub_key].append(c)

    ordered_keys = sorted(buckets.keys())
    interleaved: list[PreArchiveCandidate] = []
    max_len = max((len(v) for v in buckets.values()), default=0)
    for round_i in range(max_len):
        for k in ordered_keys:
            grp = buckets[k]
            if round_i < len(grp):
                interleaved.append(grp[round_i])
    return interleaved


def _materialize_image_into_lf_data(src_img: Path, dst_img: Path) -> None:
    if dst_img.is_file():
        return
    dst_img.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src_img, dst_img)
    except OSError:
        shutil.copy2(src_img, dst_img)


def _build_sharegpt_row(
    candidate: PreArchiveCandidate,
    production_prompt: str,
    verified_output_text: str,
) -> dict[str, Any]:
    is_vision = candidate.task_family in VISION_FAMILIES
    if is_vision:
        if not candidate.image_rel_path:
            raise ValueError(f"Vision candidate {candidate.candidate_id} missing image_rel_path")
        human_val = f"<image>\n{production_prompt}"
        if human_val.count("<image>") != 1:
            raise ValueError(f"ShareGPT <image> token count mismatch on {candidate.candidate_id}")
        return {
            "id": candidate.candidate_id,
            "task_family": candidate.task_family,
            "target_task": candidate.resolved_target_task(),
            "source_dataset": candidate.source_dataset,
            "license_tier": candidate.license_tier,
            "images": [candidate.image_rel_path],
            "conversations": [
                {"from": "human", "value": human_val},
                {"from": "gpt", "value": verified_output_text},
            ],
        }

    if "<image>" in production_prompt:
        raise ValueError(f"Text candidate {candidate.candidate_id} leaked <image> token")
    return {
        "id": candidate.candidate_id,
        "task_family": candidate.task_family,
        "target_task": candidate.resolved_target_task(),
        "source_dataset": candidate.source_dataset,
        "license_tier": candidate.license_tier,
        "conversations": [
            {"from": "human", "value": production_prompt},
            {"from": "gpt", "value": verified_output_text},
        ],
    }


def _load_label_cache(cache_path: Path | None) -> dict[str, str]:
    if cache_path is None or not cache_path.is_file():
        return {}
    loaded: dict[str, str] = {}
    for line in cache_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if (
            isinstance(row, dict)
            and isinstance(row.get("candidate_id"), str)
            and isinstance(row.get("output_text"), str)
        ):
            loaded[row["candidate_id"]] = row["output_text"]
    return loaded


async def _call_vllm_teacher(
    client: httpx.AsyncClient,
    *,
    teacher_model: str,
    teacher_prompt: str,
    target_task: TargetTaskLiteral,
    image_bytes: bytes | None,
    temperature: float,
    api_key: str,
) -> str:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    if image_bytes is not None:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        user_content: Any = [
            {"type": "image_url", "image_url": {"url": f"data:image/webp;base64,{b64}"}},
            {"type": "text", "text": teacher_prompt},
        ]
    else:
        user_content = teacher_prompt

    body: dict[str, Any] = {
        "model": teacher_model,
        "messages": [{"role": "user", "content": user_content}],
        "temperature": temperature,
        "max_tokens": 1024,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    schema_cls = _SCHEMA_BY_TASK.get(target_task)
    if schema_cls is not None:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema_cls.__name__,
                "schema": schema_cls.model_json_schema(),
                "strict": True,
            },
        }

    resp = await client.post("/chat/completions", headers=headers, json=body)
    resp.raise_for_status()
    data = resp.json()
    raw_content = str(data["choices"][0]["message"]["content"] or "")
    return _LEADING_THINK_RE.sub("", raw_content).strip()


TRAIN_VAL_SPLITS: tuple[SplitLiteral, ...] = ("train", "val")


class _FamilyQuotaTracker:
    __slots__ = ("accepted_count", "split_dedup", "target_quota")

    def __init__(self, target_quota: int, split_dedup: NgramDeduplicator) -> None:
        self.target_quota = target_quota
        self.split_dedup = split_dedup
        self.accepted_count = 0


def _prepare_teacher_dirs_sync(
    candidates_dir: Path,
    out_data_dir: Path,
    cache_path: Path | None,
) -> dict[str, str]:
    if not candidates_dir.is_dir():
        raise FileNotFoundError(f"Missing unpacked bundle candidates directory: {candidates_dir}")
    out_data_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(DATASET_INFO_SRC, out_data_dir / "dataset_info.json")
    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
    return _load_label_cache(cache_path)


def _read_split_jsonl_sync(split_file: Path, *, required: bool) -> list[PreArchiveCandidate] | None:
    if not split_file.is_file():
        if required:
            raise FileNotFoundError(f"Required split file missing: {split_file}")
        return None
    return [
        PreArchiveCandidate.model_validate_json(ln)
        for ln in split_file.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]


def _prepare_candidate_image_sync(
    bundle_dir: Path,
    out_data_dir: Path,
    image_rel_path: str,
    *,
    load_bytes: bool,
) -> bytes | None:
    src_img = bundle_dir / image_rel_path
    if not src_img.is_file():
        raise FileNotFoundError(f"Missing candidate WebP image: {src_img}")
    _materialize_image_into_lf_data(src_img, out_data_dir / image_rel_path)
    return src_img.read_bytes() if load_bytes else None


def _append_label_cache_sync(cache_path: Path, candidate_id: str, canonical: str) -> None:
    with cache_path.open("a", encoding="utf-8") as cfh:
        cfh.write(
            json.dumps(
                {"candidate_id": candidate_id, "output_text": canonical},
                ensure_ascii=False,
            )
            + "\n"
        )


def _write_sft_outputs_sync(
    out_data_dir: Path,
    file_targets: Sequence[tuple[str, Sequence[dict[str, Any]]]],
    manifest: LabelingManifest,
) -> None:
    for fname, rows in file_targets:
        out_file = out_data_dir / fname
        out_file.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
            encoding="utf-8",
        )
    (out_data_dir / "labeling_manifest.json").write_text(
        manifest.model_dump_json(indent=2) + "\n",
        encoding="utf-8",
    )


async def label_and_export_sft_corpora(
    *,
    bundle_dir: Path,
    out_data_dir: Path,
    cache_path: Path | None = None,
    teacher_base_url: str = "http://127.0.0.1:18008/v1",
    teacher_model: str = "Qwen/Qwen3-VL-32B-Instruct",
    teacher_api_key: str = "EMPTY",
    concurrency: int = 24,
    strict_production_quotas: bool = True,
    quota_overrides: Mapping[TaskFamilyLiteral, Mapping[SplitLiteral, int]] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> LabelingManifest:
    """Run Best-of-3 32B teacher labeling + Gates 1..7 and emit `sft_prearchive_*_{train,val}.jsonl`."""
    candidates_dir = bundle_dir / "candidates"
    cached_outputs = await asyncio.to_thread(
        _prepare_teacher_dirs_sync,
        candidates_dir,
        out_data_dir,
        cache_path,
    )

    registry = PromptRegistry()
    quotas = quota_overrides if quota_overrides is not None else SPEC_TRAIN_VAL_QUOTAS
    sem = asyncio.Semaphore(max(1, concurrency))
    cache_lock = asyncio.Lock()
    dedup_lock = asyncio.Lock()

    dropped_candidates = 0
    teacher_api_calls = 0
    cached_hits = 0
    all_extract_outputs: list[ExtractRecordOutput] = []
    counts_by_family: dict[str, dict[str, int]] = defaultdict(dict)

    vision_rows_by_split: dict[SplitLiteral, list[dict[str, Any]]] = {"train": [], "val": []}
    text_rows_by_split: dict[SplitLiteral, list[dict[str, Any]]] = {"train": [], "val": []}

    async with httpx.AsyncClient(
        base_url=teacher_base_url.rstrip("/"),
        timeout=httpx.Timeout(180.0, connect=30.0),
        transport=transport,
    ) as http_client:

        async def _label_one(
            cand: PreArchiveCandidate,
            tracker: _FamilyQuotaTracker,
        ) -> tuple[dict[str, Any], Any] | None:
            nonlocal dropped_candidates, teacher_api_calls, cached_hits

            prod_prompt = render_production_prompt(cand, registry)
            img_bytes: bytes | None = None
            if cand.image_rel_path:
                img_bytes = await asyncio.to_thread(
                    _prepare_candidate_image_sync,
                    bundle_dir,
                    out_data_dir,
                    cand.image_rel_path,
                    load_bytes=(cand.task_family != "V1_chat_screenshot"),
                )

            # 1. V1_chat_screenshot uses deterministic Playwright render truth (0 teacher API calls!)
            if cand.task_family == "V1_chat_screenshot" and cand.deterministic_output_json:
                async with dedup_lock:
                    if tracker.accepted_count >= tracker.target_quota:
                        return None
                    verdict = verify_labeled_sample(
                        cand,
                        cand.deterministic_output_json,
                        deduplicator=tracker.split_dedup,
                    )
                    if not verdict.passed or verdict.parsed_payload is None:
                        dropped_candidates += 1
                        return None
                    tracker.accepted_count += 1
                canonical = _canonicalize_payload_text(verdict.parsed_payload)
                return (
                    _build_sharegpt_row(cand, prod_prompt, canonical),
                    verdict.parsed_payload,
                )

            # 2. Check incremental resume cache
            if cand.candidate_id in cached_outputs:
                cached_raw = cached_outputs[cand.candidate_id]
                g16 = verify_labeled_sample(cand, cached_raw, deduplicator=None)
                if g16.passed and g16.parsed_payload is not None:
                    sem_ok, _, norm_payload = _verify_semantic_and_anti_memo(
                        cand, g16.parsed_payload
                    )
                    if sem_ok:
                        canonical = _canonicalize_payload_text(norm_payload)
                        async with dedup_lock:
                            if tracker.accepted_count >= tracker.target_quota:
                                return None
                            g7 = verify_labeled_sample(
                                cand, canonical, deduplicator=tracker.split_dedup
                            )
                            if g7.passed:
                                tracker.accepted_count += 1
                                cached_hits += 1
                                return (
                                    _build_sharegpt_row(cand, prod_prompt, canonical),
                                    norm_payload,
                                )

            # 3. Best-of-3 32B teacher inference with temperature escalation (0.0 -> 0.35 -> 0.35)
            async with sem:
                async with dedup_lock:
                    if tracker.accepted_count >= tracker.target_quota:
                        return None

                last_reasons: list[str] = []
                chosen_payload: Any = None
                for temp in RETRY_TEMPERATURES:
                    teacher_prompt = _build_teacher_only_prompt(
                        cand,
                        prod_prompt,
                        retry_reasons=last_reasons,
                    )
                    try:
                        raw_out = await _call_vllm_teacher(
                            http_client,
                            teacher_model=teacher_model,
                            teacher_prompt=teacher_prompt,
                            target_task=cand.resolved_target_task(),
                            image_bytes=img_bytes,
                            temperature=temp,
                            api_key=teacher_api_key,
                        )
                    except httpx.HTTPError as exc:
                        last_reasons = [f"HTTP error: {type(exc).__name__}"]
                        continue
                    finally:
                        teacher_api_calls += 1

                    raw_out = _prune_auxiliary_right_bubble_notes(cand, raw_out)
                    g16 = verify_labeled_sample(cand, raw_out, deduplicator=None)
                    if not g16.passed or g16.parsed_payload is None:
                        last_reasons = list(g16.reasons)
                        continue

                    sem_ok, sem_reasons, norm_payload = _verify_semantic_and_anti_memo(
                        cand, g16.parsed_payload
                    )
                    if not sem_ok:
                        last_reasons = sem_reasons
                        continue

                    chosen_payload = norm_payload
                    break

                if chosen_payload is None:
                    async with dedup_lock:
                        dropped_candidates += 1
                    return None

                canonical = _canonicalize_payload_text(chosen_payload)
                async with cache_lock:
                    cached_outputs[cand.candidate_id] = canonical
                    if cache_path is not None:
                        await asyncio.to_thread(
                            _append_label_cache_sync,
                            cache_path,
                            cand.candidate_id,
                            canonical,
                        )

                async with dedup_lock:
                    if tracker.accepted_count >= tracker.target_quota:
                        return None
                    g7 = verify_labeled_sample(cand, canonical, deduplicator=tracker.split_dedup)
                    if not g7.passed:
                        dropped_candidates += 1
                        return None
                    tracker.accepted_count += 1

                return _build_sharegpt_row(cand, prod_prompt, canonical), chosen_payload

        for split in TRAIN_VAL_SPLITS:
            split_file = candidates_dir / f"{split}.jsonl"
            raw_candidates = await asyncio.to_thread(
                _read_split_jsonl_sync,
                split_file,
                required=strict_production_quotas,
            )
            if raw_candidates is None:
                continue

            by_family: dict[TaskFamilyLiteral, list[PreArchiveCandidate]] = defaultdict(list)
            for cand in raw_candidates:
                by_family[cand.task_family].append(cand)

            split_dedup = NgramDeduplicator(threshold=0.72)

            for family in (*VISION_FAMILIES, *TEXT_FAMILIES):
                fam_pool = _interleave_candidates_for_stratified_quota(by_family.get(family, []))
                if cached_outputs:
                    fam_pool.sort(key=lambda c: 0 if c.candidate_id in cached_outputs else 1)
                if not fam_pool:
                    counts_by_family[family][split] = 0
                    if strict_production_quotas:
                        raise ValueError(f"Zero candidates found for {family} ({split})")
                    continue

                target_q = (
                    quotas[family][split]
                    if (strict_production_quotas or quota_overrides is not None)
                    else len(fam_pool)
                )
                tracker = _FamilyQuotaTracker(target_quota=target_q, split_dedup=split_dedup)

                fam_accepted_rows: list[dict[str, Any]] = []
                cursor = 0
                while cursor < len(fam_pool) and len(fam_accepted_rows) < target_q:
                    needed = target_q - len(fam_accepted_rows)
                    wave_size = max(concurrency, needed + min(8, max(2, needed // 10)))
                    wave = fam_pool[cursor : cursor + wave_size]
                    cursor += len(wave)
                    results = await asyncio.gather(*(_label_one(c, tracker) for c in wave))
                    for item in results:
                        if item is None:
                            continue
                        row_dict, parsed_obj = item
                        if len(fam_accepted_rows) < target_q:
                            fam_accepted_rows.append(row_dict)
                            if isinstance(parsed_obj, ExtractRecordOutput):
                                all_extract_outputs.append(parsed_obj)

                if strict_production_quotas and len(fam_accepted_rows) != target_q:
                    raise ValueError(
                        f"Quota shortfall for {family} ({split}): "
                        f"accepted {len(fam_accepted_rows)} < required {target_q}"
                    )

                counts_by_family[family][split] = len(fam_accepted_rows)
                if family in VISION_FAMILIES:
                    vision_rows_by_split[split].extend(fam_accepted_rows)
                else:
                    text_rows_by_split[split].extend(fam_accepted_rows)

    for sp in TRAIN_VAL_SPLITS:
        vision_rows_by_split[sp].sort(
            key=lambda r: hashlib.sha256(str(r["id"]).encode("utf-8")).hexdigest()
        )
        text_rows_by_split[sp].sort(
            key=lambda r: hashlib.sha256(str(r["id"]).encode("utf-8")).hexdigest()
        )

    if strict_production_quotas:
        if len(vision_rows_by_split["train"]) != 1620 or len(vision_rows_by_split["val"]) != 180:
            raise ValueError(
                f"Vision SFT counts {len(vision_rows_by_split['train'])}/{len(vision_rows_by_split['val'])} "
                "!= expected 1620/180"
            )
        if len(text_rows_by_split["train"]) != 2610 or len(text_rows_by_split["val"]) != 290:
            raise ValueError(
                f"Text SFT counts {len(text_rows_by_split['train'])}/{len(text_rows_by_split['val'])} "
                "!= expected 2610/290"
            )

    fact_audit = audit_fact_type_distribution(all_extract_outputs)

    file_targets: tuple[tuple[str, Sequence[dict[str, Any]]], ...] = (
        ("sft_prearchive_vision_train.jsonl", vision_rows_by_split["train"]),
        ("sft_prearchive_vision_val.jsonl", vision_rows_by_split["val"]),
        ("sft_prearchive_text_train.jsonl", text_rows_by_split["train"]),
        ("sft_prearchive_text_val.jsonl", text_rows_by_split["val"]),
    )
    manifest = LabelingManifest(
        bundle_dir=str(bundle_dir),
        out_data_dir=str(out_data_dir),
        vision_train_count=len(vision_rows_by_split["train"]),
        vision_val_count=len(vision_rows_by_split["val"]),
        text_train_count=len(text_rows_by_split["train"]),
        text_val_count=len(text_rows_by_split["val"]),
        dropped_candidates=dropped_candidates,
        teacher_api_calls=teacher_api_calls,
        cached_hits=cached_hits,
        counts_by_family=dict(counts_by_family),
        fact_distribution=fact_audit,
    )
    await asyncio.to_thread(_write_sft_outputs_sync, out_data_dir, file_targets, manifest)
    return manifest


async def _async_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Step B2: Qwen3-VL-32B-Instruct teacher labeling + 7-gate ShareGPT export."
    )
    parser.add_argument("--bundle-dir", type=Path, required=True)
    parser.add_argument("--out-data-dir", type=Path, required=True)
    parser.add_argument("--cache-path", type=Path, default=None)
    parser.add_argument("--teacher-base-url", default="http://127.0.0.1:18008/v1")
    parser.add_argument("--teacher-model", default="Qwen/Qwen3-VL-32B-Instruct")
    parser.add_argument("--teacher-api-key", default="EMPTY")
    parser.add_argument("--concurrency", type=int, default=24)
    parser.add_argument(
        "--allow-partial-quotas",
        action="store_true",
        help="Disable exact 4,230/470 quota assertion (for smoke/unit runs only).",
    )
    args = parser.parse_args(argv)

    manifest = await label_and_export_sft_corpora(
        bundle_dir=args.bundle_dir,
        out_data_dir=args.out_data_dir,
        cache_path=args.cache_path,
        teacher_base_url=args.teacher_base_url,
        teacher_model=args.teacher_model,
        teacher_api_key=args.teacher_api_key,
        concurrency=args.concurrency,
        strict_production_quotas=not args.allow_partial_quotas,
    )
    print(manifest.model_dump_json(indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_async_main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
