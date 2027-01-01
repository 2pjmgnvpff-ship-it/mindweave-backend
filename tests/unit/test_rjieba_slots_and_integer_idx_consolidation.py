"""Unit tests for Task 6: GIL-free `rjieba.tag` topic extraction, `Memobase`-inspired
`(topic, sub_topic)` profile slots with `Supermemory` 14/30-day dynamic aging, and
`Graphiti/Mem0` 4-timestamp integer-index (`0..K-1`) semantic consolidation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import rjieba

from mindweave.core.ids import new_id
from mindweave.modules.memory.domain.bitemporal import (
    ExistingFactSnapshot,
    NewFactCandidate,
    detect_polarity_flip,
    extract_topic_tokens,
    find_facts_to_supersede,
)
from mindweave.modules.memory.domain.consolidation import (
    ConsolidationAction,
    build_indexed_fact_candidates,
    evaluate_consolidation_plan,
    format_indexed_candidates_for_prompt,
    plan_semantic_consolidation,
    resolve_integer_supersession_patches,
)
from mindweave.modules.memory.domain.profile_slots import (
    PROFILE_SLOT_REGISTRY,
    ProfileSlotEntry,
    ProfileSlotKey,
    classify_fact_profile_slot,
    partition_slots_for_glance_and_history,
)
from mindweave.shared.enums import FactType, Polarity, TimeStatus


def test_rjieba_topic_extraction_filters_carriers_without_global_dict_mutation() -> None:
    # Ensure secret tenant names are NOT added to the global rjieba singleton
    secret_tenant_name = "欧阳玄烨私密名"
    before_has = rjieba.has_word(secret_tenant_name)

    t_strawberry = extract_topic_tokens("超级喜欢吃草莓")
    t_cilantro = extract_topic_tokens("现在不喜欢吃香菜")
    t_matcha_pos = extract_topic_tokens("喜欢吃抹茶甜点")
    t_matcha_neg = extract_topic_tokens("其实对抹茶严重过敏，不能吃抹茶")
    t_eng = extract_topic_tokens(f"{secret_tenant_name}目前在ByteDance做AI产品")

    assert rjieba.has_word(secret_tenant_name) is before_has
    assert "草莓" in t_strawberry
    assert "香菜" in t_cilantro
    assert t_strawberry.isdisjoint(t_cilantro)
    assert "喜欢" not in t_strawberry
    assert "过敏" not in t_matcha_neg
    assert "抹茶" in (t_matcha_pos & t_matcha_neg)
    assert "bytedance" in t_eng


def test_profile_slot_registry_covers_all_eight_typed_slots_and_aging() -> None:
    expected_keys = {
        "dietary::allergy",
        "dietary::preference",
        "career::employer",
        "location::city",
        "boundary::line",
        "date::milestone",
        "state::recent_mood",
        "state::health_note",
    }
    assert expected_keys.issubset(set(PROFILE_SLOT_REGISTRY.keys()))

    assert PROFILE_SLOT_REGISTRY[ProfileSlotKey.CAREER_EMPLOYER].is_single_valued_exclusive is True
    assert PROFILE_SLOT_REGISTRY[ProfileSlotKey.LOCATION_CITY].is_single_valued_exclusive is True
    assert PROFILE_SLOT_REGISTRY[ProfileSlotKey.DIETARY_ALLERGY].is_single_valued_exclusive is False
    assert PROFILE_SLOT_REGISTRY[ProfileSlotKey.STATE_RECENT_MOOD].ttl_days == 14
    assert PROFILE_SLOT_REGISTRY[ProfileSlotKey.STATE_HEALTH_NOTE].ttl_days == 30

    t0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    person_id = new_id()

    allergy_slot = ProfileSlotEntry(
        fact_id=new_id(),
        person_id=person_id,
        topic="dietary",
        sub_topic="allergy",
        value="芒果严重过敏",
        valid_at=t0,
        created_at=t0,
    )
    mood_slot = ProfileSlotEntry(
        fact_id=new_id(),
        person_id=person_id,
        topic="state",
        sub_topic="recent_mood",
        value="昨晚加班失眠情绪低落",
        valid_at=t0,
        created_at=t0,
    )
    health_slot = ProfileSlotEntry(
        fact_id=new_id(),
        person_id=person_id,
        topic="state",
        sub_topic="health_note",
        value="上周拔了智齿脸肿",
        valid_at=t0,
        created_at=t0,
    )

    # Day 10: all 3 active in Glance Strip
    day_10 = t0 + timedelta(days=10)
    assert allergy_slot.is_active_for_glance_strip(day_10) is True
    assert mood_slot.is_active_for_glance_strip(day_10) is True
    assert health_slot.is_active_for_glance_strip(day_10) is True

    # Day 15: recent_mood (ttl=14d) ages out of Glance Strip, health_note (ttl=30d) & allergy stay
    day_15 = t0 + timedelta(days=15)
    assert allergy_slot.is_active_for_glance_strip(day_15) is True
    assert mood_slot.is_active_for_glance_strip(day_15) is False
    assert mood_slot.is_historical_archive_intact is True
    assert health_slot.is_active_for_glance_strip(day_15) is True

    glance_15, archive_15 = partition_slots_for_glance_and_history(
        [allergy_slot, mood_slot, health_slot],
        now=day_15,
    )
    assert [s.slot_key for s in glance_15] == ["dietary::allergy", "state::health_note"]
    assert [s.slot_key for s in archive_15] == ["state::recent_mood"]

    # Day 35: health_note (ttl=30d) also ages out into archive; static allergy never expires
    day_35 = t0 + timedelta(days=35)
    assert allergy_slot.is_active_for_glance_strip(day_35) is True
    assert health_slot.is_active_for_glance_strip(day_35) is False


def test_classify_fact_profile_slot_maps_chinese_facts_deterministically() -> None:
    s_emp1 = classify_fact_profile_slot("在字节做产品", fact_type=FactType.NOTE)
    s_emp2 = classify_fact_profile_slot("跳槽去小红书做增长", fact_type=FactType.EVENT)
    s_city = classify_fact_profile_slot("搬去杭州定居了", fact_type=FactType.EVENT)
    s_allergy = classify_fact_profile_slot("查出痛风禁高嘌呤", fact_type=FactType.TABOO)
    s_pref = classify_fact_profile_slot("爱吃生腌海鲜", fact_type=FactType.PREFERENCE)
    s_bound = classify_fact_profile_slot("千万别在聚会上提她前任", fact_type=FactType.TABOO)
    s_date = classify_fact_profile_slot("生日是11月20日", fact_type=FactType.DATE)
    s_mood = classify_fact_profile_slot("昨晚失眠心情特别低落", fact_type=FactType.NOTE)
    s_health = classify_fact_profile_slot("最近感冒发烧在吃消炎药", fact_type=FactType.NOTE)

    assert s_emp1 is not None and s_emp1.slot_key == ProfileSlotKey.CAREER_EMPLOYER
    assert s_emp2 is not None and s_emp2.slot_key == ProfileSlotKey.CAREER_EMPLOYER
    assert s_city is not None and s_city.slot_key == ProfileSlotKey.LOCATION_CITY
    assert s_allergy is not None and s_allergy.slot_key == ProfileSlotKey.DIETARY_ALLERGY
    assert s_pref is not None and s_pref.slot_key == ProfileSlotKey.DIETARY_PREFERENCE
    assert s_bound is not None and s_bound.slot_key == ProfileSlotKey.BOUNDARY_LINE
    assert s_date is not None and s_date.slot_key == ProfileSlotKey.DATE_MILESTONE
    assert s_mood is not None and s_mood.slot_key == ProfileSlotKey.STATE_RECENT_MOOD
    assert s_health is not None and s_health.slot_key == ProfileSlotKey.STATE_HEALTH_NOTE


def test_zero_lexical_overlap_single_valued_slot_supersession_career_and_city() -> None:
    user_id = new_id()
    person_id = new_id()
    t_old = datetime(2026, 6, 1, 9, 0, 0, tzinfo=UTC)
    t_now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)

    old_job = ExistingFactSnapshot(
        id=new_id(),
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.NOTE,
        polarity=Polarity.NEUTRAL,
        content="在字节做产品",
    )
    old_city = ExistingFactSnapshot(
        id=new_id(),
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.NOTE,
        polarity=Polarity.NEUTRAL,
        content="目前常驻上海",
    )
    unrelated_hobby = ExistingFactSnapshot(
        id=new_id(),
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.PREFERENCE,
        polarity=Polarity.POSITIVE,
        content="周末喜欢打网球",
    )

    new_job_id = new_id()
    new_job_cand = NewFactCandidate(
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.EVENT,
        polarity=Polarity.NEUTRAL,
        content="跳槽去小红书做增长",
        new_fact_id=new_job_id,
    )

    # Zero lexical token overlap between "字节/产品" and "小红书/增长", yet single-valued slot supersedes!
    assert extract_topic_tokens(old_job.content).isdisjoint(
        extract_topic_tokens(new_job_cand.content)
    )

    patches = plan_semantic_consolidation(
        [old_job, old_city, unrelated_hobby],
        new_job_cand,
        now=t_now,
        effective_valid_at=t_now,
        existing_valid_at_map={old_job.id: t_old},
        existing_created_at_map={old_job.id: t_old},
    )
    assert len(patches) == 1
    patch = patches[0]
    assert patch.superseded_fact_id == old_job.id
    assert patch.superseded_by_id == new_job_id
    assert patch.time_status is TimeStatus.PAST
    assert patch.valid_at == t_old
    assert patch.created_at == t_old
    assert patch.invalid_at == t_now
    assert patch.expired_at == t_now
    assert patch.slot_key == ProfileSlotKey.CAREER_EMPLOYER

    # Also verify bitemporal.find_facts_to_supersede catches single-valued exclusive slot replacement
    bt_patches = find_facts_to_supersede(
        [old_job, old_city, unrelated_hobby], new_job_cand, now=t_now
    )
    assert [p.superseded_fact_id for p in bt_patches] == [old_job.id]
    assert bt_patches[0].time_status is TimeStatus.PAST


def test_dietary_contraindication_gout_supersedes_raw_marinated_seafood_preference() -> None:
    user_id = new_id()
    person_id = new_id()
    t_now = datetime(2026, 12, 24, 15, 0, 0, tzinfo=UTC)

    seafood_pref = ExistingFactSnapshot(
        id=new_id(),
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.PREFERENCE,
        polarity=Polarity.POSITIVE,
        content="爱吃生腌海鲜",
    )
    tennis_pref = ExistingFactSnapshot(
        id=new_id(),
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.PREFERENCE,
        polarity=Polarity.POSITIVE,
        content="喜欢看科幻电影",
    )
    gout_taboo = NewFactCandidate(
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.TABOO,
        polarity=Polarity.NEGATIVE,
        content="查出痛风禁高嘌呤",
        new_fact_id=new_id(),
    )

    plan = evaluate_consolidation_plan(
        [seafood_pref, tennis_pref],
        gout_taboo,
        now=t_now,
    )
    assert plan.action is ConsolidationAction.SUPERSEDE
    assert seafood_pref.id in plan.dietary_safety_conflicts
    assert [p.superseded_fact_id for p in plan.patches] == [seafood_pref.id]
    assert plan.patches[0].time_status is TimeStatus.PAST

    # Polarity flip detector also flags the dietary safety reversal for GatePolicy awareness
    assert detect_polarity_flip([seafood_pref, tennis_pref], gout_taboo) is True


def test_contiguous_integer_index_mapping_blocks_uuid_hallucination() -> None:
    user_id = new_id()
    person_id = new_id()
    other_person_id = new_id()
    t_now = datetime(2026, 12, 24, 18, 0, 0, tzinfo=UTC)

    f0 = ExistingFactSnapshot(
        id=new_id(),
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.PREFERENCE,
        polarity=Polarity.POSITIVE,
        content="平时只喝全糖珍珠奶茶",
    )
    f1 = ExistingFactSnapshot(
        id=new_id(),
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.WISH,
        polarity=Polarity.POSITIVE,
        content="想买富士相机",
    )
    f_other = ExistingFactSnapshot(
        id=new_id(),
        user_id=user_id,
        person_id=other_person_id,
        fact_type=FactType.PREFERENCE,
        polarity=Polarity.POSITIVE,
        content="另一个人的事实",
    )

    indexed = build_indexed_fact_candidates([f0, f1, f_other], person_id=person_id)
    assert [c.index for c in indexed] == [0, 1]
    assert [c.fact_id for c in indexed] == [f0.id, f1.id]

    rendered = format_indexed_candidates_for_prompt(indexed)
    assert "[0]" in rendered and "[1]" in rendered
    # Prompt candidate list NEVER exposes raw UUIDs for the small LLM to mistype!
    assert str(f0.id) not in rendered
    assert str(f1.id) not in rendered

    new_fact_id = new_id()
    # Even if LLM outputs duplicate or out-of-range indices [-1, 0, 0, 99], only valid 0..K-1 resolve!
    patches = resolve_integer_supersession_patches(
        [-1, 0, 0, 99],
        indexed,
        new_fact_id=new_fact_id,
        now=t_now,
    )
    assert len(patches) == 1
    assert patches[0].superseded_fact_id == f0.id
    assert patches[0].superseded_by_id == new_fact_id
    assert patches[0].time_status is TimeStatus.PAST


def test_consolidate_memory_prompt_exists_with_frontmatter_and_integer_index_rule() -> None:
    prompt_path = Path(__file__).resolve().parents[2] / "prompts" / "consolidate_memory.md"
    assert prompt_path.is_file()
    text = prompt_path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "id: consolidate_memory" in text
    assert "superseded_indices" in text
    assert "0..K-1" in text or "整数下标" in text or "整数索引" in text


def test_same_polarity_taboo_and_negative_preference_sharing_person_name_never_supersede() -> None:
    user_id = new_id()
    person_id = new_id()
    same_capture_id = new_id()
    t_now = datetime(2027, 1, 1, 14, 36, 21, tzinfo=UTC)

    cilantro_taboo = ExistingFactSnapshot(
        id=new_id(),
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.TABOO,
        polarity=Polarity.NEGATIVE,
        content="小鹿一点香菜都不吃，撸串时差点被老板撒上香菜。",
        capture_id=same_capture_id,
    )
    quit_ice_pref = NewFactCandidate(
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.PREFERENCE,
        polarity=Polarity.NEGATIVE,
        content="小鹿最近把冰饮戒了。",
        new_fact_id=new_id(),
        capture_id=same_capture_id,
    )

    # Both are negative dietary restrictions (TABOO vs negative PREFERENCE) sharing only "小鹿";
    # neither across captures nor within the same capture_id may quit_ice_pref supersede cilantro_taboo!
    assert detect_polarity_flip([cilantro_taboo], quit_ice_pref) is False
    assert find_facts_to_supersede([cilantro_taboo], quit_ice_pref, now=t_now) == []

    # Even across different captures (capture_id=None), two NEGATIVE dietary restrictions must coexist!
    cilantro_prev = ExistingFactSnapshot(
        id=new_id(),
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.TABOO,
        polarity=Polarity.NEGATIVE,
        content="小鹿一点香菜都不吃。",
    )
    quit_ice_later = NewFactCandidate(
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.PREFERENCE,
        polarity=Polarity.NEGATIVE,
        content="小鹿最近把冰饮戒了。",
        new_fact_id=new_id(),
    )
    assert detect_polarity_flip([cilantro_prev], quit_ice_later) is False
    assert find_facts_to_supersede([cilantro_prev], quit_ice_later, now=t_now) == []

    # Conversely, a true POSITIVE preference -> NEGATIVE taboo on the same food item MUST still supersede!
    loved_cilantro = ExistingFactSnapshot(
        id=new_id(),
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.PREFERENCE,
        polarity=Polarity.POSITIVE,
        content="平时很爱吃香菜",
    )
    now_taboo_cilantro = NewFactCandidate(
        user_id=user_id,
        person_id=person_id,
        fact_type=FactType.TABOO,
        polarity=Polarity.NEGATIVE,
        content="现在一点香菜都不吃",
        new_fact_id=new_id(),
    )
    assert detect_polarity_flip([loved_cilantro], now_taboo_cilantro) is True
    patches = find_facts_to_supersede([loved_cilantro], now_taboo_cilantro, now=t_now)
    assert [p.superseded_fact_id for p in patches] == [loved_cilantro.id]
