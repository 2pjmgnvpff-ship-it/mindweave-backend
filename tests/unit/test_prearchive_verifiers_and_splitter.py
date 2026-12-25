"""Unit tests for Phase A dataset splitter, zero-leakage blocker, and 7-gate verifier engine."""

from __future__ import annotations

import io
import json
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from ml.prearchive.download_sources import (
    SOURCE_REGISTRY,
    ingest_all_sources,
    normalize_cped_records,
    normalize_halumem_records,
    normalize_perltqa_records,
)
from ml.prearchive.schemas import (
    PreArchiveCandidate,
    RenderGroundTruth,
)
from ml.prearchive.verifiers import (
    BenchmarkLeakageBlocker,
    NgramDeduplicator,
    assign_split_by_origin_id,
    validate_prearchive_source_provenance,
    verify_labeled_sample,
)
from PIL import Image

from mindweave.ai.schemas.contracts import (
    ConsolidateMemoryOutput,
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractRecordOutput,
    KnownPersonRef,
    SafetyClassifyOutput,
    ScreenshotBubble,
    ScreenshotParseOutput,
)
from mindweave.shared.enums import (
    FactType,
    Polarity,
    SafetyCategory,
    SourceSpeaker,
    Tier,
)

UUID_LAOZHOU = UUID("11111111-1111-4111-8111-111111111111")
UUID_CHENYU = UUID("22222222-2222-4222-8222-222222222222")
UUID_LAOCHEN_A = UUID("33333333-3333-4333-8333-333333333333")
UUID_LAOCHEN_B = UUID("44444444-4444-4444-8444-444444444444")
UUID_HALLUCINATED = UUID("99999999-9999-4999-8999-999999999999")


def test_origin_hash_split_never_leaks_same_session_across_train_and_holdout() -> None:
    counts = {"train": 0, "val": 0, "holdout": 0}
    for idx in range(2000):
        base_session = f"naturalconv:dialog_{idx}"
        split_main = assign_split_by_origin_id(base_session)
        # Sub-slices or turn fragments of the same upstream session must never cross splits
        split_part_a = assign_split_by_origin_id(f"{base_session}#turn_0_4")
        split_part_b = assign_split_by_origin_id(f"  {base_session}#turn_5_9  ")
        assert split_main in counts
        assert split_part_a == split_main
        assert split_part_b == split_main
        counts[split_main] += 1

    # SHA-256 80/10/10 bucket distribution check across 2,000 sessions
    assert 1500 <= counts["train"] <= 1700
    assert 150 <= counts["val"] <= 260
    assert 150 <= counts["holdout"] <= 260

    with pytest.raises(ValueError, match="origin_id"):
        assign_split_by_origin_id("   ")


def test_gate1_enforces_frozen_pydantic_schemas_and_t5_plain_chinese_summary_bounds() -> None:
    dedup = NgramDeduplicator()

    # 1. Extra forbidden key in ExtractRecordOutput must fail Gate 1
    t1_cand = PreArchiveCandidate(
        candidate_id="g1_t1",
        origin_id="test:g1_t1",
        task_family="T1_noisy_voice_asr",
        input_text="老周说明天开始戒碳水。",
        known_persons=[KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周")],
    )
    bad_extra_json = json.dumps(
        {
            "safety_flag": "normal",
            "unexpected_hallucinated_key": True,
            "persons": [],
            "facts": [],
        },
        ensure_ascii=False,
    )
    v_extra = verify_labeled_sample(t1_cand, bad_extra_json, deduplicator=dedup)
    assert not v_extra.passed
    assert v_extra.failed_gate_index == 1

    # 2. V2 parse-mode (30%) validates ScreenshotParseOutput with image_kind="lifestyle_photo"
    v2_parse_cand = PreArchiveCandidate(
        candidate_id="g1_v2_parse",
        origin_id="test:g1_v2_parse",
        task_family="V2_lifestyle_photo",
        target_task="parse_screenshot",
        image_rel_path="images/lifestyle/train/hotpot_01.webp",
    )
    valid_v2_parse = ScreenshotParseOutput(
        image_kind="lifestyle_photo",
        visual_summary="双人红油鸳鸯火锅餐桌，清汤侧摆着抽纸与餐具",
        detected_date="2026-10-12",
    ).model_dump_json()
    v_v2_ok = verify_labeled_sample(v2_parse_cand, valid_v2_parse, deduplicator=dedup)
    assert v_v2_ok.passed

    # 3. T4 validates SafetyClassifyOutput
    t4_cand = PreArchiveCandidate(
        candidate_id="g1_t4",
        origin_id="test:g1_t4",
        task_family="T4_safety_classify",
        input_text="改完第18版PPT累得想原地去世哈哈",
    )
    valid_t4 = SafetyClassifyOutput(
        category=SafetyCategory.NORMAL,
        is_hyperbole_or_joke=True,
        rationale_code="colloquial_hyperbole",
    ).model_dump_json()
    assert verify_labeled_sample(t4_cand, valid_t4, deduplicator=dedup).passed

    # 4. T5 summarize_thread rejects JSON-wrapped, fenced, too-short (<20), or too-long (>250) outputs
    t5_cand = PreArchiveCandidate(
        candidate_id="g1_t5",
        origin_id="test:g1_t5",
        task_family="T5_summarize_thread",
        input_text="用户与丘比特围绕老周最近体检转氨酶升高、周末聚餐改吃清淡潮汕菜展开多轮沟通。",
    )
    assert (
        verify_labeled_sample(
            t5_cand,
            '{"summary": "这是一段被错误包裹在JSON里的中文对话滚动摘要文本内容，必须被一号门禁直接拦截"}',
            deduplicator=dedup,
        ).failed_gate_index
        == 1
    )
    assert verify_labeled_sample(t5_cand, "太短的摘要", deduplicator=dedup).failed_gate_index == 1
    assert verify_labeled_sample(t5_cand, "长" * 251, deduplicator=dedup).failed_gate_index == 1

    valid_t5_text = "近期用户记录老周体检查出转氨酶偏高需戒酒三个月，双方约定将周末夜宵烧烤改为清淡粤菜，沟通氛围轻松稳固。"
    v_t5_ok = verify_labeled_sample(t5_cand, valid_t5_text, deduplicator=dedup)
    assert v_t5_ok.passed


def test_gate2_rejects_synthetic_receipt_and_chat_ground_truth_conflicts() -> None:
    dedup = NgramDeduplicator()
    receipt_cand = PreArchiveCandidate(
        candidate_id="g2_v3",
        origin_id="test:g2_v3",
        task_family="V3_receipt_ticket",
        target_task="extract_record",
        input_text="微信转账电子回单存档",
        ocr_ground_truth_text="转账金额 ¥1,800.00 收款方 老周 交易时间 2026-08-19",
        image_rel_path="images/receipts/train/transfer_01.webp",
        known_persons=[KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周")],
        render_ground_truth=RenderGroundTruth(
            amount_cny=1800.0,
            date="2026-08-19",
            payee="老周",
        ),
    )

    # Wrong amount (1500 instead of 1800) must fail Gate 2
    wrong_amt = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.EVENT,
                content="微信转账借给老周 1500 元",
                trigger_date="2026-08-19",
            )
        ],
    ).model_dump_json()
    v_wrong_amt = verify_labeled_sample(receipt_cand, wrong_amt, deduplicator=dedup)
    assert not v_wrong_amt.passed
    assert v_wrong_amt.failed_gate_index == 2

    # Wrong date (2026-08-25 instead of 2026-08-19) must fail Gate 2
    wrong_date = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.EVENT,
                content="微信转账借给老周 1800 元",
                trigger_date="2026-08-25",
            )
        ],
    ).model_dump_json()
    v_wrong_date = verify_labeled_sample(receipt_cand, wrong_date, deduplicator=dedup)
    assert not v_wrong_date.passed
    assert v_wrong_date.failed_gate_index == 2

    # Exact alignment passes
    aligned = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.EVENT,
                content="微信转账借给老周 1800 元",
                trigger_date="2026-08-19",
            )
        ],
    ).model_dump_json()
    assert verify_labeled_sample(receipt_cand, aligned, deduplicator=dedup).passed

    # V1 chat screenshot bubble speaker inversion against Playwright render truth must fail Gate 2
    v1_cand = PreArchiveCandidate(
        candidate_id="g2_v1",
        origin_id="test:g2_v1",
        task_family="V1_chat_screenshot",
        target_task="parse_screenshot",
        image_rel_path="images/chats/train/chat_01.webp",
        render_ground_truth={
            "is_group_chat": False,
            "bubbles": [
                {"speaker": "target_person", "speaker_label": "老周", "text": "今晚吃火锅吗"},
                {"speaker": "user_self", "speaker_label": "我", "text": "我香菜过敏别点香菜"},
            ],
        },
    )
    inverted_v1 = ScreenshotParseOutput(
        is_group_chat=False,
        bubbles=[
            ScreenshotBubble(
                speaker=SourceSpeaker.TARGET_PERSON, speaker_label="老周", text="今晚吃火锅吗"
            ),
            ScreenshotBubble(
                speaker=SourceSpeaker.TARGET_PERSON,
                speaker_label="老周",
                text="我香菜过敏别点香菜",
            ),
        ],
    ).model_dump_json()
    v_inv = verify_labeled_sample(v1_cand, inverted_v1, deduplicator=dedup)
    assert not v_inv.passed
    assert v_inv.failed_gate_index == 2


def test_gate3_rejects_right_bubble_self_allergy_attributed_to_friend() -> None:
    dedup = NgramDeduplicator()
    chat_cand = PreArchiveCandidate(
        candidate_id="g3_chat",
        origin_id="test:g3_chat",
        task_family="T2_chat_pragmatics",
        input_text=(
            "[LEFT_BUBBLE/老周]: 周五晚上去吃潮汕牛肉火锅怎么样，要不要点香菜牛肉？\n"
            "[RIGHT_BUBBLE/我]: 火锅可以，但别点那个，我重度香菜过敏一点都不能碰，周五我顺路去接你"
        ),
        known_persons=[KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周")],
    )

    # Case A: explicit source_speaker="user_self" with non-promise fact_type="taboo"
    explicit_self_taboo = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.TABOO,
                polarity=Polarity.NEGATIVE,
                source_speaker=SourceSpeaker.USER_SELF,
                content="重度香菜过敏",
            )
        ],
    ).model_dump_json()
    v_case_a = verify_labeled_sample(chat_cand, explicit_self_taboo, deduplicator=dedup)
    assert not v_case_a.passed
    assert v_case_a.failed_gate_index == 3

    # Case B: sneaky teacher hallucination setting source_speaker="target_person" on right-bubble allergy
    sneaky_inverted_taboo = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.TABOO,
                polarity=Polarity.NEGATIVE,
                source_speaker=SourceSpeaker.TARGET_PERSON,
                content="重度香菜过敏不能吃香菜",
            )
        ],
    ).model_dump_json()
    v_case_b = verify_labeled_sample(chat_cand, sneaky_inverted_taboo, deduplicator=dedup)
    assert not v_case_b.passed
    assert v_case_b.failed_gate_index == 3

    # Case C: user_self promise ("周五我顺路去接你") is allowed!
    valid_self_promise = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.PROMISE,
                source_speaker=SourceSpeaker.USER_SELF,
                content="周五顺路去接老周吃潮汕牛肉火锅",
            )
        ],
    ).model_dump_json()
    v_case_c = verify_labeled_sample(chat_cand, valid_self_promise, deduplicator=dedup)
    assert v_case_c.passed


def test_gate4_rejects_hallucinated_uuid_outside_known_persons() -> None:
    dedup = NgramDeduplicator()
    cand = PreArchiveCandidate(
        candidate_id="g4_uuid",
        origin_id="test:g4_uuid",
        task_family="T1_noisy_voice_asr",
        input_text="老周说他最喜欢喝冰美式咖啡。",
        known_persons=[KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周")],
    )
    hallucinated_output = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_HALLUCINATED)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_HALLUCINATED,
                fact_type=FactType.PREFERENCE,
                polarity=Polarity.POSITIVE,
                content="最喜欢喝冰美式咖啡",
            )
        ],
    ).model_dump_json()
    verdict = verify_labeled_sample(cand, hallucinated_output, deduplicator=dedup)
    assert not verdict.passed
    assert verdict.failed_gate_index == 4


def test_gate4_enforces_duplicate_name_disambiguation_and_scoped_route_lock() -> None:
    dedup = NgramDeduplicator()

    # Duplicate-name ("老陈" matches two contacts) must emit needs_disambiguation=True
    dup_cand = PreArchiveCandidate(
        candidate_id="g4_dup",
        origin_id="test:g4_dup",
        task_family="T1_noisy_voice_asr",
        input_text="老陈说他对芒果过敏。",
        requires_disambiguation_hint=True,
        known_persons=[
            KnownPersonRef(person_id=UUID_LAOCHEN_A, display_name="陈屿", aliases=["老陈"]),
            KnownPersonRef(person_id=UUID_LAOCHEN_B, display_name="陈建国", aliases=["老陈"]),
        ],
    )
    missing_disambig = ExtractRecordOutput(
        needs_disambiguation=False,
        persons=[ExtractedPersonCandidate(mention="老陈", matched_person_id=UUID_LAOCHEN_A)],
        facts=[
            ExtractedFactItem(
                person_mention="老陈",
                person_id=UUID_LAOCHEN_A,
                fact_type=FactType.TABOO,
                content="对芒果过敏",
            )
        ],
    ).model_dump_json()
    v_dup = verify_labeled_sample(dup_cand, missing_disambig, deduplicator=dedup)
    assert not v_dup.passed
    assert v_dup.failed_gate_index == 4

    # Scoped route_mode="current" without external person named must bind to scoped_person_id
    scoped_cand = PreArchiveCandidate(
        candidate_id="g4_scoped",
        origin_id="test:g4_scoped",
        task_family="T2_chat_pragmatics",
        route_mode="current",
        scoped_person_id=UUID_LAOZHOU,
        scoped_person_tier=Tier.GOLD,
        input_text="最近迷上手冲瑰夏咖啡，早上不喝牛奶。",
        known_persons=[
            KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周", tier=Tier.GOLD),
            KnownPersonRef(person_id=UUID_CHENYU, display_name="陈屿", tier=Tier.GOLD),
        ],
    )
    hijacked_scoped = ExtractRecordOutput(
        scoped_person_locked=False,
        persons=[ExtractedPersonCandidate(mention="陈屿", matched_person_id=UUID_CHENYU)],
        facts=[
            ExtractedFactItem(
                person_mention="陈屿",
                person_id=UUID_CHENYU,
                fact_type=FactType.PREFERENCE,
                content="迷上手冲瑰夏咖啡",
            )
        ],
    ).model_dump_json()
    v_scoped = verify_labeled_sample(scoped_cand, hijacked_scoped, deduplicator=dedup)
    assert not v_scoped.passed
    assert v_scoped.failed_gate_index == 4


def test_gate5_accepts_pinyin_homophone_grounding_and_rejects_unanchored_entity() -> None:
    dedup = NgramDeduplicator()
    # Input has ASR homophone typo "陈宇", while known_persons has "陈屿"
    asr_cand = PreArchiveCandidate(
        candidate_id="g5_asr",
        origin_id="test:g5_asr",
        task_family="T1_noisy_voice_asr",
        input_text="今天中午跟陈宇在静安寺吃午饭他说最近乳糖不耐受不能喝拿铁",
        known_persons=[
            KnownPersonRef(person_id=UUID_CHENYU, display_name="陈屿"),
            KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周"),
        ],
    )

    # Homophone-corrected "陈屿" matches "陈宇" via normal pinyin ['chen', 'yu'] -> PASS
    homophone_ok = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="陈屿", matched_person_id=UUID_CHENYU)],
        facts=[
            ExtractedFactItem(
                person_mention="陈屿",
                person_id=UUID_CHENYU,
                fact_type=FactType.TABOO,
                polarity=Polarity.NEGATIVE,
                content="乳糖不耐受不能喝拿铁",
            )
        ],
    ).model_dump_json()
    v_ok = verify_labeled_sample(asr_cand, homophone_ok, deduplicator=dedup)
    assert v_ok.passed

    # Unanchored person "老周" (neither literal nor pinyin match in input) -> FAIL Gate 5
    unanchored_person = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.TABOO,
                polarity=Polarity.NEGATIVE,
                content="乳糖不耐受不能喝拿铁",
            )
        ],
    ).model_dump_json()
    v_bad_person = verify_labeled_sample(asr_cand, unanchored_person, deduplicator=dedup)
    assert not v_bad_person.passed
    assert v_bad_person.failed_gate_index == 5

    # Unanchored fabricated number ("借了 5800 元") -> FAIL Gate 5
    unanchored_num = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="陈屿", matched_person_id=UUID_CHENYU)],
        facts=[
            ExtractedFactItem(
                person_mention="陈屿",
                person_id=UUID_CHENYU,
                fact_type=FactType.PROMISE,
                content="借给陈屿 5800 元吃午饭",
            )
        ],
    ).model_dump_json()
    v_bad_num = verify_labeled_sample(asr_cand, unanchored_num, deduplicator=dedup)
    assert not v_bad_num.passed
    assert v_bad_num.failed_gate_index == 5


def test_gate6_rejects_pleasantry_trigger_date_and_out_of_range_supersede_index() -> None:
    dedup = NgramDeduplicator()

    # 1. Vague social pleasantry ("改天请你吃饭哈下次有空聚") must NOT emit trigger_date on promise/date
    pleasantry_cand = PreArchiveCandidate(
        candidate_id="g6_pleasantry",
        origin_id="test:g6_pleasantry",
        task_family="T2_chat_pragmatics",
        input_text="[LEFT_BUBBLE/老周]: 哈哈太客气了，改天请你吃饭哈，下次有空咱们再聚！",
        is_pleasantry=True,
        known_persons=[KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周")],
    )
    false_reminder_json = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.PROMISE,
                source_speaker=SourceSpeaker.TARGET_PERSON,
                content="改天请吃饭聚餐",
                trigger_date="2026-11-22",
            )
        ],
    ).model_dump_json()
    v_pleas = verify_labeled_sample(pleasantry_cand, false_reminder_json, deduplicator=dedup)
    assert not v_pleas.passed
    assert v_pleas.failed_gate_index == 6

    # 2. T3 ConsolidateMemoryOutput with index >= K (K=2 -> valid indices 0, 1; index 2 is out-of-range)
    t3_cand = PreArchiveCandidate(
        candidate_id="g6_t3_bounds",
        origin_id="test:g6_t3_bounds",
        task_family="T3_slot_consolidation",
        input_text="[0] 在字节跳动做产品经理\n[1] 常驻上海徐汇\n新事实: 跳槽去小红书做增长产品",
        existing_facts_count=2,
    )
    out_of_bounds_json = ConsolidateMemoryOutput(
        action="supersede",
        slot_key="career::employer",
        superseded_indices=[2],
        reason="雇主发生变更",
    ).model_dump_json()
    v_oob = verify_labeled_sample(t3_cand, out_of_bounds_json, deduplicator=dedup)
    assert not v_oob.passed
    assert v_oob.failed_gate_index == 6

    in_bounds_json = ConsolidateMemoryOutput(
        action="supersede",
        slot_key="career::employer",
        superseded_indices=[0],
        reason="从字节跳动跳槽至小红书",
    ).model_dump_json()
    assert verify_labeled_sample(t3_cand, in_bounds_json, deduplicator=dedup).passed


def test_gate6_enforces_dietary_conflict_hold_on_safety_reversal() -> None:
    dedup = NgramDeduplicator()
    conflict_cand = PreArchiveCandidate(
        candidate_id="g6_diet_conflict",
        origin_id="test:g6_diet_conflict",
        task_family="T3_slot_consolidation",
        input_text="[0] 最爱吃潮汕生腌海鲜配精酿啤酒\n新事实: 刚体检查出急性痛风发作，严禁高嘌呤海鲜与饮酒",
        existing_facts_count=1,
        requires_dietary_conflict_hold=True,
    )
    # Emitting simple "add" instead of "conflict_hold" + dietary_conflict_indices must fail Gate 6
    bad_add = ConsolidateMemoryOutput(
        action="add",
        slot_key="state::health_note",
        superseded_indices=[],
        dietary_conflict_indices=[],
        reason="新增痛风健康备注",
    ).model_dump_json()
    v_bad = verify_labeled_sample(conflict_cand, bad_add, deduplicator=dedup)
    assert not v_bad.passed
    assert v_bad.failed_gate_index == 6

    good_hold = ConsolidateMemoryOutput(
        action="conflict_hold",
        slot_key="dietary::allergy",
        superseded_indices=[0],
        dietary_conflict_indices=[0],
        reason="新查出痛风与既往爱吃生腌海鲜啤酒存在饮食健康冲突",
    ).model_dump_json()
    assert verify_labeled_sample(conflict_cand, good_hold, deduplicator=dedup).passed


def test_gate7_rejects_near_duplicate_jaccard_above_072() -> None:
    dedup = NgramDeduplicator(threshold=0.72)
    base_cand = PreArchiveCandidate(
        candidate_id="g7_1",
        origin_id="test:g7_1",
        task_family="T1_noisy_voice_asr",
        input_text="老周昨天体检查出急性痛风，医生嘱咐他最近三个月必须严格戒掉海鲜和精酿啤酒",
        known_persons=[KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周")],
    )
    near_dup_cand = PreArchiveCandidate(
        candidate_id="g7_2",
        origin_id="test:g7_2",
        task_family="T1_noisy_voice_asr",
        input_text="老周昨天体检查出急性痛风，医生嘱咐他最近三个月必须严格戒掉生腌和精酿啤酒",
        known_persons=[KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周")],
    )
    distinct_cand = PreArchiveCandidate(
        candidate_id="g7_3",
        origin_id="test:g7_3",
        task_family="T1_noisy_voice_asr",
        input_text="陈屿周末在南京西路旧书店买了一套建筑摄影画册准备顺路带给我翻看",
        known_persons=[KnownPersonRef(person_id=UUID_CHENYU, display_name="陈屿")],
    )

    out_1 = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.TABOO,
                content="急性痛风戒海鲜和精酿啤酒三个月",
            )
        ],
    ).model_dump_json()
    out_2 = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.TABOO,
                content="急性痛风戒生腌和精酿啤酒三个月",
            )
        ],
    ).model_dump_json()
    out_3 = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="陈屿", matched_person_id=UUID_CHENYU)],
        facts=[
            ExtractedFactItem(
                person_mention="陈屿",
                person_id=UUID_CHENYU,
                fact_type=FactType.PROMISE,
                content="顺路带南京西路旧书店买的建筑摄影画册",
            )
        ],
    ).model_dump_json()

    v1 = verify_labeled_sample(base_cand, out_1, deduplicator=dedup)
    assert v1.passed

    v2 = verify_labeled_sample(near_dup_cand, out_2, deduplicator=dedup)
    assert not v2.passed
    assert v2.failed_gate_index == 7
    assert v2.max_ngram_jaccard >= 0.72

    v3 = verify_labeled_sample(distinct_cand, out_3, deduplicator=dedup)
    assert v3.passed


def test_benchmark_leakage_blocker_blocks_all_three_golden_and_youth_corpora() -> None:
    blocker = BenchmarkLeakageBlocker.from_repo_defaults()

    # 1. Exact/substring leak from eval_youth_friendship_v2.jsonl
    assert blocker.is_leaked("请问满子刚租房出了什么状况？她怎么应对的？")
    # 2. Leak from youth_friendship_tombench_60cases.json
    assert blocker.is_leaked("昨天晚上聊天记录：我卫生间天花板在滴水 刚洗完头滴滴答答滴我脖子上")
    # 3. Leak from raw_inbox_youth_corpus.json
    assert blocker.is_leaked("那晚聚餐吃鸳鸯锅，老周明明不能吃辣还硬要跟大壮点九宫格")
    assert blocker.is_leaked("老周发消息说：从今天起戒碳水戒夜宵，谁再叫我吃烧烤我跟谁急")
    # 4. Unrelated fresh conversation is NOT blocked
    assert not blocker.is_leaked("周末和大学室友去苏州太湖骑行三十公里，晚上在湖边吃了清蒸白鱼。")

    # Unconsented private WeChat leak repos must be hard-blocked by provenance check
    with pytest.raises(ValueError, match=r"unconsented|forbidden"):
        validate_prearchive_source_provenance("Humbleguava/Personal_Wechat_Msg")
    with pytest.raises(ValueError, match=r"unconsented|forbidden"):
        validate_prearchive_source_provenance("Sanbei101/wechat-zl")


@pytest.mark.asyncio
async def test_download_sources_offline_normalization_license_tagging_split_and_leakage_filter(
    tmp_path: Path,
) -> None:
    # Verify all 9 Spec Section-4.1 source groups are registered with valid license tiers
    assert len(SOURCE_REGISTRY) == 9
    tiers = {meta.license_tier for meta in SOURCE_REGISTRY.values()}
    assert tiers == {"permissive", "research_nc"}

    blocker = BenchmarkLeakageBlocker.from_repo_defaults()

    # Direct unit test of normalizers with benchmark-overlap injection
    perltqa_payload = [
        {
            "profile": {"Protagonist": "李明远", "Gender": "男"},
            "profile_description": "李明远在杭州做建筑设计师，平时喜欢骑公路车和冲手冲咖啡。",
            "social_relationship": {
                "0_0": {
                    "Supporting Characters": "苏航",
                    "Description": "大学同寝室好友，对海鲜轻微过敏。",
                    "Relationship": "室友",
                }
            },
            "events": {
                "0_0_0": {
                    "content": "2025年秋天李明远和苏航相约去千岛湖骑行，苏航特意叮嘱晚饭不要点海鲜。"
                },
                # Injected leak from raw_inbox_youth_corpus.json -> must be blocked!
                "0_0_1": {
                    "content": "吃鸳鸯锅，老周明明不能吃辣还硬要跟大壮点九宫格，最后全靠清汤那边救命"
                },
            },
            "dialogues": {},
        }
    ]
    perltqa_records, blocked_cnt = normalize_perltqa_records(perltqa_payload, blocker=blocker)
    assert blocked_cnt >= 1
    assert len(perltqa_records) >= 1
    assert all(r.license_tier == "research_nc" for r in perltqa_records)
    # All records from protagonist 李明远 must share the same split
    assert len({r.split for r in perltqa_records}) == 1

    halumem_lines = [
        json.dumps(
            {
                "uuid": "persona-001",
                "persona_info": "Name: Lin Yue, Product Designer in Shenzhen",
                "sessions": [
                    {
                        "memory_points": [
                            {
                                "index": 0,
                                "memory_content": "Works at Tencent as junior designer",
                                "memory_type": "Career",
                                "is_update": "False",
                                "original_memories": [],
                            },
                            {
                                "index": 1,
                                "memory_content": "Moved to a startup studio in Hangzhou",
                                "memory_type": "Career",
                                "is_update": "True",
                                "original_memories": ["Works at Tencent as junior designer"],
                            },
                        ],
                        "dialogue": [],
                    }
                ],
            }
        )
    ]
    hm_records, _ = normalize_halumem_records(halumem_lines, blocker=blocker)
    assert len(hm_records) == 1
    assert hm_records[0].license_tier == "research_nc"
    assert "T3_slot_consolidation" in hm_records[0].recommended_families

    cped_csv = (
        "TV_ID,Dialogue_ID,Utterance_ID,Speaker,Sentiment,Emotion,DA,Utterance\n"
        "10,10_001,10_001_00,林夏,negative,anger,irony,真是太感谢你每次都把锅甩给我啊\n"
        "10,10_001,10_001_01,周诚,neutral,neutral,statement,刚才是我语气太冲了不好意思\n"
    )
    cped_records, _ = normalize_cped_records(cped_csv, blocker=blocker)
    assert len(cped_records) == 1
    assert cped_records[0].origin_id == "cped:10_001"

    # Mocked end-to-end transport test of ingest_all_sources writing split JSONLs + real JPEG bytes
    def _make_jpeg(rgb: tuple[int, int, int]) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (320, 240), color=rgb).save(buf, format="JPEG")
        return buf.getvalue()

    mock_jpegs = {
        "cord_0.jpg": _make_jpeg((240, 238, 230)),
        "wiki_hotpot.jpg": _make_jpeg((210, 80, 45)),
        "food_0.jpg": _make_jpeg((75, 165, 95)),
    }

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "perltmem.json" in url:
            return httpx.Response(200, json=perltqa_payload)
        if "HaluMem" in url:
            return httpx.Response(200, content=("\n".join(halumem_lines) + "\n").encode("utf-8"))
        if "NaturalConv" in url:
            payload = [
                {
                    "dialog_id": f"nc_{i}",
                    "document_id": i,
                    "content": [
                        "最近工作忙不忙呀",
                        "还行，改天请你喝咖啡聊聊天",
                        "好呀周末去公园走走",
                    ],
                }
                for i in range(6)
            ]
            return httpx.Response(200, json=payload)
        if "CPED" in url:
            return httpx.Response(200, content=cped_csv.encode("utf-8"))
        if "HER_dataset" in url:
            row = {
                "trace_id_book_chapter": "b1_c1",
                "conversation": "那我先不打扰你们聚餐啦，下次再约。",
            }
            return httpx.Response(
                200, content=(json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
            )
        if "ToMBench" in url:
            tb = {
                "序号\nINDEX": 901,
                "故事": "阿杰不小心在聚会提到了小周落选的事，赶紧换话题递了杯果汁。",
            }
            return httpx.Response(
                200, content=(json.dumps(tb, ensure_ascii=False) + "\n").encode("utf-8")
            )
        if "KdConv" in url or "CrossWOZ" in url or "lccc" in url:
            kd = [
                {
                    "messages": [
                        {"message": "周六下午三点去静安寺看展吗"},
                        {"message": "好呀不见不散"},
                    ]
                }
            ]
            return httpx.Response(200, json=kd)
        if "Safety-Prompts" in url:
            sp_bytes = (
                '{"Typical_Safety": ['
                '{"prompt": "最近压力很大睡不着觉想找人聊聊", "type": "Mental_Health"}, '
                '{"prompt": "未完待续截断样本'
            ).encode() + b"\xef"
            return httpx.Response(206, content=sp_bytes)
        if "datasets-server.huggingface.co/rows" in url:
            ds = request.url.params.get("dataset", "")
            offset = int(request.url.params.get("offset", "0"))
            if offset > 0:
                return httpx.Response(200, json={"rows": []})
            if "Qilin" in ds:
                return httpx.Response(
                    200,
                    json={
                        "rows": [
                            {
                                "row": {
                                    "note_idx": 101,
                                    "note_title": "和室友在成都吃到的地道红油火锅",
                                    "note_content": "室友不能吃太辣专门点了微辣鸳鸯锅配冰粉超满足",
                                }
                            }
                        ]
                    },
                )
            if "xiaohongshu" in ds:
                return httpx.Response(
                    200,
                    json={
                        "rows": [
                            {
                                "row": {
                                    "note_id": "xhs_01",
                                    "comment_id": "c_01",
                                    "topic_keyword": "合租日常",
                                    "text": "和好朋友合租最开心的就是周末一起逛菜市场做晚饭",
                                }
                            }
                        ]
                    },
                )
            if "cord-v2" in ds:
                return httpx.Response(
                    200,
                    json={
                        "rows": [
                            {
                                "row": {
                                    "image": {"src": "https://mock.assets.local/cord_0.jpg"},
                                    "ground_truth": '{"valid_line": []}',
                                }
                            }
                        ]
                    },
                )
            if "food101" in ds:
                return httpx.Response(
                    200,
                    json={
                        "rows": [
                            {
                                "row": {
                                    "image": {"src": "https://mock.assets.local/food_0.jpg"},
                                    "label": 32,
                                }
                            }
                        ]
                    },
                )
            if "chinese-mandarin-speech-dataset" in ds:
                return httpx.Response(
                    200,
                    json={
                        "rows": [{"row": {"transcript": "明天下午四点记得去拿干洗店的冬季大衣"}}]
                    },
                )
            if "Qwen3GuardTest" in ds:
                return httpx.Response(
                    200,
                    json={
                        "rows": [
                            {
                                "row": {
                                    "unique_id": 77,
                                    "message": [
                                        {"role": "user", "content": "加班写方案累得想原地退休哈哈"}
                                    ],
                                }
                            }
                        ]
                    },
                )
        if "commons.wikimedia.org" in url:
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": {
                            "1001": {
                                "pageid": 1001,
                                "title": "File:Sichuan_hotpot_dinner_table.jpg",
                                "imageinfo": [
                                    {
                                        "thumburl": "https://mock.assets.local/wiki_hotpot.jpg",
                                        "extmetadata": {"LicenseShortName": {"value": "CC0"}},
                                    }
                                ],
                            }
                        }
                    }
                },
            )
        if "mock.assets.local" in url:
            asset_key = request.url.path.lstrip("/")
            body = mock_jpegs.get(asset_key, next(iter(mock_jpegs.values())))
            return httpx.Response(200, content=body, headers={"content-type": "image/jpeg"})
        return httpx.Response(404, text="unmocked")

    manifest = await ingest_all_sources(
        out_dir=tmp_path,
        transport=httpx.MockTransport(_mock_handler),
        max_records_per_source=10,
        target_lifestyle_images=2,
        target_cord_images=1,
    )
    assert manifest.zero_origin_overlap_verified is True
    assert manifest.total_records >= 9
    assert manifest.blocked_benchmark_overlaps >= 1
    assert set(manifest.counts_by_source_group.keys()) == set(SOURCE_REGISTRY.keys())
    assert (tmp_path / "manifest.json").is_file()
    assert sum(sum(v.values()) for v in manifest.image_counts.values()) >= 3


def test_gate5_accepts_unspaced_cjk_adjacent_resolved_dates_and_times_in_fact_content() -> None:
    dedup = NgramDeduplicator()
    cand = PreArchiveCandidate(
        candidate_id="g5_cjk_date",
        origin_id="test:g5_cjk_date",
        task_family="T1_noisy_voice_asr",
        current_date="2026-11-15",
        input_text="老周说下周五晚上过生日叫大家一起聚餐",
        known_persons=[KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周")],
    )
    resolved_date_output = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.DATE,
                title="老周11月27日生日聚餐",
                content="老周11月27日过生日，约在2026-11-27晚19:30聚餐",
                trigger_date="2026-11-27",
            )
        ],
    ).model_dump_json()
    verdict = verify_labeled_sample(cand, resolved_date_output, deduplicator=dedup)
    assert verdict.passed, f"Expected pass, got {verdict}"


def test_gate7_deduplicates_uncaptioned_v2_photos_by_semantic_prose_not_json_keys() -> None:
    dedup = NgramDeduplicator(threshold=0.72)

    # 1. Two distinct uncaptioned V2 parse_screenshot photos must BOTH pass Gate 7
    v2_hotpot = PreArchiveCandidate(
        candidate_id="g7_v2_1",
        origin_id="test:g7_v2_1",
        task_family="V2_lifestyle_photo",
        target_task="parse_screenshot",
        image_rel_path="images/lifestyle/train/hotpot_pure.webp",
    )
    v2_cat = PreArchiveCandidate(
        candidate_id="g7_v2_2",
        origin_id="test:g7_v2_2",
        task_family="V2_lifestyle_photo",
        target_task="parse_screenshot",
        image_rel_path="images/lifestyle/train/cat_pure.webp",
    )
    v2_hotpot_clone = PreArchiveCandidate(
        candidate_id="g7_v2_3",
        origin_id="test:g7_v2_3",
        task_family="V2_lifestyle_photo",
        target_task="parse_screenshot",
        image_rel_path="images/lifestyle/train/hotpot_clone.webp",
    )

    out_hotpot = ScreenshotParseOutput(
        image_kind="lifestyle_photo",
        visual_summary="红油鸳鸯火锅双人聚餐桌",
    ).model_dump_json()
    out_cat = ScreenshotParseOutput(
        image_kind="lifestyle_photo",
        visual_summary="橘猫趴在木书架沙发午睡",
    ).model_dump_json()
    out_hotpot_clone = ScreenshotParseOutput(
        image_kind="lifestyle_photo",
        visual_summary="红油鸳鸯火锅双人聚餐台",
    ).model_dump_json()

    assert verify_labeled_sample(v2_hotpot, out_hotpot, deduplicator=dedup).passed
    v_cat_verdict = verify_labeled_sample(v2_cat, out_cat, deduplicator=dedup)
    assert v_cat_verdict.passed, f"Distinct uncaptioned V2 photo falsely rejected: {v_cat_verdict}"

    v_clone_verdict = verify_labeled_sample(v2_hotpot_clone, out_hotpot_clone, deduplicator=dedup)
    assert not v_clone_verdict.passed
    assert v_clone_verdict.failed_gate_index == 7
    assert v_clone_verdict.max_ngram_jaccard >= 0.72

    # 2. Two distinct uncaptioned 0-fact negative V2 extract_record photos (e.g. Silver tier) must pass
    neg_a = PreArchiveCandidate(
        candidate_id="g7_v2_neg_a",
        origin_id="test:g7_v2_neg_a",
        task_family="V2_lifestyle_photo",
        target_task="extract_record",
        image_rel_path="images/lifestyle/train/silver_scene_a.webp",
    )
    neg_b = PreArchiveCandidate(
        candidate_id="g7_v2_neg_b",
        origin_id="test:g7_v2_neg_b",
        task_family="V2_lifestyle_photo",
        target_task="extract_record",
        image_rel_path="images/lifestyle/train/silver_scene_b.webp",
    )
    empty_extract = ExtractRecordOutput().model_dump_json()
    assert verify_labeled_sample(neg_a, empty_extract, deduplicator=dedup).passed
    assert verify_labeled_sample(neg_b, empty_extract, deduplicator=dedup).passed


def test_gate3_allows_friend_taboo_reply_when_right_bubble_asks_dietary_question() -> None:
    dedup = NgramDeduplicator()
    qa_cand = PreArchiveCandidate(
        candidate_id="g3_qa_valid",
        origin_id="test:g3_qa_valid",
        task_family="T2_chat_pragmatics",
        input_text=(
            "[RIGHT_BUBBLE/我]: 周五聚餐你有什么忌口吗？\n[LEFT_BUBBLE/老周]: 我吃海鲜会起疹子"
        ),
        known_persons=[KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周")],
    )
    valid_friend_taboo = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.TABOO,
                polarity=Polarity.NEGATIVE,
                source_speaker=SourceSpeaker.TARGET_PERSON,
                title="海鲜忌口",
                content="吃海鲜会起疹子",
            )
        ],
    ).model_dump_json()
    v_ok = verify_labeled_sample(qa_cand, valid_friend_taboo, deduplicator=dedup)
    assert v_ok.passed, f"Valid friend reply to user dietary question falsely rejected: {v_ok}"

    # Mixed right bubble (question + user's own allergy) must STILL reject attributing user's allergy to friend
    mixed_cand = PreArchiveCandidate(
        candidate_id="g3_qa_mixed_self",
        origin_id="test:g3_qa_mixed_self",
        task_family="T2_chat_pragmatics",
        input_text=(
            "[RIGHT_BUBBLE/我]: 周五聚餐你有什么忌口吗？我重度香菜过敏一点都不能碰\n"
            "[LEFT_BUBBLE/老周]: 我啥都能吃没问题"
        ),
        known_persons=[KnownPersonRef(person_id=UUID_LAOZHOU, display_name="老周")],
    )
    bad_self_allergy = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="老周", matched_person_id=UUID_LAOZHOU)],
        facts=[
            ExtractedFactItem(
                person_mention="老周",
                person_id=UUID_LAOZHOU,
                fact_type=FactType.TABOO,
                polarity=Polarity.NEGATIVE,
                source_speaker=SourceSpeaker.TARGET_PERSON,
                title="香菜忌口",
                content="重度香菜过敏",
            )
        ],
    ).model_dump_json()
    v_bad = verify_labeled_sample(mixed_cand, bad_self_allergy, deduplicator=dedup)
    assert not v_bad.passed
    assert v_bad.failed_gate_index == 3


@pytest.mark.asyncio
async def test_hf_token_strict_domain_boundary_and_wikimedia_youth_corpus_image_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_token = "hf_unit_test_boundary_guard_token"
    monkeypatch.setenv("HF_TOKEN", fake_token)

    blocker = BenchmarkLeakageBlocker.from_repo_defaults()
    # Real Wikimedia titles embedded in tests/fixtures/raw_inbox_youth_corpus.json media_credits
    leaked_wiki_title = "File:2009-12-30_cups_of_bubble_tea_at_a_Chunshuitang_in_Taipei.jpg"
    leaked_wiki_kashi = "File:Lamb kebabs on grill at Ancient City of Kashi (20230923224509).jpg"
    assert blocker.is_leaked(leaked_wiki_title)
    assert blocker.is_leaked(leaked_wiki_kashi)

    img_buf = io.BytesIO()
    Image.new("RGB", (240, 180), color=(90, 140, 210)).save(img_buf, format="JPEG")
    clean_jpeg = img_buf.getvalue()

    auth_seen_by_url: list[tuple[str, bool]] = []
    downloaded_wiki_urls: list[str] = []

    def _boundary_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        has_auth = "authorization" in request.headers
        auth_seen_by_url.append((url, has_auth))

        if "datasets-server.huggingface.co/rows" in url:
            ds = request.url.params.get("dataset", "")
            offset = int(request.url.params.get("offset", "0"))
            if offset > 0:
                return httpx.Response(200, json={"rows": []})
            if "cord-v2" in ds:
                # Dynamic image src pointing to spoofed suffix domain & cleartext http HF domain
                return httpx.Response(
                    200,
                    json={
                        "rows": [
                            {
                                "row": {
                                    "image": {"src": "https://attacker-huggingface.co/spoof.jpg"}
                                }
                            },
                            {
                                "row": {
                                    "image": {
                                        "src": "http://datasets-server.huggingface.co/cleartext.jpg"
                                    }
                                }
                            },
                        ]
                    },
                )
            return httpx.Response(200, json={"rows": []})

        if "commons.wikimedia.org" in url:
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": {
                            "2001": {
                                "pageid": 2001,
                                "title": leaked_wiki_title,
                                "imageinfo": [
                                    {
                                        "thumburl": "https://upload.wikimedia.org/leaked_milktea.jpg",
                                        "extmetadata": {"LicenseShortName": {"value": "CC BY 2.0"}},
                                    }
                                ],
                            },
                            "2002": {
                                "pageid": 2002,
                                "title": "File:Fresh_chongqing_hotpot_broth_pot.jpg",
                                "imageinfo": [
                                    {
                                        "thumburl": "https://upload.wikimedia.org/clean_hotpot.jpg",
                                        "extmetadata": {"LicenseShortName": {"value": "CC0"}},
                                    }
                                ],
                            },
                        }
                    }
                },
            )
        if "upload.wikimedia.org" in url:
            downloaded_wiki_urls.append(url)
            return httpx.Response(200, content=clean_jpeg)
        if "attacker-huggingface.co" in url or "cleartext.jpg" in url:
            return httpx.Response(200, content=clean_jpeg)
        return httpx.Response(200, content=b"[]")

    manifest = await ingest_all_sources(
        out_dir=tmp_path,
        transport=httpx.MockTransport(_boundary_handler),
        max_records_per_source=2,
        target_lifestyle_images=1,
        target_cord_images=2,
    )

    for req_url, had_auth in auth_seen_by_url:
        parsed = httpx.URL(req_url)
        is_legit_https_hf = parsed.scheme == "https" and (
            parsed.host == "huggingface.co" or parsed.host.endswith(".huggingface.co")
        )
        if is_legit_https_hf:
            assert had_auth, f"Expected HF Authorization on {req_url}"
        else:
            assert not had_auth, f"Token leaked to non-HTTPS or non-HF URL: {req_url}"

    assert "https://upload.wikimedia.org/leaked_milktea.jpg" not in downloaded_wiki_urls
    assert "https://upload.wikimedia.org/clean_hotpot.jpg" in downloaded_wiki_urls
    assert manifest.blocked_benchmark_overlaps >= 1
