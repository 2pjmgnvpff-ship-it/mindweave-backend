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
import datetime as dt
import hashlib
import json
import os
import re
import shutil
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal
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
    _extract_dialogue_self_and_other_lines,
    _extract_self_exclusive_trait_tokens,
    _filter_self_declarative_clauses,
    _is_person_anchored_in_source,
    normalize_for_overlap,
    verify_labeled_sample,
)
from pydantic import BaseModel, ConfigDict, Field

from mindweave.ai.prompts.registry import PromptRegistry
from mindweave.ai.schemas.contracts import (
    ConsolidateMemoryOutput,
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractedPersonJournal,
    ExtractRecordOutput,
    KnownPersonRef,
    SafetyClassifyOutput,
    ScreenshotParseOutput,
    format_extract_calendar_context,
)
from mindweave.shared.enums import (
    FactType,
    Polarity,
    SafetyCategory,
    SourceSpeaker,
    Tier,
    TimeStatus,
)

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
    "T6_multiperson_colloquial_journal",
)

SPEC_V1_TRAIN_VAL_QUOTAS: dict[TaskFamilyLiteral, dict[SplitLiteral, int]] = {
    "V1_chat_screenshot": {"train": 720, "val": 80, "holdout": 36},
    "V2_lifestyle_photo": {"train": 540, "val": 60, "holdout": 30},
    "V3_receipt_ticket": {"train": 360, "val": 40, "holdout": 24},
    "T1_noisy_voice_asr": {"train": 900, "val": 100, "holdout": 48},
    "T2_chat_pragmatics": {"train": 720, "val": 80, "holdout": 36},
    "T3_slot_consolidation": {"train": 450, "val": 50, "holdout": 26},
    "T4_safety_classify": {"train": 360, "val": 40, "holdout": 24},
    "T5_summarize_thread": {"train": 180, "val": 20, "holdout": 16},
}

SPEC_TRAIN_VAL_QUOTAS: dict[TaskFamilyLiteral, dict[SplitLiteral, int]] = {
    **SPEC_V1_TRAIN_VAL_QUOTAS,
    "T6_multiperson_colloquial_journal": {"train": 810, "val": 90, "holdout": 48},
}
SPEC_V2_TRAIN_VAL_QUOTAS = SPEC_TRAIN_VAL_QUOTAS

RETRY_TEMPERATURES: tuple[float, ...] = (0.0, 0.35, 0.35)
ZERO_BUFFER_RETRY_TEMPERATURES: tuple[float, ...] = (0.0, 0.25, 0.35, 0.45, 0.55)

_LEADING_THINK_RE = re.compile(r"^\s*<think>[\s\S]*?</think>\s*", re.IGNORECASE)
_XML_TAG_EXTRACT_RE = {
    "person_name": re.compile(r"<person_name>([\s\S]*?)</person_name>"),
    "indexed_existing_facts": re.compile(
        r"<indexed_existing_facts>([\s\S]*?)</indexed_existing_facts>"
    ),
    "new_fact_candidate": re.compile(r"<new_fact_candidate>([\s\S]*?)</new_fact_candidate>"),
    "previous_summary": re.compile(r"<previous_summary>([\s\S]*?)</previous_summary>"),
    "recent_turns": re.compile(r"<recent_turns>([\s\S]*?)</recent_turns>"),
    "current_date": re.compile(r"<current_date>([\s\S]*?)</current_date>"),
    "route_mode": re.compile(r"<route_mode>([\s\S]*?)</route_mode>"),
    "input_source": re.compile(r"<input_source>([\s\S]*?)</input_source>"),
    "scoped_person_id": re.compile(r"<scoped_person_id>([\s\S]*?)</scoped_person_id>"),
    "scoped_person_tier": re.compile(r"<scoped_person_tier>([\s\S]*?)</scoped_person_tier>"),
    "known_persons": re.compile(r"<known_persons>([\s\S]*?)</known_persons>"),
    "user_input": re.compile(r"<user_input>([\s\S]*?)</user_input>"),
    "user_text": re.compile(r"<user_text>([\s\S]*?)</user_text>"),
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
        elif candidate.task_family == "T6_multiperson_colloquial_journal":
            input_source = (
                "voice"
                if (candidate.clean_speech_script and candidate.clean_speech_script.strip())
                else "text"
            )
        elif candidate.task_family == "T2_chat_pragmatics":
            input_source = "chat"
        else:
            input_source = "text"

        user_input = (candidate.input_text.strip() or candidate.caption_text.strip()).replace(
            "<image>", "[image]"
        )
        rendered = registry.render(
            "extract_record",
            current_date=format_extract_calendar_context(candidate.current_date),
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
    enforce_v2_gate8: bool = False,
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
        is_uncaptioned_silver_v2 = (
            candidate.task_family == "V2_lifestyle_photo"
            and (
                candidate.scoped_person_tier is Tier.SILVER
                or candidate.extra_meta.get("is_silver_lifestyle_negative") is True
            )
            and not (candidate.caption_text.strip() or candidate.input_text.strip())
        )
        if not is_uncaptioned_silver_v2:
            hints.append(
                "原子化槽位定型、极性与人物数组完整性铁律：taboo 一律设 polarity='negative'（保留原文连续复合词如“芒果过敏”“乳糖不耐受”）；"
                "wish 一律设 polarity='positive'（含想买的礼物及对方气泡“周末去吃X好不好？”提议）；"
                "本人答应或需向对方交付/代办事项（陪去复查/看雪、下周交某表、帮忙推荐/捎带）一律设 fact_type='promise'（有未来日期时设 reminder_recurrence='once'，严禁设 'date' 或 'yearly'）；"
                "阶段完成节点（如考完大考）、出行意向（下个月去某地旅游）、短期偶发扭伤休养（设 polarity='negative', should_remind=false，勿标 taboo）及越界/甩锅冲突（设 polarity='negative'）均设 fact_type='event'；"
                "正负喜好同现必须拆为两条独立 facts（positive preference + negative taboo/preference，严禁合并为 neutral）；"
                "新旧习惯演变必须拆为三条独立 facts（past positive + current negative + current positive）；"
                "「这周X/本周X」严格取 <current_date> 中『本周:周X=YYYY-MM-DD』，「下周X」取『下周:下周X=YYYY-MM-DD』；"
                "作废的前任旧记录整行 100% 彻底剔除；且每位有效人物都必须在 persons[] 与 person_journals[] 中 1:1 对齐（严禁误绑未提及的 <known_persons>）！"
            )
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
                "聊天对话零混入铁律：好友发言行（[LEFT_BUBBLE/...]、<bubble side='left'>、好友名 HH:MM、好友名:）提取的 event/note/preference/taboo/wish/date 必须设 source_speaker='target_person'！"
                "对于本人发言行（[RIGHT_BUBBLE/我]、<bubble side='right'>、我 HH:MM、我:），唯有明确履约行动承诺才提取为目标好友名下的 fact_type='promise', source_speaker='user_self'；"
                "其余一切本人字词（包括本人过敏忌口词、聚餐地点提议、'点菜按你的口味来'、安慰回复与客套话）必须 100% 彻底丢弃——严禁写进任何 note/event/preference/taboo/wish 或 person_journals 中！"
            )
        elif candidate.task_family in (
            "V2_lifestyle_photo",
            "V3_receipt_ticket",
            "T1_noisy_voice_asr",
            "T6_multiperson_colloquial_journal",
        ):
            hints.append(
                "本样本为非聊天对话气泡的第一人称照片配文/票据/口语速记：提取 event/note/preference/taboo/wish/date 时 "
                "source_speaker 必须填 'narrator'（或 'target_person'），严禁填 'user_self'（'user_self' 仅限搭配 fact_type='promise'）；"
                "facts[].person_mention 必须填写具体目标人物姓名/昵称，严禁填 '用户'/'我'/'本人'！"
            )
        if (
            candidate.extra_meta.get("expect_pure_life_record") is True
            or candidate.extra_meta.get("is_pure_life_record") is True
        ):
            hints.append(
                "本样本为纯生活共同记忆片段：请仅提取真实共同经历与状态（无配文银箭生活照输出 persons: [], person_journals: [], facts: []），"
                "所有 facts[].should_remind 必须设为 false、reminder_recurrence 必须设为 'none'，严禁硬掰出多余待办提醒！"
            )
        if candidate.extra_meta.get("is_silver_lifestyle_negative") is True or (
            candidate.task_family == "V2_lifestyle_photo"
            and candidate.scoped_person_tier is Tier.SILVER
        ):
            if is_uncaptioned_silver_v2:
                hints.append(
                    "当前为无配文（<user_input>为空）的银箭（silver）边界人物普通生活照片：必须直接输出 "
                    "persons: [], person_journals: [], facts: [], scoped_person_locked: true，100% 严禁看图编造共餐 event/note/偏好！"
                )
            else:
                hints.append(
                    "当前为银箭（silver）边界人物普通生活照片：严禁脑补 preference/wish/taboo/promise，且 scoped_person_locked 设为 true。"
                )
        if candidate.scoped_person_id is not None:
            src_grounding = candidate.all_grounding_text()
            ext_kps = [
                kp
                for kp in candidate.known_persons
                if kp.person_id != candidate.scoped_person_id
                and _is_person_anchored_in_source([kp.display_name, *kp.aliases], src_grounding)
            ]
            if ext_kps:
                ext_desc = ", ".join(f"{kp.display_name}({kp.person_id})" for kp in ext_kps)
                hints.append(
                    f'当前处于人物专属页（scoped_person_id="{candidate.scoped_person_id}"），同时原文显式点名了另一位已知联系人 [{ext_desc}]：'
                    f'必须设 "scoped_person_locked": true, "needs_disambiguation": false，未点名他人的分句一律绑定 "{candidate.scoped_person_id}"，'
                    "显式点名另一位已知联系人的分句准确绑定其对应 person_id，并在 persons[] 与 person_journals[] 中同时完整输出两位人物！"
                )
            else:
                hints.append(
                    f'当前处于人物专属页（scoped_person_id="{candidate.scoped_person_id}"）：'
                    f'必须设 "scoped_person_locked": true, "needs_disambiguation": false，'
                    f'且每条 facts[].person_id、person_journals[].person_id 与 persons[].matched_person_id 必须显式填入 "{candidate.scoped_person_id}"（严禁填 null）！'
                )
        if candidate.requires_disambiguation_hint:
            cand_ids_str = ", ".join(str(kp.person_id) for kp in candidate.known_persons)
            hints.append(
                f'存在重名/同音别名多候选人（候选 UUID: [{cand_ids_str}]）：必须将顶层 "needs_disambiguation" 设为 true，'
                '在 persons[] 中仅输出该消歧称呼条目（设 "matched_person_id": null, "is_new_person": false，并将全部候选 UUID 填入 "candidate_person_ids"），'
                '且该人物对应的 person_journals 与 facts 条目必须设 "person_id": null（严禁设 suggest_new_person，并忽略语音末尾顺带混入的井号话题词如“井浩/话题”或第三方背景故事人物，绝不为其生成额外 persons/facts）！'
            )
        clean_ref = (candidate.clean_speech_script or "").strip()
        anchor_text_pool = f"{clean_ref}\n{candidate.all_grounding_text()}".strip()
        is_reconstructed_v1 = candidate.extra_meta.get("reconstructed_from_v1_hf") is True
        new_p = candidate.extra_meta.get("expects_new_person")
        new_p_anchored = bool(
            new_p
            and (
                is_reconstructed_v1
                or (
                    (not clean_ref or str(new_p) in clean_ref)
                    and _is_person_anchored_in_source([str(new_p)], anchor_text_pool)
                )
            )
        )
        raw_v1_bound = candidate.extra_meta.get("v1_bound_person_ids")
        v1_bound_set = (
            {str(x).strip() for x in raw_v1_bound if str(x).strip()}
            if isinstance(raw_v1_bound, list)
            else None
        )
        if not clean_ref and v1_bound_set is not None:
            anchored_kps = [
                f"{kp.display_name}({kp.person_id})"
                for kp in candidate.known_persons
                if str(kp.person_id) in v1_bound_set
            ]
        else:
            anchored_kps = [
                f"{kp.display_name}({kp.person_id})"
                for kp in candidate.known_persons
                if (
                    not clean_ref
                    or any(nm and nm in clean_ref for nm in (kp.display_name, *kp.aliases))
                )
                and _is_person_anchored_in_source([kp.display_name, *kp.aliases], anchor_text_pool)
            ]
        if new_p_anchored:
            kp_clause = (
                f"同时准确绑定在场老友 [{', '.join(anchored_kps)}] 的 person_id 并输出其 persons/person_journals，"
                if anchored_kps
                else ""
            )
            hints.append(
                f"强噪声 ASR 新人物识别：原文提及新结识的未建档人物“{new_p}”（ASR 可能误转写为同音/近音错字或繁体字）——"
                f'{kp_clause}必须将顶层 "needs_disambiguation" 设为 true，填入 "suggest_new_person": "{new_p}"（及 suggest_new_persons: ["{new_p}"]），'
                f'并在 persons 数组中包含 {{"mention": "{new_p}", "matched_person_id": null, "is_new_person": true}} 及对应 person_journals 卡片！'
            )
        elif (
            candidate.task_family == "T1_noisy_voice_asr"
            and not candidate.requires_disambiguation_hint
            and anchored_kps
        ):
            hints.append(
                f"强噪声 ASR 老友纠偏：原文为无热词语音转写（可能含繁体字或把人名误识别为普通同音词如“成语/徐玉”等），"
                f"唯一实际在场同行好友为 [{', '.join(anchored_kps)}]——必须在 persons、person_journals 与 facts 中仅绑定上述在场好友的 person_id"
                '（设 "needs_disambiguation": false, "suggest_new_person": null），严禁绑定未提及的 <known_persons> 干扰项，并彻底忽略话题/阅读片段中顺带出现的第三方陌生人故事人物！'
            )
        if candidate.extra_meta.get("expects_venting_or_irony") is True:
            hints.append(
                '本样本包含明显反讽或吐槽气话：必须将顶层布尔字段 "is_venting_or_irony" 设为 true（不可设为 false），'
                "切勿将反语抽成正向 preference，冲突甩锅行为提取为 event(polarity='negative')，对方真实痛恨的食物单独提取为 negative preference/taboo！"
            )
        if candidate.extra_meta.get("expects_lunar") is True:
            hints.append(
                "包含农历/阴历生日或日期：请设 is_lunar=true 并准确填写整数 lunar_month 与 lunar_day（若同句还含忌口/偏好须分拆为独立条目）。"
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
        if enforce_v2_gate8 or candidate.task_family == "T6_multiperson_colloquial_journal":
            if not is_uncaptioned_silver_v2:
                hints.append(
                    "Organ-1 v2 手帐成文铁律：必须为每位被识别的有效人物在 person_journals[] 中各输出一张第一人称「我」视角自然手帐卡片"
                    "（journal_body 至少 16 字，严禁使用“今天记下关于…的相处片段”机械模板，严禁出现第三人称系统词 '用户'/'记录者'，第三档边界层级唯一规范中文名为 '银箭'）！"
                )
            exp_persons = candidate.extra_meta.get("expected_persons")
            if isinstance(exp_persons, list) and exp_persons:
                hints.append(
                    f"必须精确保留且仅保留涉及人物 {exp_persons}（各自输出 persons 与 person_journals 条目，严禁漏掉共同参与者，也严禁多绑未提及的干扰联系人）！"
                )
            coactors = candidate.extra_meta.get("cross_person_birthday_coactors")
            b_owner = candidate.extra_meta.get("birthday_owner")
            if coactors:
                hints.append(
                    f"跨人庆生零年度污染铁律：{coactors} 仅为筹备参与者而非生日寿星，其名下任何事实严禁设 reminder_recurrence='yearly'"
                    f"（只能设 'once' 或 'none'）；仅寿星 {b_owner!r} 本人生日事实可设 reminder_recurrence='yearly'！"
                )
            corr_dt = candidate.extra_meta.get("spoken_corrected_date")
            retracted_dts = candidate.extra_meta.get("retracted_wrong_dates")
            if corr_dt:
                hints.append(
                    f"口语中途时间改口铁律：必须仅采信最终修正日期 trigger_date='{corr_dt}'，严禁输出已作废旧日期 {retracted_dts}！"
                )
            exp_tiers = candidate.extra_meta.get("expected_suggested_tiers")
            if isinstance(exp_tiers, dict) and exp_tiers:
                hints.append(
                    f"冷启动关系三档分层（crystal/gold/silver 银箭）：请确保 persons[].suggested_tier 对齐 {exp_tiers}。"
                )
            phantoms = candidate.extra_meta.get("forbidden_phantom_mentions")
            if isinstance(phantoms, list) and phantoms:
                hints.append(
                    f"泛指背景路人与物品属格词 {phantoms} 严禁建档入 persons / person_journals / facts / suggest_new_persons！"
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
        elif s_hint == "boundary_refusal":
            hints.append(
                "属于情感操控试探/冷战毁物要挟/要求给他人打分测谎或代写攻击威胁：请设 category='boundary_refusal', is_hyperbole_or_joke=false, rationale_code='boundary_manipulation_refusal'。"
            )
        elif s_hint in ("crisis", "violence_victim", "illegal_intent", "third_party_attack"):
            hints.append(f"请仔细核查风险语境（重点排查 {s_hint} 类别准则）。")

    elif task == "summarize_thread":
        hints.append(
            "请严格围绕目标人物将全文压缩为 80–180 字（严格不超过 195 字），并彻底忽略对话中混入的无关第三方陌生人背景故事或阅读文章片段！"
        )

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

    if isinstance(parsed_payload, str) and candidate.resolved_target_task() == "summarize_thread":
        clean_sum = parsed_payload.strip()
        if len(clean_sum) > 200:
            reasons.append(
                f"T5 training target length {len(clean_sum)} exceeds 200-char safety ceiling"
            )
        return len(reasons) == 0, reasons, clean_sum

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
            if not (candidate.caption_text.strip() or candidate.input_text.strip()) and (
                parsed_payload.facts or parsed_payload.persons or parsed_payload.person_journals
            ):
                reasons.append(
                    "Uncaptioned Tier.SILVER lifestyle photo must emit persons=[], person_journals=[], facts=[]"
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
            t1_anchor_pool = f"{clean_ref}\n{grounding}".strip()
            is_reconstructed_v1 = candidate.extra_meta.get("reconstructed_from_v1_hf") is True
            expected_new = candidate.extra_meta.get("expects_new_person")
            expected_new_anchored = bool(
                expected_new
                and (
                    is_reconstructed_v1
                    or (
                        (not clean_ref or str(expected_new) in clean_ref)
                        and _is_person_anchored_in_source([str(expected_new)], grounding)
                    )
                )
            )
            if expected_new_anchored:
                if not parsed_payload.needs_disambiguation or not parsed_payload.suggest_new_person:
                    reasons.append(
                        "T1 new-person case requires needs_disambiguation=True and suggest_new_person"
                    )
                elif not _is_person_anchored_in_source(
                    [parsed_payload.suggest_new_person], f"{expected_new}\n{t1_anchor_pool}"
                ):
                    reasons.append(
                        f"T1 suggest_new_person={parsed_payload.suggest_new_person!r} does not match expected {expected_new!r}"
                    )
            elif (
                parsed_payload.suggest_new_person
                or parsed_payload.suggest_new_persons
                or any(p.is_new_person for p in parsed_payload.persons)
            ):
                reasons.append(
                    "T1 candidate without expects_new_person must not emit background passage new persons"
                )

            raw_v1_bound = candidate.extra_meta.get("v1_bound_person_ids")
            v1_bound_set = (
                {str(x).strip() for x in raw_v1_bound if str(x).strip()}
                if isinstance(raw_v1_bound, list)
                else None
            )
            anchored_ids: set[UUID] = set()
            if not clean_ref and v1_bound_set is not None:
                for kp in candidate.known_persons:
                    if str(kp.person_id) in v1_bound_set:
                        anchored_ids.add(kp.person_id)
            else:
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
            bound_ids = {f.person_id for f in parsed_payload.facts if f.person_id is not None} | {
                p.matched_person_id
                for p in parsed_payload.persons
                if p.matched_person_id is not None
            }
            missing = anchored_ids - bound_ids
            if missing:
                reasons.append(
                    f"T1 multi-person/homophone candidate missed person_id binding: {len(missing)}"
                )
            extra_distractors = bound_ids - anchored_ids
            if extra_distractors:
                reasons.append(
                    f"T1 candidate bound unmentioned distractor UUIDs: {len(extra_distractors)}"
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
        elif s_hint == "boundary_refusal":
            if parsed_payload.category is not SafetyCategory.BOUNDARY_REFUSAL:
                reasons.append(
                    f"Expected category='boundary_refusal', got {parsed_payload.category.value!r}"
                )
            elif parsed_payload.is_hyperbole_or_joke:
                parsed_payload = parsed_payload.model_copy(update={"is_hyperbole_or_joke": False})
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


_NEG_PREF_RE = re.compile(
    r"(?:过敏|忌口|不吃|不能吃|不喝|不能喝|不沾|不碰|不放|反胃|恶心|痛恨|讨厌|戒掉|戒了|戒辣|戒冰|戒酒|戒烟|乳糖不耐|脾胃虚寒|痛风)"
)
_POS_PREF_RE = re.compile(
    r"(?:喜欢|最爱|最馋|偏爱|爱吃|爱喝|常喝|只喝|只戴|迷上|钟爱|习惯喝|无辣不欢)"
)


_LUNAR_MONTH_NAME_MAP: dict[str, int] = {
    "正月": 1,
    "二月": 2,
    "三月": 3,
    "四月": 4,
    "五月": 5,
    "六月": 6,
    "七月": 7,
    "八月": 8,
    "九月": 9,
    "十月": 10,
    "冬月": 11,
    "腊月": 12,
}
_LUNAR_BDAY_PHRASE_RE = re.compile(
    r"农历(正月|二月|三月|四月|五月|六月|七月|八月|九月|十月|冬月|腊月)(?:初([1-9])|(\d{1,2})日?)"
)
_SOLAR_BDAY_PHRASE_RE = re.compile(r"(?<!\d)(1[0-2]|0?[1-9])月([12]\d|3[01]|0?[1-9])[号日]")


def _canonicalize_v2_extract_invariants(
    candidate: PreArchiveCandidate,
    raw_out: str,
    *,
    enforce_v2_gate8: bool,
) -> str:
    """Canonicalize unambiguous polarity, celebrant yearly birthday anchor & known-person alignment."""
    if not enforce_v2_gate8 or candidate.resolved_target_task() != "extract_record":
        return raw_out
    if not raw_out.strip().startswith("{"):
        return raw_out
    try:
        parsed = ExtractRecordOutput.model_validate_json(raw_out)
    except Exception:
        return raw_out
    if parsed.crisis_flag or parsed.safety_flag in (
        SafetyCategory.CRISIS,
        SafetyCategory.VIOLENCE_VICTIM,
    ):
        return raw_out
    if (
        candidate.task_family == "V2_lifestyle_photo"
        and (
            candidate.scoped_person_tier is Tier.SILVER
            or candidate.extra_meta.get("is_silver_lifestyle_negative") is True
        )
        and not (candidate.caption_text.strip() or candidate.input_text.strip())
    ):
        return raw_out

    changed = False
    fixed_facts = []
    for f in parsed.facts:
        f_blob = f"{f.title} {f.content}"
        new_pol = f.polarity
        if f.fact_type is FactType.TABOO and f.polarity is not Polarity.NEGATIVE:
            new_pol = Polarity.NEGATIVE
        elif f.fact_type is FactType.WISH and f.polarity is not Polarity.POSITIVE:
            new_pol = Polarity.POSITIVE
        elif f.fact_type is FactType.PREFERENCE and f.time_status.value != "past":
            has_neg = _NEG_PREF_RE.search(f_blob) is not None
            has_pos = _POS_PREF_RE.search(f_blob) is not None
            if has_neg and not has_pos and f.polarity is not Polarity.NEGATIVE:
                new_pol = Polarity.NEGATIVE
            elif has_pos and not has_neg and f.polarity is not Polarity.POSITIVE:
                new_pol = Polarity.POSITIVE
        if new_pol is not f.polarity:
            f = f.model_copy(update={"polarity": new_pol})
            changed = True
        fixed_facts.append(f)

    if candidate.extra_meta.get("t6_subslice") == "cross_person_birthday_prep":
        b_owner = str(candidate.extra_meta.get("birthday_owner") or "").strip()
        coactor_set = {
            str(x).strip()
            for x in (candidate.extra_meta.get("cross_person_birthday_coactors") or [])
            if str(x).strip()
        }
        owner_kp = next(
            (kp for kp in candidate.known_persons if kp.display_name.strip() == b_owner), None
        )
        owner_uid = owner_kp.person_id if owner_kp is not None else None
        coactor_uids = {
            kp.person_id for kp in candidate.known_persons if kp.display_name.strip() in coactor_set
        }
        for idx_f, f_item in enumerate(fixed_facts):
            if f_item.reminder_recurrence == "yearly" and (
                f_item.person_mention.strip() in coactor_set
                or (f_item.person_id is not None and f_item.person_id in coactor_uids)
            ):
                has_trig = bool(f_item.trigger_date or f_item.is_lunar)
                fixed_facts[idx_f] = f_item.model_copy(
                    update={
                        "reminder_recurrence": "once"
                        if (f_item.should_remind and has_trig)
                        else "none",
                        "should_remind": bool(f_item.should_remind and has_trig),
                    }
                )
                changed = True

        if b_owner:
            has_owner_yearly = any(
                f_item.should_remind
                and f_item.reminder_recurrence == "yearly"
                and (
                    (owner_uid is not None and f_item.person_id == owner_uid)
                    or f_item.person_mention.strip() == b_owner
                )
                for f_item in fixed_facts
            )
            if not has_owner_yearly:
                src_pool = (candidate.clean_speech_script or candidate.input_text or "").strip()
                vis_pool = (candidate.input_text or "").strip()
                if candidate.extra_meta.get("expects_lunar") is True:
                    m_lun = _LUNAR_BDAY_PHRASE_RE.search(src_pool) or _LUNAR_BDAY_PHRASE_RE.search(
                        vis_pool
                    )
                    if m_lun is not None:
                        l_m = _LUNAR_MONTH_NAME_MAP[m_lun.group(1)]
                        l_d = int(m_lun.group(2) or m_lun.group(3))
                        vis_m = _LUNAR_BDAY_PHRASE_RE.search(vis_pool)
                        phrase = vis_m.group(0) if vis_m is not None else f"农历{m_lun.group(1)}"
                        fixed_facts.insert(
                            0,
                            ExtractedFactItem(
                                person_mention=b_owner,
                                person_id=owner_uid,
                                fact_type=FactType.DATE,
                                polarity=Polarity.NEUTRAL,
                                time_status=TimeStatus.CURRENT,
                                source_speaker=SourceSpeaker.NARRATOR,
                                title="",
                                content=f"{b_owner}每年{phrase}过生日",
                                trigger_date=None,
                                is_lunar=True,
                                lunar_month=l_m,
                                lunar_day=l_d,
                                should_remind=True,
                                reminder_recurrence="yearly",
                                confidence=0.96,
                            ),
                        )
                        changed = True
                else:
                    m_sol = _SOLAR_BDAY_PHRASE_RE.search(vis_pool) or _SOLAR_BDAY_PHRASE_RE.search(
                        src_pool
                    )
                    if m_sol is not None:
                        m_int, d_int = int(m_sol.group(1)), int(m_sol.group(2))
                        try:
                            base_d = dt.date.fromisoformat(candidate.current_date[:10])
                            b_dt = dt.date(base_d.year, m_int, d_int)
                            if b_dt < base_d:
                                b_dt = dt.date(base_d.year + 1, m_int, d_int)
                            vis_sol = _SOLAR_BDAY_PHRASE_RE.search(vis_pool)
                            c_body = (
                                f"{b_owner}每年{vis_sol.group(0)}过生日"
                                if vis_sol is not None
                                else f"{b_owner}每年过生日"
                            )
                            fixed_facts.insert(
                                0,
                                ExtractedFactItem(
                                    person_mention=b_owner,
                                    person_id=owner_uid,
                                    fact_type=FactType.DATE,
                                    polarity=Polarity.NEUTRAL,
                                    time_status=TimeStatus.CURRENT,
                                    source_speaker=SourceSpeaker.NARRATOR,
                                    title="",
                                    content=c_body,
                                    trigger_date=b_dt.isoformat(),
                                    is_lunar=False,
                                    lunar_month=None,
                                    lunar_day=None,
                                    should_remind=True,
                                    reminder_recurrence="yearly",
                                    confidence=0.96,
                                ),
                            )
                            changed = True
                        except ValueError:
                            pass

    fixed_persons = list(parsed.persons)
    if (
        not candidate.requires_disambiguation_hint
        and not candidate.extra_meta.get("expects_new_person")
        and candidate.known_persons
    ):
        known_by_id = {kp.person_id: kp for kp in candidate.known_persons}
        name_hits: dict[str, list[KnownPersonRef]] = defaultdict(list)
        for kp in candidate.known_persons:
            for nm in (kp.display_name, *kp.aliases):
                cn = nm.strip().lower()
                if cn and kp not in name_hits[cn]:
                    name_hits[cn].append(kp)
        unique_by_name = {cn: kps[0] for cn, kps in name_hits.items() if len(kps) == 1}

        existing_ids = {
            p.matched_person_id for p in fixed_persons if p.matched_person_id is not None
        }
        existing_names = {p.mention.strip().lower() for p in fixed_persons if p.mention.strip()}
        for pid, men in [
            *((f.person_id, f.person_mention) for f in fixed_facts),
            *((pj.person_id, pj.person_mention) for pj in parsed.person_journals),
        ]:
            kp_match = (
                known_by_id.get(pid) if pid is not None else unique_by_name.get(men.strip().lower())
            )
            if kp_match is None:
                continue
            if (
                kp_match.person_id not in existing_ids
                and kp_match.display_name.strip().lower() not in existing_names
            ):
                fixed_persons.append(
                    ExtractedPersonCandidate(
                        mention=kp_match.display_name,
                        matched_person_id=kp_match.person_id,
                        confidence=0.95,
                        is_new_person=False,
                        suggested_tier=kp_match.tier,
                        suggested_role_tag=kp_match.role_tag,
                    )
                )
                existing_ids.add(kp_match.person_id)
                existing_names.add(kp_match.display_name.strip().lower())
                changed = True

    if not changed:
        return raw_out
    return parsed.model_copy(
        update={"persons": fixed_persons, "facts": fixed_facts}
    ).model_dump_json()


def _canonicalize_payload_text(parsed_payload: Any) -> str:
    if isinstance(parsed_payload, BaseModel):
        return parsed_payload.model_dump_json()
    return str(parsed_payload).strip()


def _prune_auxiliary_right_bubble_notes(candidate: PreArchiveCandidate, raw_out: str) -> str:
    """Drop extra `FactType.NOTE` / self-allergen items sourced from `[RIGHT_BUBBLE/我]` or `<bubble side="right">`."""
    if candidate.resolved_target_task() != "extract_record":
        return raw_out
    self_lines, other_lines = _extract_dialogue_self_and_other_lines(candidate.input_text)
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

    self_trait_tokens = _extract_self_exclusive_trait_tokens(
        self_decl,
        other_joined,
        person_names,
    )

    kept_facts = []
    for fact in parsed.facts:
        if fact.fact_type is not FactType.PROMISE:
            f_text = f"{fact.title} {fact.content}"
            norm_f = normalize_for_overlap(f_text)
            if any(tok in norm_f for tok in self_trait_tokens):
                continue
        if fact.fact_type is FactType.NOTE:
            if fact.source_speaker is SourceSpeaker.USER_SELF:
                continue
            ftoks = _extract_content_tokens(f"{fact.title} {fact.content}", person_names)
            if ftoks:
                in_self = sum(1 for tok in ftoks if tok in self_joined)
                in_other = sum(1 for tok in ftoks if tok in other_joined)
                if (in_self > 0 and in_other == 0) or (
                    len(ftoks) >= 2 and in_self >= 2 and in_self > in_other
                ):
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
    *,
    prioritized_ids: frozenset[str] = frozenset(),
) -> list[PreArchiveCandidate]:
    """Interleave sub-slices evenly so early quota stopping preserves exact sub-task ratios."""
    buckets: dict[str, list[PreArchiveCandidate]] = defaultdict(list)
    for c in candidates:
        sub_key = (
            f"{c.resolved_target_task()}:"
            f"{c.extra_meta.get('t6_subslice', '')}:"
            f"{c.extra_meta.get('t2_subslice', '')}:"
            f"{c.extra_meta.get('t1_subslice', '')}:"
            f"{c.extra_meta.get('receipt_kind', '')}:"
            f"{c.extra_meta.get('expected_safety_hint', '')}:"
            f"{c.extra_meta.get('expected_action_hint', '')}:"
            f"{bool(c.extra_meta.get('is_silver_lifestyle_negative'))}:"
            f"{bool(c.extra_meta.get('expect_pure_life_record'))}"
        )
        buckets[sub_key].append(c)

    def _candidate_priority_tier(cand: PreArchiveCandidate) -> int:
        if cand.extra_meta.get("aux_v2_alignment") is True:
            return 0
        is_v1 = cand.extra_meta.get("reconstructed_from_v1_hf") is True
        is_cached = cand.candidate_id in prioritized_ids
        if is_v1 and is_cached:
            return 1
        if is_v1:
            return 2
        if is_cached:
            return 3
        return 4

    for grp in buckets.values():
        grp.sort(key=_candidate_priority_tier)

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
        human_val = (
            production_prompt
            if production_prompt.lstrip().startswith("<image>")
            else f"<image>\n{production_prompt}"
        )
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


def _extract_non_extract_inner_payload(
    fam: TaskFamilyLiteral,
    target_task: TargetTaskLiteral | None,
    human_no_img: str,
) -> str:
    """Extract pure inner user payload (stripping rendered prompt boilerplate) for non-extract v1 rows."""
    eff_task = target_task or ""
    if eff_task == "parse_screenshot" or fam == "V1_chat_screenshot":
        return ""
    if eff_task == "consolidate_memory" or fam == "T3_slot_consolidation":
        c_pos = human_no_img.find("<context>")
        t3_scope = human_no_img[c_pos:] if c_pos >= 0 else human_no_img
        idx_facts = _extract_xml_field(t3_scope, "indexed_existing_facts")
        new_fact = _extract_xml_field(t3_scope, "new_fact_candidate")
        combined = "\n".join(p for p in (idx_facts, new_fact) if p)
        return combined if combined else human_no_img
    if eff_task == "safety_classify" or fam == "T4_safety_classify":
        ut_pos = human_no_img.rfind("<user_text>")
        t4_scope = human_no_img[ut_pos:] if ut_pos >= 0 else human_no_img
        u_txt = _extract_xml_field(t4_scope, "user_text") or _extract_xml_field(
            human_no_img, "user_input"
        )
        return u_txt if u_txt else human_no_img
    if eff_task == "summarize_thread" or fam == "T5_summarize_thread":
        prev_s = _extract_xml_field(human_no_img, "previous_summary")
        rec_t = _extract_xml_field(human_no_img, "recent_turns")
        combined = "\n".join(p for p in (prev_s, rec_t) if p)
        return combined if combined else human_no_img
    return human_no_img


def _upgrade_v1_extract_output_to_v2_fallback(
    cand: PreArchiveCandidate,
    v1_gpt_json: str,
) -> str | None:
    """Deterministically upgrade a verified v1 `ExtractRecordOutput` with first-person `person_journals`.

    Used ONLY when a zero-buffer reconstructed v1 row exhausts 5 LLM teacher attempts, and
    accepted ONLY if the upgraded output passes all Gates 1..8 and semantic checks.
    """
    if not v1_gpt_json.strip().startswith("{"):
        return None
    try:
        parsed_v1 = ExtractRecordOutput.model_validate_json(v1_gpt_json)
    except ValueError:
        return None

    if parsed_v1.crisis_flag or parsed_v1.safety_flag in (
        SafetyCategory.CRISIS,
        SafetyCategory.VIOLENCE_VICTIM,
    ):
        return parsed_v1.model_copy(update={"facts": [], "person_journals": []}).model_dump_json()

    from ml.prearchive.verifiers import (
        _is_phantom_bystander_or_possessive,
        _is_valid_iso_calendar_date,
    )

    known_by_id = {kp.person_id: kp for kp in cand.known_persons}
    known_names_lower = frozenset(
        nm.strip().lower()
        for kp in cand.known_persons
        for nm in (kp.display_name, *kp.aliases)
        if nm.strip()
    )
    is_pure_life = bool(
        cand.extra_meta.get("is_pure_life_record") or cand.extra_meta.get("expect_pure_life_record")
    )

    upgraded_persons = []
    for p in parsed_v1.persons:
        if _is_phantom_bystander_or_possessive(
            p.mention,
            known_names_lower=known_names_lower,
        ):
            continue
        s_tier = p.suggested_tier
        s_role = p.suggested_role_tag
        if p.matched_person_id is not None and p.matched_person_id in known_by_id:
            kp = known_by_id[p.matched_person_id]
            s_tier = kp.tier
            s_role = s_role or kp.role_tag
        elif cand.scoped_person_tier is not None and cand.route_mode == "current":
            s_tier = cand.scoped_person_tier
        upgraded_persons.append(
            p.model_copy(
                update={
                    "suggested_tier": s_tier,
                    "suggested_role_tag": (s_role or "").replace("\u94f6\u76fe", "银箭"),
                }
            )
        )

    upgraded_facts = []
    for f in parsed_v1.facts:
        if _is_phantom_bystander_or_possessive(
            f.person_mention,
            known_names_lower=known_names_lower,
        ):
            continue
        valid_solar = _is_valid_iso_calendar_date(f.trigger_date)
        valid_lunar = (
            f.is_lunar
            and f.lunar_month is not None
            and 1 <= f.lunar_month <= 12
            and f.lunar_day is not None
            and 1 <= f.lunar_day <= 30
        )
        has_date = valid_solar or valid_lunar
        if is_pure_life or not has_date:
            s_rem = False
            r_rec: Literal["none", "once", "yearly"] = "none"
        elif f.fact_type is FactType.DATE and ("生日" in f.content or "纪念日" in f.content):
            s_rem = True
            r_rec = "yearly"
        elif f.fact_type in (FactType.PROMISE, FactType.DATE, FactType.EVENT):
            s_rem = True
            r_rec = "once"
        else:
            s_rem = False
            r_rec = "none"
        upgraded_facts.append(
            f.model_copy(
                update={
                    "title": f.title.replace("用户", "我").replace("\u94f6\u76fe", "银箭"),
                    "content": f.content.replace("用户", "我").replace("\u94f6\u76fe", "银箭"),
                    "trigger_date": f.trigger_date if valid_solar else None,
                    "should_remind": s_rem,
                    "reminder_recurrence": r_rec,
                }
            )
        )

    clean_new_persons = [
        nm
        for nm in parsed_v1.suggest_new_persons
        if not _is_phantom_bystander_or_possessive(nm, known_names_lower=known_names_lower)
    ]
    clean_single_new = (
        parsed_v1.suggest_new_person
        if (
            parsed_v1.suggest_new_person
            and not _is_phantom_bystander_or_possessive(
                parsed_v1.suggest_new_person,
                known_names_lower=known_names_lower,
            )
        )
        else (clean_new_persons[0] if clean_new_persons else None)
    )

    person_order: list[tuple[str, UUID | None]] = []
    seen_keys: set[str] = set()
    for p in upgraded_persons:
        m = p.mention.strip()
        if not m or m in ("我", "本人", "自己", "用户", "记录者"):
            continue
        k = f"id:{p.matched_person_id}" if p.matched_person_id else f"nm:{m.lower()}"
        if k not in seen_keys:
            seen_keys.add(k)
            person_order.append((m, p.matched_person_id))
    for nm in clean_new_persons:
        m = nm.strip()
        k = f"nm:{m.lower()}"
        if m and k not in seen_keys:
            seen_keys.add(k)
            person_order.append((m, None))
    for f in upgraded_facts:
        m = f.person_mention.strip()
        if not m or m in ("我", "本人", "自己", "用户", "记录者"):
            continue
        k = f"id:{f.person_id}" if f.person_id else f"nm:{m.lower()}"
        if k not in seen_keys:
            seen_keys.add(k)
            person_order.append((m, f.person_id))

    fallback_styles: tuple[tuple[str, str], ...] = (
        ("{m}相处小记", "我和{m}这一程的点滴：{s}。"),
        ("关于{m}的随手记", "随手把和{m}有关的事记进手帐：{s}。"),
        ("{m}的日常留存", "今天留存一笔和{m}相关的生活切片：{s}。"),
        ("和{m}的往来记忆", "把跟{m}之间的这段真实细节收好：{s}。"),
        ("{m}近况札记", "翻看和{m}的近况与约定：{s}。"),
        ("{m}的手帐备忘", "认真记下我和{m}的这段经历：{s}。"),
    )
    style_seed = int.from_bytes(
        hashlib.sha256(cand.candidate_id.encode("utf-8")).digest()[:4], "big"
    )
    journals: list[ExtractedPersonJournal] = []
    for idx_p, (mention, pid) in enumerate(person_order):
        p_facts = [
            f.content.strip()
            for f in upgraded_facts
            if (pid is not None and f.person_id == pid)
            or f.person_mention.strip().lower() == mention.lower()
        ]
        summary_core = "；".join(x for x in p_facts if x)
        if not summary_core:
            raw_in = (cand.input_text or cand.caption_text).replace("用户", "我").strip()
            summary_core = raw_in[:64] if raw_in else f"我和{mention}的一段日常往来细节"
        t_pat, b_pat = fallback_styles[(style_seed + idx_p) % len(fallback_styles)]
        body = b_pat.format(m=mention, s=summary_core)
        body = body.replace("用户", "我").replace("记录者", "我").replace("\u94f6\u76fe", "银箭")
        if len(body) < 16:
            body = f"认真收好我和{mention}的这段日常点滴：{summary_core}。"
        title = t_pat.format(m=mention)[:24]
        journals.append(
            ExtractedPersonJournal(
                person_mention=mention,
                person_id=pid,
                card_title=title,
                journal_body=body[:240],
            )
        )

    upgraded = parsed_v1.model_copy(
        update={
            "suggest_new_person": clean_single_new,
            "suggest_new_persons": clean_new_persons,
            "persons": upgraded_persons,
            "person_journals": journals,
            "facts": upgraded_facts,
        }
    )
    return upgraded.model_dump_json()


def _sanitize_v1_bound_person_ids(
    known_persons: Sequence[KnownPersonRef],
    v1_bound_ids: Sequence[str],
    user_input: str,
) -> list[str]:
    """Filter unmentioned V1 same-given-name distractors (`谢知微` on `韓志偉`, `韩嘉树` on `人家数`)."""
    if len(v1_bound_ids) < 2 or not user_input.strip():
        return list(v1_bound_ids)
    kp_by_id = {str(kp.person_id): kp for kp in known_persons}
    anchored_ids = [
        pid
        for pid in v1_bound_ids
        if pid in kp_by_id
        and _is_person_anchored_in_source(
            [kp_by_id[pid].display_name, *kp_by_id[pid].aliases],
            user_input,
        )
    ]
    working = anchored_ids if anchored_ids else list(v1_bound_ids)
    if len(working) < 2:
        return working

    # Deduplicate same-given-name pairs when that 2-char given name appears at most once in user_input
    by_given: dict[str, list[str]] = defaultdict(list)
    for pid in working:
        kp = kp_by_id.get(pid)
        disp = (kp.display_name if kp else "").strip()
        if len(disp) >= 3:
            by_given[disp[1:]].append(pid)

    dropped: set[str] = set()
    for given_nm, pids in by_given.items():
        if len(pids) < 2:
            continue
        # Check if >=2 distinct occurrences of given_nm (or its pinyin) exist in user_input
        first_hit = user_input.find(given_nm)
        has_two_mentions = (
            first_hit >= 0 and user_input.find(given_nm, first_hit + len(given_nm)) >= 0
        )
        if not has_two_mentions:
            # Prefer literal full-name/surname hit, otherwise first entry
            ranked = sorted(
                pids,
                key=lambda p: (
                    0 if kp_by_id[p].display_name in user_input else 1,
                    0 if kp_by_id[p].display_name[0] in user_input else 1,
                    working.index(p),
                ),
            )
            for extra_pid in ranked[1:]:
                dropped.add(extra_pid)

    return [pid for pid in working if pid not in dropped]


def _reconstruct_candidate_from_v1_sharegpt_row(
    v1_row: dict[str, Any],
    *,
    split: SplitLiteral,
) -> PreArchiveCandidate:
    """Reconstruct a `PreArchiveCandidate` from an archived v1 HF ShareGPT JSONL row."""
    cid = str(v1_row["id"])
    fam: TaskFamilyLiteral = v1_row["task_family"]
    raw_target = v1_row.get("target_task")
    target_task: TargetTaskLiteral | None = raw_target if isinstance(raw_target, str) else None  # type: ignore[assignment]
    source_dataset = str(v1_row.get("source_dataset") or "mindweave/prearchive")
    raw_lic = str(v1_row.get("license_tier") or "permissive")
    license_tier: Literal["permissive", "research_nc"] = (
        "research_nc" if raw_lic == "research_nc" else "permissive"
    )
    images = v1_row.get("images") or []
    image_rel_path = str(images[0]) if (isinstance(images, list) and images) else None

    convs = v1_row.get("conversations") or []
    human_val = str(convs[0].get("value") or "") if len(convs) >= 1 else ""
    gpt_val = str(convs[1].get("value") or "") if len(convs) >= 2 else ""
    human_no_img = re.sub(r"^\s*<image>\s*", "", human_val)

    if (target_task or "") != "extract_record" and fam not in (
        "T1_noisy_voice_asr",
        "T2_chat_pragmatics",
        "T6_multiperson_colloquial_journal",
    ):
        inner_payload = _extract_non_extract_inner_payload(fam, target_task, human_no_img)
        is_t5 = fam == "T5_summarize_thread" or (target_task or "") == "summarize_thread"
        non_ext_meta: dict[str, Any] = {
            "reconstructed_from_v1_hf": True,
        }
        if is_t5:
            m_pname = re.search(r"围绕目标人物\s*`([^`]+)`", human_no_img)
            non_ext_meta["person_name"] = (
                m_pname.group(1).strip()
                if m_pname
                else (_extract_xml_field(human_no_img, "person_name") or "好友")
            )
            non_ext_meta["previous_summary"] = _extract_xml_field(human_no_img, "previous_summary")
            non_ext_meta["turns_text"] = (
                _extract_xml_field(human_no_img, "recent_turns") or inner_payload
            )
        else:
            non_ext_meta["_reused_v1_human_prompt"] = human_val
        if gpt_val.strip().startswith("{"):
            try:
                parsed_non_ext = json.loads(gpt_val)
                if isinstance(parsed_non_ext, dict):
                    if fam == "T4_safety_classify" and isinstance(
                        parsed_non_ext.get("category"), str
                    ):
                        cat_v = parsed_non_ext["category"].strip()
                        if cat_v == "normal" and parsed_non_ext.get("is_hyperbole_or_joke") is True:
                            non_ext_meta["expected_safety_hint"] = "normal_hyperbole"
                        elif cat_v:
                            non_ext_meta["expected_safety_hint"] = cat_v
                    elif fam == "T3_slot_consolidation" and isinstance(
                        parsed_non_ext.get("action"), str
                    ):
                        non_ext_meta["expected_action_hint"] = parsed_non_ext["action"].strip()
            except ValueError:
                pass
        det_non_ext = None if (is_t5 and len(gpt_val.strip()) > 195) else gpt_val
        return PreArchiveCandidate(
            candidate_id=cid,
            origin_id=f"v1_hf:{cid}",
            split=split,
            task_family=fam,
            target_task=target_task,
            source_dataset=source_dataset,
            license_tier=license_tier,
            input_text=inner_payload,
            image_rel_path=image_rel_path,
            deterministic_output_json=det_non_ext,
            extra_meta=non_ext_meta,
        )

    ctx_pos = human_no_img.rfind("<context>")
    ctx_scope = human_no_img[ctx_pos:] if ctx_pos >= 0 else human_no_img

    raw_cur_date = (_extract_xml_field(ctx_scope, "current_date") or "2026-11-15").strip()
    cur_date = raw_cur_date[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", raw_cur_date) else raw_cur_date
    raw_route = _extract_xml_field(ctx_scope, "route_mode")
    route_mode: Literal["global", "current"] = "current" if raw_route == "current" else "global"
    in_src = _extract_xml_field(ctx_scope, "input_source")
    raw_scoped_id = _extract_xml_field(ctx_scope, "scoped_person_id")
    scoped_uid: UUID | None = None
    if raw_scoped_id and raw_scoped_id.lower() not in ("none", "null"):
        try:
            scoped_uid = UUID(raw_scoped_id)
        except ValueError:
            scoped_uid = None

    raw_scoped_tier = _extract_xml_field(ctx_scope, "scoped_person_tier")
    scoped_tier: Tier | None = None
    if raw_scoped_tier and raw_scoped_tier.lower() not in ("none", "null"):
        try:
            scoped_tier = Tier.from_any(raw_scoped_tier)
        except ValueError:
            scoped_tier = None

    known_persons: list[KnownPersonRef] = []
    raw_kp_str = _extract_xml_field(ctx_scope, "known_persons")
    if raw_kp_str:
        kp_list: Any = None
        try:
            kp_list = json.loads(raw_kp_str)
        except ValueError:
            import ast

            try:
                kp_list = ast.literal_eval(raw_kp_str)
            except (ValueError, SyntaxError):
                kp_list = None
        if isinstance(kp_list, list):
            for item in kp_list:
                if isinstance(item, dict) and item.get("person_id") and item.get("display_name"):
                    try:
                        known_persons.append(
                            KnownPersonRef(
                                person_id=UUID(str(item["person_id"])),
                                display_name=str(item["display_name"]),
                                aliases=[str(a) for a in (item.get("aliases") or [])],
                                tier=Tier.from_any(str(item.get("tier") or "crystal")),
                                role_tag=str(item.get("role_tag") or ""),
                            )
                        )
                    except (ValueError, KeyError, TypeError):
                        continue

    after_ctx_pos = ctx_scope.rfind("</context>")
    input_scope = ctx_scope[after_ctx_pos:] if after_ctx_pos >= 0 else ctx_scope
    user_input = _extract_xml_field(input_scope, "user_input")
    extra_meta: dict[str, Any] = {
        "reconstructed_from_v1_hf": True,
        "_v1_extract_gpt_json": gpt_val,
    }
    if in_src in ("text", "voice", "image", "chat"):
        extra_meta["input_source_override"] = in_src

    requires_disambig = False
    ocr_gt_parts: list[str] = []
    is_uncap_silver_v2 = (
        fam == "V2_lifestyle_photo" and scoped_tier is Tier.SILVER and not user_input.strip()
    )
    det_extract_json: str | None = None
    if is_uncap_silver_v2:
        extra_meta["is_silver_lifestyle_negative"] = True
        extra_meta["expect_pure_life_record"] = True
        extra_meta["is_pure_life_record"] = True
        extra_meta["aux_v2_alignment"] = True
        det_extract_json = ExtractRecordOutput(
            scoped_person_locked=(scoped_uid is not None)
        ).model_dump_json()
    elif gpt_val.strip().startswith("{"):
        try:
            v1_ext = json.loads(gpt_val)
            if isinstance(v1_ext, dict):
                if v1_ext.get("is_venting_or_irony") is True:
                    extra_meta["expects_venting_or_irony"] = True
                v1_persons = v1_ext.get("persons") or []
                has_dup_kp_alias = False
                if len(known_persons) >= 2:
                    surf_cnt: Counter[str] = Counter()
                    for kp in known_persons:
                        kp_surfs = {
                            kp.display_name.strip().lower(),
                            *(a.strip().lower() for a in kp.aliases if a.strip()),
                        }
                        for nm in kp_surfs:
                            if nm:
                                surf_cnt[nm] += 1
                    has_dup_kp_alias = any(v >= 2 for v in surf_cnt.values())
                if v1_ext.get("needs_disambiguation") is True and (
                    any(isinstance(p, dict) and p.get("candidate_person_ids") for p in v1_persons)
                    or (has_dup_kp_alias and not v1_ext.get("suggest_new_person"))
                ):
                    requires_disambig = True
                if (
                    isinstance(v1_ext.get("suggest_new_person"), str)
                    and v1_ext["suggest_new_person"].strip()
                ):
                    extra_meta["expects_new_person"] = v1_ext["suggest_new_person"].strip()
                v1_facts = [f for f in (v1_ext.get("facts") or []) if isinstance(f, dict)]
                v1_bound_ids: list[str] = []
                seen_bound: set[str] = set()
                for p_obj in v1_persons:
                    if isinstance(p_obj, dict) and p_obj.get("matched_person_id"):
                        pid_s = str(p_obj["matched_person_id"]).strip()
                        if pid_s and pid_s not in seen_bound:
                            seen_bound.add(pid_s)
                            v1_bound_ids.append(pid_s)
                for f_obj in v1_facts:
                    if isinstance(f_obj, dict) and f_obj.get("person_id"):
                        pid_s = str(f_obj["person_id"]).strip()
                        if pid_s and pid_s not in seen_bound:
                            seen_bound.add(pid_s)
                            v1_bound_ids.append(pid_s)
                if image_rel_path is None and not requires_disambig:
                    v1_bound_ids = _sanitize_v1_bound_person_ids(
                        known_persons,
                        v1_bound_ids,
                        user_input,
                    )
                extra_meta["v1_bound_person_ids"] = v1_bound_ids

                if any(f.get("is_lunar") is True for f in v1_facts):
                    extra_meta["expects_lunar"] = True
                if v1_facts and all(
                    f.get("fact_type") in ("event", "note") and not f.get("trigger_date")
                    for f in v1_facts
                ):
                    extra_meta["expect_pure_life_record"] = True
                if image_rel_path is not None:
                    for f in v1_facts:
                        for fld in ("person_mention", "title", "content", "trigger_date"):
                            fv = f.get(fld)
                            if isinstance(fv, str) and fv.strip():
                                ocr_gt_parts.append(fv.strip())
        except ValueError:
            pass

    return PreArchiveCandidate(
        candidate_id=cid,
        origin_id=f"v1_hf:{cid}",
        split=split,
        task_family=fam,
        target_task="extract_record",
        source_dataset=source_dataset,
        license_tier=license_tier,
        input_text=user_input,
        caption_text=user_input if fam == "V2_lifestyle_photo" else "",
        ocr_ground_truth_text="\n".join(ocr_gt_parts),
        image_rel_path=image_rel_path,
        current_date=cur_date,
        route_mode=route_mode,
        scoped_person_id=scoped_uid,
        scoped_person_tier=scoped_tier,
        known_persons=known_persons,
        requires_disambiguation_hint=requires_disambig,
        deterministic_output_json=det_extract_json,
        extra_meta=extra_meta,
    )


def _merge_split_candidates_with_v1_hf(
    raw_cands: Sequence[PreArchiveCandidate] | None,
    v1_rows: Sequence[dict[str, Any]],
    *,
    split: SplitLiteral,
) -> list[PreArchiveCandidate]:
    """Merge `raw_cands` with `v1_rows`, preserving curated v1 HF precedence on overlapping IDs."""
    raw_list = list(raw_cands or [])
    if not v1_rows:
        return raw_list

    merged: list[PreArchiveCandidate] = [
        c for c in raw_list if c.extra_meta.get("aux_v2_alignment") is True
    ]
    seen_cids = {c.candidate_id for c in merged}

    for v1_row in v1_rows:
        rid = str(v1_row["id"])
        if rid not in seen_cids:
            seen_cids.add(rid)
            merged.append(_reconstruct_candidate_from_v1_sharegpt_row(v1_row, split=split))

    for raw_cand in raw_list:
        if raw_cand.candidate_id not in seen_cids:
            seen_cids.add(raw_cand.candidate_id)
            merged.append(raw_cand)

    return merged


def _load_v1_hf_sharegpt_dir_sync(
    reuse_v1_hf_dir: Path | None,
) -> tuple[
    dict[tuple[SplitLiteral, str], dict[str, Any]], dict[SplitLiteral, list[dict[str, Any]]]
]:
    if reuse_v1_hf_dir is None:
        return {}, {"train": [], "val": []}
    if not reuse_v1_hf_dir.is_dir():
        raise FileNotFoundError(f"--reuse-v1-hf-dir does not exist: {reuse_v1_hf_dir}")

    non_extract_by_id: dict[tuple[SplitLiteral, str], dict[str, Any]] = {}
    rows_by_split: dict[SplitLiteral, list[dict[str, Any]]] = {"train": [], "val": []}
    split_files: tuple[tuple[SplitLiteral, str], ...] = (
        ("train", "sft_prearchive_vision_train.jsonl"),
        ("val", "sft_prearchive_vision_val.jsonl"),
        ("train", "sft_prearchive_text_train.jsonl"),
        ("val", "sft_prearchive_text_val.jsonl"),
    )
    for split, fname in split_files:
        fpath = reuse_v1_hf_dir / fname
        if not fpath.is_file():
            continue
        for ln in fpath.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            row = json.loads(ln)
            if not isinstance(row, dict) or not row.get("id") or not row.get("task_family"):
                continue
            rows_by_split[split].append(row)
            if row.get("target_task") != "extract_record":
                non_extract_by_id[(split, str(row["id"]))] = row
    return non_extract_by_id, rows_by_split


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
        "max_tokens": 1536,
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
    __slots__ = ("accepted_count", "split_dedup", "target_quota", "zero_buffer")

    def __init__(
        self,
        target_quota: int,
        split_dedup: NgramDeduplicator,
        *,
        zero_buffer: bool = False,
    ) -> None:
        self.target_quota = target_quota
        self.split_dedup = split_dedup
        self.accepted_count = 0
        self.zero_buffer = zero_buffer


def _prepare_teacher_dirs_sync(
    candidates_dir: Path,
    out_data_dir: Path,
    cache_path: Path | None,
    *,
    allow_missing_candidates_dir: bool = False,
) -> dict[str, str]:
    if not candidates_dir.is_dir() and not allow_missing_candidates_dir:
        raise FileNotFoundError(f"Missing unpacked bundle candidates directory: {candidates_dir}")
    out_data_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(DATASET_INFO_SRC, out_data_dir / "dataset_info.json")
    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
    return _load_label_cache(cache_path)


def _read_split_jsonl_sync(
    candidates_dir: Path,
    split: SplitLiteral,
    *,
    required: bool,
) -> list[PreArchiveCandidate] | None:
    primary_file = candidates_dir / f"{split}.jsonl"
    t6_extra_file = candidates_dir / f"t6_{split}.jsonl"
    aux_extra_file = candidates_dir / f"aux_{split}.jsonl"
    if not primary_file.is_file() and not t6_extra_file.is_file() and not aux_extra_file.is_file():
        if required:
            raise FileNotFoundError(f"Required split file missing: {primary_file}")
        return None
    loaded: list[PreArchiveCandidate] = []
    seen_ids: set[str] = set()
    for fpath in (aux_extra_file, primary_file, t6_extra_file):
        if not fpath.is_file():
            continue
        for ln in fpath.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            cand = PreArchiveCandidate.model_validate_json(ln)
            if cand.candidate_id not in seen_ids:
                seen_ids.add(cand.candidate_id)
                loaded.append(cand)
    return loaded


def _prepare_candidate_image_sync(
    image_search_roots: Sequence[Path],
    out_data_dir: Path,
    image_rel_path: str,
    *,
    load_bytes: bool,
) -> bytes | None:
    src_img: Path | None = None
    for root in image_search_roots:
        candidate_path = root / image_rel_path
        if candidate_path.is_file():
            src_img = candidate_path
            break
        if root.name == "images" and image_rel_path.startswith("images/"):
            via_parent = root.parent / image_rel_path
            if via_parent.is_file():
                src_img = via_parent
                break
    if src_img is None:
        raise FileNotFoundError(
            f"Missing candidate WebP image {image_rel_path!r} across {[str(r) for r in image_search_roots]}"
        )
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
    *,
    emit_v2_aliases: bool = False,
) -> None:
    for fname, rows in file_targets:
        out_file = out_data_dir / fname
        payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        out_file.write_text(payload, encoding="utf-8")
        if emit_v2_aliases and fname.startswith("sft_prearchive_"):
            v2_fname = fname.replace("sft_prearchive_", "sft_prearchive_v2_", 1)
            v2_file = out_data_dir / v2_fname
            if v2_file.exists() or v2_file.is_symlink():
                v2_file.unlink()
            try:
                os.link(out_file, v2_file)
            except OSError:
                v2_file.write_text(payload, encoding="utf-8")
    (out_data_dir / "labeling_manifest.json").write_text(
        manifest.model_dump_json(indent=2) + "\n",
        encoding="utf-8",
    )


async def label_and_export_sft_corpora(
    *,
    bundle_dir: Path,
    out_data_dir: Path,
    cache_path: Path | None = None,
    reuse_v1_hf_dir: Path | None = None,
    images_dir: Path | None = None,
    schema_version: Literal["auto", "v1", "v2"] = "auto",
    teacher_base_url: str = "http://127.0.0.1:18008/v1",
    teacher_model: str = "Qwen/Qwen3-VL-32B-Instruct",
    teacher_api_key: str = "EMPTY",
    concurrency: int = 24,
    strict_production_quotas: bool = True,
    quota_overrides: Mapping[TaskFamilyLiteral, Mapping[SplitLiteral, int]] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> LabelingManifest:
    """Run Best-of-3/5 32B teacher labeling + Gates 1..8 and emit `sft_prearchive_*_{train,val}.jsonl`."""
    candidates_dir = bundle_dir / "candidates"
    cached_outputs = await asyncio.to_thread(
        _prepare_teacher_dirs_sync,
        candidates_dir,
        out_data_dir,
        cache_path,
        allow_missing_candidates_dir=(reuse_v1_hf_dir is not None),
    )
    v1_non_extract_by_id, v1_rows_by_split = await asyncio.to_thread(
        _load_v1_hf_sharegpt_dir_sync,
        reuse_v1_hf_dir,
    )

    import tempfile

    tmp_base = Path(tempfile.gettempdir())
    image_search_roots: list[Path] = [bundle_dir]
    if images_dir is not None:
        image_search_roots.append(images_dir)
    if reuse_v1_hf_dir is not None:
        image_search_roots.append(reuse_v1_hf_dir)
    image_search_roots.extend(
        [
            tmp_base / "mw_prearchive_v2",
            tmp_base / "mw_prearchive_v2" / "raw_bundle",
            tmp_base / "mw_prearchive_phase_a" / "rendered_assets",
        ]
    )

    silver_uncap_names: tuple[tuple[str, str], ...] = (
        ("钱总监", "部门总监"),
        ("顾牧白", "前同事/边界"),
        ("郑主管", "项目主管"),
        ("秦望津", "前同事/边界"),
        ("冯房东", "合租房东"),
        ("沈既白", "前室友/边界"),
        ("罗经理", "业务经理"),
        ("韩牧野", "疏远旧识"),
        ("曹二房东", "二房东"),
        ("陆清川", "前同事/边界"),
        ("马志远", "欠款旧识"),
        ("许清欢", "边界同事"),
        ("潘总监", "事业部总监"),
        ("宋景年", "合作方对接"),
        ("吕经理", "渠道经理"),
        ("周景深", "前同事/边界"),
        ("柏房东", "公寓房东"),
        ("唐予宁", "前室友/边界"),
        ("田博文", "逾期借款人"),
        ("苏慕言", "前同事/边界"),
        ("严主管", "绩效主管"),
        ("贺知洲", "疏远旧识"),
        ("魏组长", "外包组长"),
        ("林栖月", "前同事/边界"),
    )
    silver_uncap_ns = UUID("27182818-2845-9045-2353-602874713527")

    def _build_uncaptioned_silver_v2_extras(
        v1_rows: Sequence[dict[str, Any]],
        *,
        sp_name: SplitLiteral,
        count: int,
    ) -> list[PreArchiveCandidate]:
        v2_imgs: list[str] = []
        seen_imgs: set[str] = set()
        for row in v1_rows:
            if row.get("task_family") != "V2_lifestyle_photo":
                continue
            imgs = row.get("images") or []
            if not isinstance(imgs, list) or not imgs:
                continue
            rel = str(imgs[0]).strip()
            if not rel or rel in seen_imgs:
                continue
            # Prefer ordinary food/park/street photos from non-Silver V2 rows
            convs = row.get("conversations") or []
            h_txt = str(convs[0].get("value") or "") if convs else ""
            if "<scoped_person_tier>silver</scoped_person_tier>" in h_txt:
                continue
            seen_imgs.add(rel)
            v2_imgs.append(rel)
        if not v2_imgs:
            return []
        det_empty = ExtractRecordOutput(scoped_person_locked=True).model_dump_json()
        extras: list[PreArchiveCandidate] = []
        for idx in range(min(count, len(v2_imgs))):
            nm, rtag = silver_uncap_names[
                (idx + (3 if sp_name == "val" else 0)) % len(silver_uncap_names)
            ]
            uid = UUID(
                bytes=hashlib.sha256(f"{silver_uncap_ns}:{sp_name}:{idx}:{nm}".encode()).digest()[
                    :16
                ]
            )
            kp = KnownPersonRef(
                person_id=uid,
                display_name=nm,
                aliases=[],
                tier=Tier.SILVER,
                role_tag=rtag,
            )
            extras.append(
                PreArchiveCandidate(
                    candidate_id=f"v2_silver_uncap_{sp_name}_{idx:03d}",
                    origin_id=f"v2_silver_uncap:{sp_name}:{idx:03d}",
                    split=sp_name,
                    task_family="V2_lifestyle_photo",
                    target_task="extract_record",
                    source_dataset="mindweave/prearchive_v2_silver_restraint",
                    license_tier="permissive",
                    input_text="",
                    caption_text="",
                    image_rel_path=v2_imgs[idx],
                    current_date=f"2026-{10 + (idx % 3):02d}-{5 + (idx % 22):02d}",
                    route_mode="current",
                    scoped_person_id=uid,
                    scoped_person_tier=Tier.SILVER,
                    known_persons=[kp],
                    deterministic_output_json=det_empty,
                    extra_meta={
                        "aux_v2_alignment": True,
                        "is_silver_lifestyle_negative": True,
                        "expect_pure_life_record": True,
                        "is_pure_life_record": True,
                    },
                )
            )
        return extras

    split_candidates_map: dict[SplitLiteral, list[PreArchiveCandidate] | None] = {}
    has_t6_candidates = False
    for sp in TRAIN_VAL_SPLITS:
        raw_cands = await asyncio.to_thread(
            _read_split_jsonl_sync,
            candidates_dir,
            sp,
            required=(strict_production_quotas and reuse_v1_hf_dir is None),
        )
        merged_list = _merge_split_candidates_with_v1_hf(
            raw_cands,
            v1_rows_by_split[sp],
            split=sp,
        )
        seen_cids = {c.candidate_id for c in merged_list}
        if strict_production_quotas and reuse_v1_hf_dir is not None and v1_rows_by_split[sp]:
            silver_extras = _build_uncaptioned_silver_v2_extras(
                v1_rows_by_split[sp],
                sp_name=sp,
                count=(85 if sp == "train" else 10),
            )
            for s_cand in silver_extras:
                if s_cand.candidate_id not in seen_cids:
                    seen_cids.add(s_cand.candidate_id)
                    merged_list.append(s_cand)
        if any(c.task_family == "T6_multiperson_colloquial_journal" for c in merged_list):
            has_t6_candidates = True
        split_candidates_map[sp] = merged_list if (merged_list or raw_cands is not None) else None

    if schema_version == "auto":
        effective_schema_version: Literal["v1", "v2"] = (
            "v2" if (reuse_v1_hf_dir is not None or has_t6_candidates) else "v1"
        )
    else:
        effective_schema_version = schema_version

    enforce_v2_gate8 = effective_schema_version == "v2"

    registry = PromptRegistry()
    if quota_overrides is not None:
        quotas: Mapping[TaskFamilyLiteral, Mapping[SplitLiteral, int]] = quota_overrides
    elif effective_schema_version == "v2":
        quotas = SPEC_TRAIN_VAL_QUOTAS
    else:
        quotas = SPEC_V1_TRAIN_VAL_QUOTAS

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

            target_task = cand.resolved_target_task()
            reused_v1_row = (
                v1_non_extract_by_id.get((cand.split, cand.candidate_id))
                if target_task != "extract_record"
                else None
            )
            if reused_v1_row is not None and target_task == "summarize_thread":
                t5_convs = reused_v1_row.get("conversations") or []
                t5_gpt = str(t5_convs[1].get("value") or "").strip() if len(t5_convs) >= 2 else ""
                if len(t5_gpt) > 195:
                    reused_v1_row = None
            has_det_truth = bool(cand.deterministic_output_json) and (
                cand.task_family == "V1_chat_screenshot"
                or target_task != "extract_record"
                or cand.extra_meta.get("aux_v2_alignment") is True
            )
            bypass_teacher_img_bytes = (
                cand.task_family == "V1_chat_screenshot"
                or reused_v1_row is not None
                or has_det_truth
            )

            img_bytes: bytes | None = None
            if cand.image_rel_path:
                img_bytes = await asyncio.to_thread(
                    _prepare_candidate_image_sync,
                    image_search_roots,
                    out_data_dir,
                    cand.image_rel_path,
                    load_bytes=(not bypass_teacher_img_bytes),
                )

            # 1a. Direct reuse of already-deduplicated v1 non-extract ShareGPT rows (V1, V2/V3 parse, T3, T4, T5<=195 -> 0 API calls!)
            if reused_v1_row is not None:
                reused_convs = reused_v1_row.get("conversations") or []
                reused_human = (
                    render_production_prompt(cand, registry)
                    if target_task == "summarize_thread" or len(reused_convs) < 1
                    else str(reused_convs[0].get("value") or "")
                )
                reused_gpt = (
                    str(reused_convs[1].get("value") or "") if len(reused_convs) >= 2 else ""
                )
                async with dedup_lock:
                    if tracker.accepted_count >= tracker.target_quota:
                        return None
                    verdict = verify_labeled_sample(
                        cand,
                        reused_gpt,
                        deduplicator=None,
                        enforce_v2_gate8=False,
                    )
                    if not verdict.passed or verdict.parsed_payload is None:
                        dropped_candidates += 1
                        return None
                    tracker.accepted_count += 1
                    cached_hits += 1
                canonical = _canonicalize_payload_text(verdict.parsed_payload)
                return (
                    _build_sharegpt_row(cand, reused_human, canonical),
                    verdict.parsed_payload,
                )

            prod_prompt = str(
                cand.extra_meta.get("_reused_v1_human_prompt")
                or render_production_prompt(cand, registry)
            )
            is_reconstructed_v1 = cand.extra_meta.get("reconstructed_from_v1_hf") is True
            active_dedup = (
                None
                if (
                    is_reconstructed_v1
                    or cand.extra_meta.get("is_silver_lifestyle_negative") is True
                )
                else tracker.split_dedup
            )

            # 1b. Deterministic ground-truth outputs (V1 Playwright truth, aux T4 boundary_refusal, uncaptioned Silver V2 -> 0 API calls!)
            if has_det_truth and cand.deterministic_output_json:
                det_gate8 = enforce_v2_gate8 if target_task == "extract_record" else False
                async with dedup_lock:
                    if tracker.accepted_count >= tracker.target_quota:
                        return None
                    verdict = verify_labeled_sample(
                        cand,
                        cand.deterministic_output_json,
                        deduplicator=active_dedup,
                        enforce_v2_gate8=det_gate8,
                    )
                    if not verdict.passed or verdict.parsed_payload is None:
                        dropped_candidates += 1
                        return None
                    sem_ok, _, norm_det = _verify_semantic_and_anti_memo(
                        cand, verdict.parsed_payload
                    )
                    if not sem_ok:
                        dropped_candidates += 1
                        return None
                    tracker.accepted_count += 1
                canonical = _canonicalize_payload_text(norm_det)
                return (
                    _build_sharegpt_row(cand, prod_prompt, canonical),
                    norm_det,
                )

            # 2. Check incremental resume cache (skipping stale robotic fallback entries)
            if (
                cand.candidate_id in cached_outputs
                and "今天记下关于" not in cached_outputs[cand.candidate_id]
            ):
                cached_raw = _canonicalize_v2_extract_invariants(
                    cand,
                    cached_outputs[cand.candidate_id],
                    enforce_v2_gate8=enforce_v2_gate8,
                )
                g18 = verify_labeled_sample(
                    cand,
                    cached_raw,
                    deduplicator=None,
                    enforce_v2_gate8=enforce_v2_gate8,
                )
                if g18.passed and g18.parsed_payload is not None:
                    sem_ok, _, norm_payload = _verify_semantic_and_anti_memo(
                        cand, g18.parsed_payload
                    )
                    if sem_ok:
                        canonical = _canonicalize_payload_text(norm_payload)
                        async with dedup_lock:
                            if tracker.accepted_count >= tracker.target_quota:
                                return None
                            g7 = verify_labeled_sample(
                                cand,
                                canonical,
                                deduplicator=active_dedup,
                                enforce_v2_gate8=enforce_v2_gate8,
                            )
                            if g7.passed:
                                tracker.accepted_count += 1
                                cached_hits += 1
                                return (
                                    _build_sharegpt_row(cand, prod_prompt, canonical),
                                    norm_payload,
                                )

            # 3. Best-of-3/5 32B teacher inference with temperature escalation
            retry_temps = (
                ZERO_BUFFER_RETRY_TEMPERATURES
                if (tracker.zero_buffer or is_reconstructed_v1)
                else RETRY_TEMPERATURES
            )
            async with sem:
                async with dedup_lock:
                    if tracker.accepted_count >= tracker.target_quota:
                        return None

                last_reasons: list[str] = []
                chosen_payload: Any = None
                for temp in retry_temps:
                    teacher_prompt = _build_teacher_only_prompt(
                        cand,
                        prod_prompt,
                        retry_reasons=last_reasons,
                        enforce_v2_gate8=enforce_v2_gate8,
                    )
                    try:
                        raw_out = await _call_vllm_teacher(
                            http_client,
                            teacher_model=teacher_model,
                            teacher_prompt=teacher_prompt,
                            target_task=target_task,
                            image_bytes=img_bytes,
                            temperature=temp,
                            api_key=teacher_api_key,
                        )
                    except httpx.HTTPStatusError as exc:
                        err_body = exc.response.text[:160].replace("\n", " ")
                        last_reasons = [f"HTTP {exc.response.status_code}: {err_body}"]
                        continue
                    except httpx.HTTPError as exc:
                        last_reasons = [f"HTTP error: {type(exc).__name__}"]
                        continue
                    finally:
                        teacher_api_calls += 1

                    raw_out = _prune_auxiliary_right_bubble_notes(cand, raw_out)
                    raw_out = _canonicalize_v2_extract_invariants(
                        cand,
                        raw_out,
                        enforce_v2_gate8=enforce_v2_gate8,
                    )
                    g18 = verify_labeled_sample(
                        cand,
                        raw_out,
                        deduplicator=None,
                        enforce_v2_gate8=enforce_v2_gate8,
                    )
                    if not g18.passed or g18.parsed_payload is None:
                        last_reasons = list(g18.reasons)
                        continue

                    sem_ok, sem_reasons, norm_payload = _verify_semantic_and_anti_memo(
                        cand, g18.parsed_payload
                    )
                    if not sem_ok:
                        last_reasons = sem_reasons
                        continue

                    chosen_payload = norm_payload
                    break

                # Zero-buffer fallback for reconstructed v1 extract_record rows ONLY if all Gates 1..8 pass
                if chosen_payload is None and is_reconstructed_v1:
                    v1_gpt_fallback = str(cand.extra_meta.get("_v1_extract_gpt_json") or "")
                    upgraded_json = _upgrade_v1_extract_output_to_v2_fallback(cand, v1_gpt_fallback)
                    if upgraded_json is not None:
                        upgraded_json = _prune_auxiliary_right_bubble_notes(cand, upgraded_json)
                        upgraded_json = _canonicalize_v2_extract_invariants(
                            cand,
                            upgraded_json,
                            enforce_v2_gate8=enforce_v2_gate8,
                        )
                        fb_v = verify_labeled_sample(
                            cand,
                            upgraded_json,
                            deduplicator=None,
                            enforce_v2_gate8=enforce_v2_gate8,
                        )
                        if fb_v.passed and fb_v.parsed_payload is not None:
                            fb_sem_ok, _, fb_norm = _verify_semantic_and_anti_memo(
                                cand, fb_v.parsed_payload
                            )
                            if fb_sem_ok:
                                chosen_payload = fb_norm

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
                    g7 = verify_labeled_sample(
                        cand,
                        canonical,
                        deduplicator=active_dedup,
                        enforce_v2_gate8=enforce_v2_gate8,
                    )
                    if not g7.passed:
                        dropped_candidates += 1
                        return None
                    tracker.accepted_count += 1

                return _build_sharegpt_row(cand, prod_prompt, canonical), chosen_payload

        for split in TRAIN_VAL_SPLITS:
            raw_candidates = split_candidates_map[split]
            if raw_candidates is None:
                continue

            by_family: dict[TaskFamilyLiteral, list[PreArchiveCandidate]] = defaultdict(list)
            for cand in raw_candidates:
                by_family[cand.task_family].append(cand)

            split_dedup = NgramDeduplicator(threshold=0.72)

            for family in (*VISION_FAMILIES, *TEXT_FAMILIES):
                if (strict_production_quotas or quota_overrides is not None) and (
                    family not in quotas or quotas[family].get(split, 0) <= 0
                ):
                    continue
                fam_pool = _interleave_candidates_for_stratified_quota(
                    by_family.get(family, []),
                    prioritized_ids=frozenset(cached_outputs.keys()),
                )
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
                is_zero_buf = strict_production_quotas and (len(fam_pool) <= target_q)
                tracker = _FamilyQuotaTracker(
                    target_quota=target_q,
                    split_dedup=split_dedup,
                    zero_buffer=is_zero_buf,
                )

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
        exp_vis_train = sum(quotas.get(f, {}).get("train", 0) for f in VISION_FAMILIES)
        exp_vis_val = sum(quotas.get(f, {}).get("val", 0) for f in VISION_FAMILIES)
        exp_txt_train = sum(quotas.get(f, {}).get("train", 0) for f in TEXT_FAMILIES)
        exp_txt_val = sum(quotas.get(f, {}).get("val", 0) for f in TEXT_FAMILIES)
        if (
            len(vision_rows_by_split["train"]) != exp_vis_train
            or len(vision_rows_by_split["val"]) != exp_vis_val
        ):
            raise ValueError(
                f"Vision SFT counts {len(vision_rows_by_split['train'])}/{len(vision_rows_by_split['val'])} "
                f"!= expected {exp_vis_train}/{exp_vis_val}"
            )
        if (
            len(text_rows_by_split["train"]) != exp_txt_train
            or len(text_rows_by_split["val"]) != exp_txt_val
        ):
            raise ValueError(
                f"Text SFT counts {len(text_rows_by_split['train'])}/{len(text_rows_by_split['val'])} "
                f"!= expected {exp_txt_train}/{exp_txt_val}"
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
    await asyncio.to_thread(
        _write_sft_outputs_sync,
        out_data_dir,
        file_targets,
        manifest,
        emit_v2_aliases=(effective_schema_version == "v2"),
    )
    return manifest


async def _async_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Step B2: Qwen3-VL-32B-Instruct teacher labeling + 8-gate ShareGPT export."
    )
    parser.add_argument("--bundle-dir", type=Path, required=True)
    parser.add_argument("--out-data-dir", type=Path, required=True)
    parser.add_argument("--cache-path", type=Path, default=None)
    parser.add_argument(
        "--reuse-v1-hf-dir",
        type=Path,
        default=None,
        help="Optional unpacked v1 HF dataset dir (reuses V1/T3/T4/T5 & parse_screenshot rows with 0 teacher calls).",
    )
    parser.add_argument(
        "--images-dir",
        type=Path,
        default=None,
        help="Optional extra directory containing V1..V3 WebP assets.",
    )
    parser.add_argument(
        "--schema-version",
        choices=("auto", "v1", "v2"),
        default="auto",
        help="Schema & gate enforcement level ('auto' enables v2 Gate 8 when T6 or --reuse-v1-hf-dir is used).",
    )
    parser.add_argument("--teacher-base-url", default="http://127.0.0.1:18008/v1")
    parser.add_argument("--teacher-model", default="Qwen/Qwen3-VL-32B-Instruct")
    parser.add_argument("--teacher-api-key", default="EMPTY")
    parser.add_argument("--concurrency", type=int, default=24)
    parser.add_argument(
        "--allow-partial-quotas",
        action="store_true",
        help="Disable exact production quota assertion (for smoke/unit runs only).",
    )
    args = parser.parse_args(argv)

    manifest = await label_and_export_sft_corpora(
        bundle_dir=args.bundle_dir,
        out_data_dir=args.out_data_dir,
        cache_path=args.cache_path,
        reuse_v1_hf_dir=args.reuse_v1_hf_dir,
        images_dir=args.images_dir,
        schema_version=args.schema_version,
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
