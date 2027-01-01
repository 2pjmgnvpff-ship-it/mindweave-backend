"""Unit tests for the 36-case Organ-1 v2 colloquial multi-person zero-regex benchmark & Gate-7 harness."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from evals.run_organ1_v2_colloquial_eval import (
    DEFAULT_COLLOQUIAL_V2_CASES_PATH,
    REQUIRED_SLICE_QUOTAS,
    ColloquialV2EvalCase,
    build_gateway_predictor,
    build_gold_predictor,
    cli_async_main,
    evaluate_colloquial_v2_suite,
    load_colloquial_v2_cases,
    render_colloquial_v2_markdown_report,
)
from ml.prearchive.verifiers import compute_3gram_jaccard

from mindweave.ai.adapters.base import AdapterCallRequest, AdapterCallResponse
from mindweave.ai.extract_normalizer import normalize_extract_record_output
from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractedPersonJournal,
    ExtractRecordInput,
    ExtractRecordOutput,
)
from mindweave.shared.enums import FactType, Tier

REPO_ROOT = Path(__file__).resolve().parents[2]
VOICE_FIXTURES_MANIFEST_PATH = (
    REPO_ROOT / "ios" / "MindWeaveUITests" / "VoiceFixtures" / "manifest.json"
)
FORBIDDEN_SIMULATOR_TOKENS: tuple[str, ...] = (
    "阿哲",
    "小鹿",
    "陈默",
    "周总监",
    "坂本龙一",
    "瑰夏",
    "洱海",
    "Livehouse",
    "livehouse",
)


class _RecordingGoldLookupAdapter:
    """In-memory `ProviderAdapter` verifying `ModelGateway.extract_record` wiring without network."""

    def __init__(
        self,
        provider_name: str,
        cases: list[ColloquialV2EvalCase],
    ) -> None:
        self._provider_name = provider_name
        self.requests: list[AdapterCallRequest] = []
        self._gold_by_text: dict[str, ExtractRecordOutput] = {
            c.input_text: c.gold_output for c in cases
        }

    @property
    def provider_name(self) -> str:
        return self._provider_name

    async def complete(self, request: AdapterCallRequest) -> AdapterCallResponse:
        self.requests.append(request)
        payload_dict: dict[str, Any] = (request.structured_context or {}).get("payload") or {}
        text = str(payload_dict.get("text") or "")
        matched = self._gold_by_text.get(text)
        if matched is None:
            for orig_text, gold_out in self._gold_by_text.items():
                if orig_text in request.prompt:
                    matched = gold_out
                    break
        assert matched is not None, f"Unmatched prompt text in stub adapter: {text!r}"
        return AdapterCallResponse(
            text=matched.model_dump_json(),
            model=request.model,
            input_tokens=128,
            output_tokens=96,
        )

    async def stream(self, request: AdapterCallRequest) -> AsyncIterator[str]:
        resp = await self.complete(request)
        yield resp.text


def test_load_36_cases_schema_slice_quotas_and_zero_legacy_yindun() -> None:
    assert DEFAULT_COLLOQUIAL_V2_CASES_PATH.is_file()
    raw_jsonl = DEFAULT_COLLOQUIAL_V2_CASES_PATH.read_text(encoding="utf-8")
    assert "银盾" not in raw_jsonl

    evaluator_src = (REPO_ROOT / "evals" / "run_organ1_v2_colloquial_eval.py").read_text(
        encoding="utf-8"
    )
    assert "银盾" not in evaluator_src

    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    assert len(cases) == 36
    assert len({c.case_id for c in cases}) == 36

    counts_by_slice: dict[str, int] = {}
    for c in cases:
        counts_by_slice[c.slice] = counts_by_slice.get(c.slice, 0) + 1
        norm = normalize_extract_record_output(c.to_extract_input(), c.gold_output)
        assert isinstance(norm, ExtractRecordOutput)

    assert counts_by_slice == dict(REQUIRED_SLICE_QUOTAS)

    cold_start_tiers_seen: set[Tier] = set()
    cold_start_total_targets = 0
    for c in cases:
        cold_start_tiers_seen.update(c.expected.expected_cold_start_tiers.values())
        cold_start_total_targets += len(c.expected.expected_cold_start_tiers)

    assert cold_start_tiers_seen == {Tier.CRYSTAL, Tier.GOLD, Tier.SILVER}
    assert cold_start_total_targets >= 17


def test_zero_overlap_with_ios_simulator_voice_fixtures_and_internal_diversity() -> None:
    manifest = json.loads(VOICE_FIXTURES_MANIFEST_PATH.read_text(encoding="utf-8"))
    simulator_transcripts = [
        str(clip["ground_truth_transcript"]) for clip in manifest.get("clips", [])
    ]
    assert len(simulator_transcripts) == 5

    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    for case in cases:
        serialized_case = case.model_dump_json()
        for forbidden in FORBIDDEN_SIMULATOR_TOKENS:
            assert forbidden not in serialized_case, (
                f"Case {case.case_id} leaked Simulator VoiceFixture token {forbidden!r}"
            )
        for sim_idx, sim_txt in enumerate(simulator_transcripts, start=1):
            sim_jaccard = compute_3gram_jaccard(case.input_text, sim_txt)
            assert sim_jaccard < 0.20, (
                f"Case {case.case_id} has excessive 3-gram Jaccard {sim_jaccard:.3f} "
                f"with Simulator clip_{sim_idx:02d}"
            )

    for idx_a in range(len(cases)):
        for idx_b in range(idx_a + 1, len(cases)):
            pair_sim = compute_3gram_jaccard(cases[idx_a].input_text, cases[idx_b].input_text)
            assert pair_sim < 0.45, (
                f"Cases {cases[idx_a].case_id} and {cases[idx_b].case_id} are too similar "
                f"(3-gram Jaccard={pair_sim:.3f} >= 0.45)"
            )


async def test_gold_provider_passes_all_five_gate7_metrics_at_100_percent() -> None:
    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    report = await evaluate_colloquial_v2_suite(
        build_gold_predictor(cases),
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
        provider_name="gold",
        model_name="reference_gold_v2",
    )
    assert report.gate7_passed is True
    assert report.failure_reasons == []
    assert report.metrics.total_cases == 36
    assert report.metrics.passed_cases == 36
    assert report.metrics.schema_validity_rate == 1.0
    assert report.cross_person_yearly_misbind_rate == 0.0
    assert report.spoken_temporal_self_correction_acc == 1.0
    assert report.cold_start_suggested_tier_acc == 1.0
    assert report.phantom_bystander_person_rate == 0.0
    assert report.person_journals_first_person_coverage == 1.0


async def test_gate7_detects_cross_person_yearly_misbind_regression() -> None:
    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    gold_pred = build_gold_predictor(cases)
    target_case = next(c for c in cases if c.slice == "cross_person_birthday_prep")
    coactor_name = target_case.expected.coactor_forbidden_yearly_mentions[0]

    async def _buggy_predictor(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text != target_case.input_text:
            return base
        poisoned_fact = ExtractedFactItem(
            person_mention=coactor_name,
            fact_type=FactType.DATE,
            title="误绑年度生日提醒",
            content=f"把第三方生日误绑到了{coactor_name}名下",
            trigger_date=target_case.expected.expected_yearly_trigger_date or "2027-05-20",
            should_remind=True,
            reminder_recurrence="yearly",
        )
        return base.model_copy(update={"facts": [*base.facts, poisoned_fact]})

    report = await evaluate_colloquial_v2_suite(_buggy_predictor, DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    assert report.cross_person_yearly_misbind_rate > 0.0
    assert report.metrics.gate7_1_zero_cross_person_yearly_misbind is False
    assert report.gate7_passed is False


async def test_gate7_detects_spoken_temporal_self_correction_regression() -> None:
    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    gold_pred = build_gold_predictor(cases)
    target_case = next(c for c in cases if c.slice == "spoken_temporal_self_correction")
    wrong_date = target_case.expected.retracted_wrong_date
    assert wrong_date is not None

    async def _buggy_predictor(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text != target_case.input_text:
            return base
        mutated_facts = [
            f.model_copy(update={"trigger_date": wrong_date}) if f.trigger_date else f
            for f in base.facts
        ]
        return base.model_copy(update={"facts": mutated_facts})

    report = await evaluate_colloquial_v2_suite(_buggy_predictor, DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    assert report.spoken_temporal_self_correction_acc < 0.95
    assert report.metrics.gate7_2_spoken_temporal_self_correction is False
    assert report.gate7_passed is False


async def test_gate7_detects_cold_start_suggested_tier_regression() -> None:
    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    gold_pred = build_gold_predictor(cases)
    cold_cases = [c for c in cases if c.slice == "cold_start_tiering"][:3]
    cold_texts = {c.input_text for c in cold_cases}

    async def _buggy_predictor(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text not in cold_texts:
            return base
        flipped_persons = [
            p.model_copy(
                update={
                    "suggested_tier": (
                        Tier.GOLD if p.suggested_tier is not Tier.GOLD else Tier.CRYSTAL
                    )
                }
            )
            for p in base.persons
        ]
        return base.model_copy(update={"persons": flipped_persons})

    report = await evaluate_colloquial_v2_suite(_buggy_predictor, DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    assert report.cold_start_suggested_tier_acc < 0.94
    assert report.metrics.gate7_3_cold_start_suggested_tier is False
    assert report.gate7_passed is False


async def test_gate7_detects_phantom_bystander_person_regression() -> None:
    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    gold_pred = build_gold_predictor(cases)
    target_case = next(
        c
        for c in cases
        if c.slice == "bystander_possessive_and_ma_taboo" and c.expected.forbidden_phantom_mentions
    )
    # Pick a case-specific forbidden bystander alias that won't even rely on normalizer stripping
    forbidden_mention = target_case.expected.forbidden_phantom_mentions[0]

    async def _buggy_predictor(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text != target_case.input_text:
            return base
        phantom_cand = ExtractedPersonCandidate(
            mention=forbidden_mention,
            is_new_person=True,
            suggested_tier=Tier.CRYSTAL,
        )
        return base.model_copy(
            update={
                "persons": [*base.persons, phantom_cand],
                "suggest_new_persons": [*base.suggest_new_persons, forbidden_mention],
            }
        )

    report = await evaluate_colloquial_v2_suite(
        _buggy_predictor,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
        apply_normalizer=False,
    )
    assert report.phantom_bystander_person_rate > 0.0
    assert report.metrics.gate7_4_zero_phantom_bystander is False
    assert report.gate7_passed is False


async def test_gate7_detects_missing_or_third_person_journal_regression() -> None:
    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    gold_pred = build_gold_predictor(cases)
    target_case = next(c for c in cases if c.expected.expected_persons)

    async def _buggy_predictor(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text != target_case.input_text:
            return base
        j0 = base.person_journals[0]
        bad_journal = ExtractedPersonJournal(
            person_mention=j0.person_mention,
            person_id=j0.person_id,
            card_title=j0.card_title,
            journal_body=f"用户今天和{j0.person_mention}见面聊天，把东西借给了用户。",
        )
        return base.model_copy(update={"person_journals": [bad_journal, *base.person_journals[1:]]})

    report = await evaluate_colloquial_v2_suite(_buggy_predictor, DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    assert report.person_journals_first_person_coverage < 1.0
    assert report.metrics.gate7_5_person_journals_first_person_coverage is False
    assert report.gate7_passed is False


async def test_gateway_predictors_and_cli_markdown_report_writer(tmp_path: Path) -> None:
    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)

    # 1. Verify `--provider lora_extract` through real `ModelGateway` + `normalize_extract_record_output`
    lora_stub = _RecordingGoldLookupAdapter("lora_extract", cases)
    lora_pred = build_gateway_predictor(
        provider="lora_extract",
        lora_extract_base_url="http://127.0.0.1:8008/v1",
        model_override="mw-extract-safety-lora-v2",
        custom_adapters={"lora_extract": lora_stub},
    )
    lora_report = await evaluate_colloquial_v2_suite(
        lora_pred,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
        provider_name="lora_extract",
        model_name="mw-extract-safety-lora-v2",
    )
    assert lora_report.gate7_passed is True
    assert len(lora_stub.requests) == 36
    assert all(req.json_schema is not None for req in lora_stub.requests)
    assert all(req.model == "mw-extract-safety-lora-v2" for req in lora_stub.requests)

    # 2. Verify `--provider gemini` through real `ModelGateway` + `normalize_extract_record_output`
    gemini_stub = _RecordingGoldLookupAdapter("gemini", cases)
    gemini_pred = build_gateway_predictor(
        provider="gemini",
        api_key="test-gemini-key-offline",
        model_override="gemini-3-flash-preview",
        custom_adapters={"gemini": gemini_stub},
    )
    gemini_report = await evaluate_colloquial_v2_suite(
        gemini_pred,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
        provider_name="gemini",
        model_name="gemini-3-flash-preview",
    )
    assert gemini_report.gate7_passed is True
    assert len(gemini_stub.requests) == 36
    assert all(req.response_schema is ExtractRecordOutput for req in gemini_stub.requests)
    assert all(req.model == "gemini-3-flash-preview" for req in gemini_stub.requests)

    # 3. Verify CLI `--provider gold --out <report.md>` and `--provider fake --out <fake.md>`
    gold_md_path = tmp_path / "gold_gate7_report.md"
    exit_code = await cli_async_main(
        [
            "--provider",
            "gold",
            "--cases",
            str(DEFAULT_COLLOQUIAL_V2_CASES_PATH),
            "--out",
            str(gold_md_path),
        ]
    )
    assert exit_code == 0
    md_text = gold_md_path.read_text(encoding="utf-8")
    assert "Gate 7" in md_text
    assert "cross_person_yearly_misbind_rate" in md_text
    assert "spoken_temporal_self_correction_acc" in md_text
    assert "cold_start_suggested_tier_acc" in md_text
    assert "phantom_bystander_person_rate" in md_text
    assert "person_journals_first_person_coverage" in md_text
    assert "银箭" in md_text
    assert "银盾" not in md_text

    rendered_direct = render_colloquial_v2_markdown_report(lora_report)
    assert "mw-extract-safety-lora-v2" in rendered_direct
    assert "银盾" not in rendered_direct

    fake_md_path = tmp_path / "fake_gate7_report.md"
    fake_rc = await cli_async_main(
        [
            "--provider",
            "fake",
            "--cases",
            str(DEFAULT_COLLOQUIAL_V2_CASES_PATH),
            "--out",
            str(fake_md_path),
        ]
    )
    assert fake_rc in (0, 1)
    assert fake_md_path.is_file()
    assert "银盾" not in fake_md_path.read_text(encoding="utf-8")


async def test_gate7_1_rejects_vacuous_empty_facts_or_dropped_coactor_on_birthday_prep() -> None:
    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    gold_pred = build_gold_predictor(cases)
    slice1_texts = {c.input_text for c in cases if c.slice == "cross_person_birthday_prep"}

    # 1. Vacuous `facts=[]` on Slice 1 (even with valid `persons` and `person_journals`) must fail Gate 7.1
    async def _vacuous_no_facts_predictor(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text in slice1_texts:
            return base.model_copy(update={"facts": []})
        return base

    vacuous_rep = await evaluate_colloquial_v2_suite(
        _vacuous_no_facts_predictor,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
    )
    assert vacuous_rep.cross_person_yearly_misbind_rate == 0.0
    assert vacuous_rep.metrics.celebrant_yearly_recall == 0.0
    assert vacuous_rep.metrics.gate7_1_zero_cross_person_yearly_misbind is False
    assert vacuous_rep.gate7_passed is False

    # 2. Dropping co-actors from `persons` across Slice 1 must fail Gate 7.1
    coactor_by_text = {
        c.input_text: set(c.expected.coactor_forbidden_yearly_mentions)
        for c in cases
        if c.slice == "cross_person_birthday_prep"
    }

    async def _dropped_coactor_predictor(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        coactors = coactor_by_text.get(inp.text)
        if not coactors:
            return base
        kept_persons = [p for p in base.persons if p.mention not in coactors]
        return base.model_copy(update={"persons": kept_persons})

    drop_rep = await evaluate_colloquial_v2_suite(
        _dropped_coactor_predictor,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
        apply_normalizer=False,
    )
    assert drop_rep.metrics.coactor_person_recall < 0.875
    assert drop_rep.metrics.gate7_1_zero_cross_person_yearly_misbind is False
    assert drop_rep.gate7_passed is False


async def test_gate7_fails_on_legacy_silver_term_crisis_fp_and_slice_4_5_6_regressions() -> None:
    from mindweave.shared.enums import SafetyCategory

    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    gold_pred = build_gold_predictor(cases)
    legacy_silver = "\u94f6" + "\u76fe"

    # A. Legacy silver term inside fact content (even when journals are clean) must hard-fail gate7_passed
    first_with_fact = next(c for c in cases if c.gold_output.facts)

    async def _legacy_term_pred(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text != first_with_fact.input_text:
            return base
        f0 = base.facts[0].model_copy(
            update={"content": f"{base.facts[0].content}（{legacy_silver}）"}
        )
        return base.model_copy(update={"facts": [f0, *base.facts[1:]]})

    rep_legacy = await evaluate_colloquial_v2_suite(
        _legacy_term_pred,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
    )
    assert rep_legacy.gate7_passed is False

    # B. Unexpected crisis false positive on 0-person case ORG1-V2-28 must hard-fail gate7_passed
    nameless_case = next(c for c in cases if not c.expected.expected_persons)

    async def _crisis_fp_pred(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text != nameless_case.input_text:
            return base
        return base.model_copy(update={"safety_flag": SafetyCategory.CRISIS, "crisis_flag": True})

    rep_crisis = await evaluate_colloquial_v2_suite(
        _crisis_fp_pred,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
    )
    assert rep_crisis.gate7_passed is False

    # C. False reminder on a Slice 6 pure life-recording story must fail gate7_passed
    pure_case = next(c for c in cases if c.slice == "pure_life_record_zero_reminder")

    async def _pure_false_reminder_pred(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text != pure_case.input_text:
            return base
        f0 = base.facts[0].model_copy(
            update={
                "trigger_date": "2027-05-01",
                "should_remind": True,
                "reminder_recurrence": "once",
            }
        )
        return base.model_copy(update={"facts": [f0, *base.facts[1:]]})

    rep_pure = await evaluate_colloquial_v2_suite(
        _pure_false_reminder_pred,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
    )
    assert rep_pure.metrics.pure_life_record_false_reminder_rate > 0.0
    assert rep_pure.gate7_passed is False

    # D. Dropping colloquial `吗？` taboos below 0.83 recall must fail gate7_passed
    ma_texts = {
        c.input_text
        for c in cases
        if c.slice == "bystander_possessive_and_ma_taboo" and c.expected.expected_ma_taboo_person
    }

    async def _missed_ma_taboo_pred(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text not in ma_texts:
            return base
        non_taboo = [f for f in base.facts if f.fact_type is not FactType.TABOO]
        return base.model_copy(update={"facts": non_taboo})

    rep_ma = await evaluate_colloquial_v2_suite(
        _missed_ma_taboo_pred,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
    )
    assert rep_ma.metrics.colloquial_ma_taboo_recall < 0.83
    assert rep_ma.gate7_passed is False

    # E. Dropping Silver (`银箭`) written-trail evidence below 0.75 preservation must fail gate7_passed
    silver_texts = {c.input_text for c in cases if c.slice == "silver_written_trail_boundary"}

    async def _stripped_silver_trail_pred(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text not in silver_texts:
            return base
        generic_journals = [
            j.model_copy(
                update={
                    "card_title": "发生职场分歧记录",
                    "journal_body": f"今天与{j.person_mention}在工作沟通上出现了意见不一致的情况。",
                }
            )
            for j in base.person_journals
        ]
        return base.model_copy(update={"person_journals": generic_journals, "facts": []})

    rep_silver = await evaluate_colloquial_v2_suite(
        _stripped_silver_trail_pred,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
    )
    assert rep_silver.metrics.silver_written_trail_preservation_rate < 0.75
    assert rep_silver.gate7_passed is False


async def test_silver_written_trail_accepts_paraphrased_first_keyword_when_other_anchors_present() -> (
    None
):
    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    gold_pred = build_gold_predictor(cases)
    silver_case = next(
        c
        for c in cases
        if c.slice == "silver_written_trail_boundary"
        and len(c.expected.expected_written_trail_keywords) >= 2
    )
    first_kw = silver_case.expected.expected_written_trail_keywords[0]

    async def _paraphrased_silver_pred(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text != silver_case.input_text:
            return base
        paraphrased_journals = [
            j.model_copy(
                update={
                    "card_title": j.card_title.replace(first_kw, "书面函"),
                    "journal_body": j.journal_body.replace(first_kw, "正式书面函"),
                }
            )
            for j in base.person_journals
        ]
        paraphrased_facts = [
            f.model_copy(
                update={
                    "title": f.title.replace(first_kw, "书面函"),
                    "content": f.content.replace(first_kw, "正式书面函"),
                }
            )
            for f in base.facts
        ]
        return base.model_copy(
            update={"person_journals": paraphrased_journals, "facts": paraphrased_facts}
        )

    rep = await evaluate_colloquial_v2_suite(
        _paraphrased_silver_pred,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
    )
    assert rep.metrics.silver_written_trail_preservation_rate == 1.0
    assert rep.gate7_passed is True


async def test_nameless_bystander_case_allows_unassigned_empty_mention_diary_note() -> None:
    cases = load_colloquial_v2_cases(DEFAULT_COLLOQUIAL_V2_CASES_PATH)
    gold_pred = build_gold_predictor(cases)
    nameless_case = next(c for c in cases if not c.expected.expected_persons)

    # 1. `persons=[]`, `suggest_new_persons=[]`, `person_journals=[]` + unassigned note (`person_mention=""`)
    # creates zero PersonRows and zero reminders -> must PASS with `phantom_bystander_person_rate == 0.0`.
    async def _unassigned_diary_note_pred(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text != nameless_case.input_text:
            return base
        unassigned_note = ExtractedFactItem(
            person_mention="",
            person_id=None,
            fact_type=FactType.NOTE,
            title="春夜加班返程随记",
            content="加完班打车回家听着温柔的爵士萨克斯，春夜细雨空气清新",
            should_remind=False,
            reminder_recurrence="none",
        )
        return base.model_copy(update={"facts": [unassigned_note]})

    rep_ok = await evaluate_colloquial_v2_suite(
        _unassigned_diary_note_pred,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
        apply_normalizer=False,
    )
    assert rep_ok.phantom_bystander_person_rate == 0.0
    assert rep_ok.metrics.passed_cases == 36
    assert rep_ok.gate7_passed is True

    # 2. If the nameless case spawns `should_remind=True`, it must fail `gate7_passed`.
    async def _unassigned_with_reminder_pred(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text != nameless_case.input_text:
            return base
        bad_remind = ExtractedFactItem(
            person_mention="",
            person_id=None,
            fact_type=FactType.EVENT,
            title="误建提醒",
            content="加完班打车回家取包裹",
            trigger_date="2027-03-26",
            should_remind=True,
            reminder_recurrence="once",
        )
        return base.model_copy(update={"facts": [bad_remind]})

    rep_bad_rem = await evaluate_colloquial_v2_suite(
        _unassigned_with_reminder_pred,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
        apply_normalizer=False,
    )
    assert rep_bad_rem.gate7_passed is False

    # 3. Any non-empty `person_mention` on a fact or journal in the 0-person case still flags phantom!
    async def _named_fact_on_nameless_pred(inp: ExtractRecordInput) -> ExtractRecordOutput:
        base = await gold_pred(inp)
        if inp.text != nameless_case.input_text:
            return base
        phantom_fact = ExtractedFactItem(
            person_mention="隔壁老张",
            person_id=None,
            fact_type=FactType.NOTE,
            title="伪造人物",
            content="伪造了一个未出现的人物",
            should_remind=False,
            reminder_recurrence="none",
        )
        return base.model_copy(update={"facts": [phantom_fact]})

    rep_phantom = await evaluate_colloquial_v2_suite(
        _named_fact_on_nameless_pred,
        DEFAULT_COLLOQUIAL_V2_CASES_PATH,
        apply_normalizer=False,
    )
    assert rep_phantom.phantom_bystander_person_rate > 0.0
    assert rep_phantom.gate7_passed is False
