"""Unit tests for Task 8: `EphemeralHybridRetriever` (`rjieba` + per-request `ahocorasick_rs`
`LeftmostLongest` + zero-NumPy `BM25+` + `memU` L2->L1 rollup), `pypinyin` + `rapidfuzz`
Priority-3b homophone/fuzzy disambiguation, `highlighter.py` SIMD upgrade, and
`feedback_learner.py` alias self-learning + `O(1)` zero-re-encryption person merge."""

from __future__ import annotations

import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import bm25s.scoring
import pytest
import rjieba

from mindweave.ai.schemas.contracts import KnownPersonRef
from mindweave.core.crypto import EnvelopeCipher, EnvKekProvider
from mindweave.core.ids import new_id
from mindweave.modules.capture.domain.highlighter import build_transcript_html
from mindweave.modules.capture.domain.routing import (
    CandidateHint,
    KnownPersonProfile,
    clause_mentions_multiple_known_people,
    resolve_mention_for_fact,
)
from mindweave.modules.memory.domain.ephemeral_retriever import (
    DecryptedMemoryChildSlice,
    DecryptedMemorySlice,
    EphemeralHybridRetriever,
    build_person_alias_automaton,
    rollup_l2_to_l1_scores,
)
from mindweave.modules.people.application.entity_resolver import EntityResolver
from mindweave.modules.people.application.feedback_learner import (
    compute_updated_alias_affinities,
    decrypt_alias_affinities,
    encrypt_alias_affinities,
    plan_zero_reencrypt_person_merge,
)
from mindweave.shared.enums import PersonState, RouteMode, Tier
from mindweave.shared.scopes import UserScope


def test_bm25plus_zero_numpy_matches_bm25s_scoring_and_memu_l2_l1_rollup() -> None:
    retriever = EphemeralHybridRetriever(k1=1.5, b=0.75, delta=1.0, idf_smoothing=0.5)
    docs = [
        ["海鲜", "过敏", "生腌"],
        ["喜欢", "网球", "周末", "运动"],
        ["海鲜", "火锅", "啤酒", "夜宵"],
    ]
    query = ["海鲜", "过敏"]
    scores = retriever.score_bm25_plus_corpus(query, docs)

    # Verify exact numerical parity on matching terms against bm25s.scoring reference formulas
    n_docs = len(docs)
    avg_dl = sum(len(d) for d in docs) / n_docs
    df_seafood = 2
    df_allergy = 1
    expected_doc0 = bm25s.scoring._score_idf_bm25l(
        df_seafood, n_docs
    ) * bm25s.scoring._score_tfc_bm25plus(1, len(docs[0]), avg_dl, 1.5, 0.75, 1.0) + (
        bm25s.scoring._score_idf_bm25l(df_allergy, n_docs)
        * bm25s.scoring._score_tfc_bm25plus(1, len(docs[0]), avg_dl, 1.5, 0.75, 1.0)
    )
    expected_doc2 = bm25s.scoring._score_idf_bm25l(
        df_seafood, n_docs
    ) * bm25s.scoring._score_tfc_bm25plus(1, len(docs[2]), avg_dl, 1.5, 0.75, 1.0)

    assert scores[0] == pytest.approx(expected_doc0, rel=1e-6)
    assert scores[1] == 0.0
    assert scores[2] == pytest.approx(expected_doc2, rel=1e-6)

    # Verify memU L2->L1 child-to-parent rollup: max + 0.25 * sum_rest
    rolled = rollup_l2_to_l1_scores([4.0, 2.0, 1.2, 0.0], alpha=0.25)
    assert rolled == pytest.approx(4.0 + 0.25 * (2.0 + 1.2))


def test_50_friend_ephemeral_circle_retrieval_budget_speed_and_zero_tenant_bleed() -> None:
    retriever = EphemeralHybridRetriever()
    secret_name_a = "慕容云海私密友"
    assert rjieba.has_word(secret_name_a) is False

    manzi_id = new_id()
    laozhou_id = new_id()
    aning_id = new_id()

    slices: list[DecryptedMemorySlice] = [
        DecryptedMemorySlice(
            record_id=new_id(),
            person_id=manzi_id,
            person_name="满子",
            text="满子严重芒果过敏，碰到芒果甜品喉咙会起疹子",
            slot_key="dietary::allergy",
            is_taboo_or_allergy=True,
        ),
        DecryptedMemorySlice(
            record_id=new_id(),
            person_id=laozhou_id,
            person_name="老周",
            text="老周体检报告",
            children=(
                DecryptedMemoryChildSlice(child_id="c1", text="平时爱吃东北烧烤牛板筋"),
                DecryptedMemoryChildSlice(child_id="c2", text="上周体检转氨酶偏高医生让戒酒三个月"),
            ),
            slot_key="dietary::allergy",
            is_taboo_or_allergy=True,
        ),
        DecryptedMemorySlice(
            record_id=new_id(),
            person_id=aning_id,
            person_name="阿宁",
            text="阿宁去年查出痛风，严禁吃生腌海鲜和高嘌呤浓汤",
            slot_key="dietary::allergy",
            is_taboo_or_allergy=True,
        ),
    ]

    person_aliases: dict[str, str] = {
        "满子": str(manzi_id),
        "老周": str(laozhou_id),
        "阿宁": str(aning_id),
        secret_name_a: str(new_id()),
    }

    # Populate 47 additional friends (total ~250 decrypted records across 50 friends)
    for idx in range(47):
        fid = new_id()
        fname = f"好友{idx:02d}"
        person_aliases[fname] = str(fid)
        for r_idx in range(5):
            slices.append(
                DecryptedMemorySlice(
                    record_id=new_id(),
                    person_id=fid,
                    person_name=fname,
                    text=f"{fname}的第{r_idx}条日常旅行读书摄影随手记备忘录内容，周末去公园散步看展喝美式咖啡",
                )
            )

    automaton, patterns, alias_to_pids = build_person_alias_automaton(person_aliases)
    query = "周末叫满子、老周、阿宁聚餐，点菜有什么过敏忌口和戒酒要注意？"

    # Warm-up rjieba static dict once, then time pure in-RAM retrieval over 50 friends
    _ = retriever.rank_across_circle(
        query,
        slices[:5],
        alias_automaton=automaton,
        alias_patterns=patterns,
        alias_to_person_ids=alias_to_pids,
        token_budget=3500,
    )

    timings_ms: list[float] = []
    ranked = []
    for _ in range(5):
        t_start = time.perf_counter()
        ranked = retriever.rank_across_circle(
            query,
            slices,
            alias_automaton=automaton,
            alias_patterns=patterns,
            alias_to_person_ids=alias_to_pids,
            token_budget=3500,
        )
        timings_ms.append((time.perf_counter() - t_start) * 1000.0)
    elapsed_ms = min(timings_ms)

    # Global rjieba dictionary MUST remain 100% unmutated by tenant friend names!
    assert rjieba.has_word(secret_name_a) is False

    # Top-3 results MUST recall all 3 named friends' critical taboos/allergies
    top3_pids = {str(r.slice.person_id) for r in ranked[:3]}
    assert top3_pids == {str(manzi_id), str(laozhou_id), str(aning_id)}

    # Token budget strictly capped below 3,500 tokens and latency ultra-fast in RAM
    total_tokens = sum(r.estimated_tokens for r in ranked)
    assert total_tokens <= 3500
    assert elapsed_ms < 5.0


def test_simd_highlighter_and_clause_multi_person_leftmost_longest() -> None:
    raw = '😀今天遇到林晓涵和林晓，还聊了<script>alert("x")</script>'
    rendered = build_transcript_html(raw, ["林晓", "林晓涵"])
    assert "<mark>林晓涵</mark>和<mark>林晓</mark>" in rendered
    assert "<script>" not in rendered

    # `clause_mentions_multiple_known_people` must NOT count "林晓涵" as both "林晓" and "林晓涵"!
    p_short = KnownPersonProfile(person_id=new_id(), display_name="林晓")
    p_long = KnownPersonProfile(person_id=new_id(), display_name="林晓涵")
    assert clause_mentions_multiple_known_people("林晓涵不吃香菜", [p_short, p_long]) is False
    assert (
        clause_mentions_multiple_known_people("林晓涵和林晓都不吃香菜", [p_short, p_long]) is True
    )


@pytest.mark.asyncio
async def test_priority_3b_homophone_and_jarowinkler_disambiguation_blocks_duplicate_provisional() -> (
    None
):
    lin_xiao_id = new_id()
    kristin_id = new_id()
    known_profiles = [
        KnownPersonProfile(person_id=lin_xiao_id, display_name="林晓", tier=Tier.GOLD),
        KnownPersonProfile(person_id=kristin_id, display_name="Kristin", tier=Tier.CRYSTAL),
    ]

    # 1. Pure domain `routing.resolve_mention_for_fact`: ASR homophone "林筱" (even with LLM is_new_person=True!)
    # MUST hold for PERSON_DISAMBIGUATION (`matched_person_id=None`, `candidate_person_ids=(lin_xiao_id,)`, `is_new_person=False`)
    res_homophone = resolve_mention_for_fact(
        mention="林筱",
        fact_person_id_hint=None,
        fact_content="喜欢喝桂花拿铁",
        full_transcript="林筱喜欢喝桂花拿铁",
        route_mode=RouteMode.GLOBAL,
        scoped_person_id=None,
        known_people=known_profiles,
        candidate_hints=(CandidateHint(mention="林筱", is_new_person=True, confidence=0.91),),
    )
    assert res_homophone.is_new_person is False
    assert res_homophone.matched_person_id is None
    assert res_homophone.candidate_person_ids == (lin_xiao_id,)

    # 2. Fuzzy JaroWinkler >= 0.90 ("Kristen" vs "Kristin") -> also holds in disambiguation
    res_fuzzy = resolve_mention_for_fact(
        mention="Kristen",
        fact_person_id_hint=None,
        fact_content="下周回上海",
        full_transcript="Kristen下周回上海",
        route_mode=RouteMode.GLOBAL,
        scoped_person_id=None,
        known_people=known_profiles,
    )
    assert res_fuzzy.is_new_person is False
    assert res_fuzzy.matched_person_id is None
    assert res_fuzzy.candidate_person_ids == (kristin_id,)

    # 3. Distinct new person ("王总", "张磊" vs "张伟") does NOT false-positive -> creates provisional
    zhang_wei = KnownPersonProfile(person_id=new_id(), display_name="张伟", tier=Tier.CRYSTAL)
    res_distinct = resolve_mention_for_fact(
        mention="张磊",
        fact_person_id_hint=None,
        fact_content="喜欢打羽毛球",
        full_transcript="张磊喜欢打羽毛球",
        route_mode=RouteMode.GLOBAL,
        scoped_person_id=None,
        known_people=[*known_profiles, zhang_wei],
    )
    assert res_distinct.is_new_person is True

    # 4. Application-layer `EntityResolver.resolve`: verify Priority-3b intercepts "林筱" before Priority-4 provisional creation
    kek = EnvKekProvider(kek_hex="22" * 32, kek_id="kek-test-v1")
    cipher = EnvelopeCipher(kek)
    user_id = new_id()
    scope = UserScope(user_id=user_id)
    wrapped, kek_id = cipher.generate_wrapped_dek(user_id)
    dek = cipher.load_dek(user_id=user_id, wrapped_dek=wrapped, kek_id=kek_id)

    resolver = EntityResolver(cipher)
    fake_session = MagicMock()
    # Mock blind index & state map queries on fake_session
    scalars_result = MagicMock()
    scalars_result.all.return_value = []
    exec_result = MagicMock()
    exec_result.all.return_value = [
        (lin_xiao_id, PersonState.ACTIVE.value),
        (kristin_id, PersonState.ACTIVE.value),
    ]
    fake_session.scalars = AsyncMock(return_value=scalars_result)
    fake_session.execute = AsyncMock(return_value=exec_result)

    known_refs = [
        KnownPersonRef(
            person_id=lin_xiao_id,
            display_name="林晓",
            aliases=["林晓"],
            tier=Tier.GOLD,
            role_tag="大学室友",
        ),
        KnownPersonRef(
            person_id=kristin_id,
            display_name="Kristin",
            aliases=["Kristin"],
            tier=Tier.CRYSTAL,
            role_tag="设计师",
        ),
    ]

    er_out = await resolver.resolve(
        fake_session,
        scope,
        dek,
        mention="林筱",
        clause_text="林筱对花生过敏",
        route_mode=RouteMode.GLOBAL,
        known_persons=known_refs,
    )
    assert er_out.ambiguous is True
    assert er_out.is_new_person is False
    assert er_out.person_id is None
    assert er_out.candidate_person_ids == [lin_xiao_id]
    assert er_out.matched_via == "homophone_fuzzy"


def test_alias_reassignment_self_learning_and_o1_zero_reencrypt_person_merge() -> None:
    kek = EnvKekProvider(kek_hex="33" * 32, kek_id="kek-test-v1")
    cipher = EnvelopeCipher(kek)
    user_id = new_id()
    source_pid = new_id()
    target_pid = new_id()
    wrapped, kek_id = cipher.generate_wrapped_dek(user_id)
    dek = cipher.load_dek(user_id=user_id, wrapped_dek=wrapped, kek_id=kek_id)

    # 1. Alias reassignment ("老陈" -> 陈屿) boosts affinity monotonically and encrypts via user DEK
    aff_1 = compute_updated_alias_affinities({}, "老陈")
    aff_2 = compute_updated_alias_affinities(aff_1, "老陈")
    assert aff_2["老陈"] > aff_1["老陈"] > 1.0

    ct_aff = encrypt_alias_affinities(
        cipher,
        dek,
        user_id=user_id,
        person_id=target_pid,
        affinities=aff_2,
    )
    assert "老陈".encode() not in ct_aff
    dec_aff = decrypt_alias_affinities(
        cipher,
        dek,
        ct_aff,
        user_id=user_id,
        person_id=target_pid,
    )
    assert dec_aff == aff_2

    # 2. atomic-crm O(1) duplicate-person merge plan: ADR-009 AAD binds (user_id, table, column, row_id)
    # WITHOUT person_id, so child ciphertexts decrypt identically after O(1) person_id pointer update!
    rec_id = new_id()
    fact_id = new_id()
    rec_ct = cipher.encrypt_str(
        dek,
        "老陈说下周带普洱过来",
        user_id=user_id,
        table="records",
        column="body_enc",
        row_id=rec_id,
    )
    fact_ct = cipher.encrypt_str(
        dek,
        "只喝熟普洱",
        user_id=user_id,
        table="facts",
        column="content_enc",
        row_id=fact_id,
    )

    merge_plan = plan_zero_reencrypt_person_merge(
        user_id=user_id,
        source_person_id=source_pid,
        target_person_id=target_pid,
        record_ids=(rec_id,),
        fact_ids=(fact_id,),
    )
    assert merge_plan.ciphertexts_reencrypted == 0
    assert "records" in merge_plan.pointer_update_tables
    assert "facts" in merge_plan.pointer_update_tables
    assert (
        merge_plan.verify_child_ciphertext_unchanged(
            cipher,
            dek,
            rec_ct,
            table="records",
            column="body_enc",
            row_id=rec_id,
        )
        == "老陈说下周带普洱过来"
    )
    assert (
        merge_plan.verify_child_ciphertext_unchanged(
            cipher,
            dek,
            fact_ct,
            table="facts",
            column="content_enc",
            row_id=fact_id,
        )
        == "只喝熟普洱"
    )
    assert merge_plan.executed_at is None or isinstance(merge_plan.executed_at, datetime)
