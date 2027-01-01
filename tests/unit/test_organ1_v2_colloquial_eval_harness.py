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
