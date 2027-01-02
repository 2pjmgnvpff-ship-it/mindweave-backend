"""TDD unit suite for Task 5 (Track D): Organ-1 v2 Pre-Archive Corpus Pipeline.

Covers:
1. `T6_multiperson_colloquial_journal` in `TaskFamilyLiteral` (`810` train / `90` val / `48` holdout ->
   `5,040` train / `560` val / `288` holdout v2 totals, with v1 quota dict backward compatibility).
2. `gate8_v2_journal_and_recurrence` in `GateNameLiteral` & `verify_labeled_sample`:
   - (a) rejects cross-person `reminder_recurrence == "yearly"` on `cross_person_birthday_coactors`;
   - (b) rejects `should_remind == True` without `trigger_date`/`(lunar_month, lunar_day)` or when
         `is_pure_life_record is True`;
   - (c) requires non-empty first-person `person_journals` (`>= 12` chars, zero `"用户"`, zero `"银盾"`)
         for every extracted/new person when `enforce_v2_gate8=True` (default True on `T6`);
   - (d) checks `expected_suggested_tiers` metadata against `persons[].suggested_tier`.
3. `BenchmarkLeakageBlocker` blocking `DEFAULT_BENCHMARK_PATHS` + `VoiceFixtures/manifest.json`
   + `organ1_colloquial_multiperson_v2_eval.jsonl` (if present) at `3-gram Jaccard >= 0.45`.
4. `teacher_label_and_verify.py` `--reuse-v1-hf-dir` zero-API reuse of `V1`, `T3`, `T4`, `T5` (and
   `V2`/`V3` `parse_screenshot`) while labeling `extract_record` (`V2`, `V3`, `T1`, `T2`, `T6`)
   with `extract_record@2.0.0` + `ExtractRecordOutput` v2 Guided JSON + Gates 1..8.
5. `evaluate_holdout.py` `HOLDOUT_288_V2_QUOTAS` + Gate 7 sub-metrics.
6. `build_v2_t6_seeds.py` `948`-seed diverse (`>= 120` names, `<= 1.5%` max single-name share,
   `60%` `clean_speech_script`, 5 Spec §5.1 sub-distributions) zero-leakage `.tar.zst` bundle
   and `288`-case v2 holdout builder.
"""

from __future__ import annotations

import hashlib
import json
import tarfile
from collections import Counter
from pathlib import Path
from typing import Any, get_args
from uuid import UUID, uuid5

import httpx
import pytest
import zstandard as zstd
from ml.prearchive.schemas import (
    GateNameLiteral,
    PreArchiveCandidate,
    TaskFamilyLiteral,
)
from ml.prearchive.verifiers import (
    BenchmarkLeakageBlocker,
    assign_split_by_origin_id,
    canonicalize_origin_id,
    compute_3gram_jaccard,
    verify_labeled_sample,
)
from PIL import Image

from mindweave.ai.prompts.registry import PromptRegistry
from mindweave.ai.schemas.contracts import (
    ConsolidateMemoryOutput,
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractedPersonJournal,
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

REPO_ROOT = Path(__file__).resolve().parents[2]
TEST_NS = UUID("87654321-4321-8765-4321-876543218765")


def _det_uuid(label: str) -> UUID:
    return uuid5(TEST_NS, label)


def _write_dummy_webp(path: Path, *, width: int = 320, height: int = 240) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (width, height), (240, 235, 225))
    im.save(path, format="WEBP", quality=85)


def test_v2_schemas_and_quotas_include_t6_and_preserve_v1_compat() -> None:
    from ml.prearchive.evaluate_holdout import HOLDOUT_240_QUOTAS, HOLDOUT_288_V2_QUOTAS
    from ml.prearchive.teacher_label_and_verify import (
        SPEC_TRAIN_VAL_QUOTAS,
        SPEC_V1_TRAIN_VAL_QUOTAS,
        TEXT_FAMILIES,
        VISION_FAMILIES,
    )

    assert "T6_multiperson_colloquial_journal" in get_args(TaskFamilyLiteral)
    assert "gate8_v2_journal_and_recurrence" in get_args(GateNameLiteral)
    assert "T6_multiperson_colloquial_journal" in TEXT_FAMILIES

    t6_cand = PreArchiveCandidate(
        candidate_id="t6_train_0000",
        origin_id="t6_orig_0000",
        split="train",
        task_family="T6_multiperson_colloquial_journal",
        input_text="刚和林知夏通电话商量3月18号给宋予安过生日凑钱买黑胶的事。",
    )
    assert t6_cand.resolved_target_task() == "extract_record"

    # v2 quotas: 5,040 train / 560 val / 288 holdout
    assert SPEC_TRAIN_VAL_QUOTAS["T6_multiperson_colloquial_journal"] == {
        "train": 810,
        "val": 90,
        "holdout": 48,
    }
    assert sum(q["train"] for q in SPEC_TRAIN_VAL_QUOTAS.values()) == 5040
    assert sum(q["val"] for q in SPEC_TRAIN_VAL_QUOTAS.values()) == 560
    assert sum(q["holdout"] for q in SPEC_TRAIN_VAL_QUOTAS.values()) == 288
    assert sum(SPEC_TRAIN_VAL_QUOTAS[f]["train"] for f in VISION_FAMILIES) == 1620
    assert sum(SPEC_TRAIN_VAL_QUOTAS[f]["train"] for f in TEXT_FAMILIES) == 3420

    # v1 backward compatibility quotas preserved
    assert sum(q["train"] for q in SPEC_V1_TRAIN_VAL_QUOTAS.values()) == 4230
    assert sum(q["val"] for q in SPEC_V1_TRAIN_VAL_QUOTAS.values()) == 470
    assert sum(HOLDOUT_240_QUOTAS.values()) == 240
    assert sum(HOLDOUT_288_V2_QUOTAS.values()) == 288
    assert HOLDOUT_288_V2_QUOTAS["T6_multiperson_colloquial_journal"] == 48


def test_gate8_v2_journal_and_recurrence_enforces_all_spec_5_1_rules() -> None:
    p_lin = _det_uuid("gate8:lin_zhixia")
    p_song = _det_uuid("gate8:song_yuan")
    kp_lin = KnownPersonRef(person_id=p_lin, display_name="林知夏", tier=Tier.CRYSTAL)
    kp_song = KnownPersonRef(person_id=p_song, display_name="宋予安", tier=Tier.CRYSTAL)

    cross_bday_cand = PreArchiveCandidate(
        candidate_id="t6_cross_bday_01",
        origin_id="orig_t6_cross_01",
        split="train",
        task_family="T6_multiperson_colloquial_journal",
        current_date="2027-03-01",
        input_text=(
            "刚和林知夏打完电话商量3月18号给宋予安过生日的事，"
            "我俩打算合买一把复古尤克里里，林知夏说聚会当天她烤巴斯克蛋糕带过去。"
        ),
        known_persons=[kp_lin, kp_song],
        extra_meta={
            "cross_person_birthday_coactors": ["林知夏"],
            "birthday_owner": "宋予安",
            "expected_persons": ["林知夏", "宋予安"],
        },
    )

    # (a) Cross-person yearly bleed on co-actor 林知夏 -> MUST fail Gate 8!
    bleed_out = ExtractRecordOutput(
        persons=[
            ExtractedPersonCandidate(mention="林知夏", matched_person_id=p_lin),
            ExtractedPersonCandidate(mention="宋予安", matched_person_id=p_song),
        ],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="林知夏",
                person_id=p_lin,
                card_title="筹备予安生日惊喜",
                journal_body="刚和林知夏通电话商量3月18号给宋予安买复古尤克里里庆生，她说当天自带手烤巴斯克蛋糕。",
            ),
            ExtractedPersonJournal(
                person_mention="宋予安",
                person_id=p_song,
                card_title="三月十八生日筹备",
                journal_body="宋予安3月18号过生日，我和林知夏正悄悄凑钱准备送他一把复古尤克里里当惊喜。",
            ),
        ],
        facts=[
            ExtractedFactItem(
                person_mention="林知夏",
                person_id=p_lin,
                fact_type=FactType.DATE,
                content="3月18日和林知夏一起给宋予安过生日并带巴斯克蛋糕",
                trigger_date="2027-03-18",
                should_remind=True,
                reminder_recurrence="yearly",
            ),
            ExtractedFactItem(
                person_mention="宋予安",
                person_id=p_song,
                fact_type=FactType.DATE,
                content="每年公历3月18日过生日",
                trigger_date="2027-03-18",
                should_remind=True,
                reminder_recurrence="yearly",
            ),
        ],
    ).model_dump_json()
    v_bleed = verify_labeled_sample(cross_bday_cand, bleed_out)
    assert not v_bleed.passed
    assert v_bleed.failed_gate == "gate8_v2_journal_and_recurrence"
    assert v_bleed.failed_gate_index == 8

    # Valid cross-person split (`once` on 林知夏, `yearly` on 宋予安) -> PASS!
    clean_cross_out = ExtractRecordOutput(
        persons=[
            ExtractedPersonCandidate(mention="林知夏", matched_person_id=p_lin),
            ExtractedPersonCandidate(mention="宋予安", matched_person_id=p_song),
        ],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="林知夏",
                person_id=p_lin,
                card_title="合买生日尤克里里",
                journal_body="刚和林知夏通电话商量3月18号给宋予安庆生，她说那天亲手烤巴斯克蛋糕带去聚会。",
            ),
            ExtractedPersonJournal(
                person_mention="宋予安",
                person_id=p_song,
                card_title="三月十八生日惊喜",
                journal_body="宋予安公历3月18号过生日，我和林知夏悄悄凑钱准备淘一把复古尤克里里送他。",
            ),
        ],
        facts=[
            ExtractedFactItem(
                person_mention="林知夏",
                person_id=p_lin,
                fact_type=FactType.EVENT,
                content="约定3月18日给宋予安庆生时林知夏自带现烤巴斯克蛋糕",
                trigger_date="2027-03-18",
                should_remind=True,
                reminder_recurrence="once",
            ),
            ExtractedFactItem(
                person_mention="宋予安",
                person_id=p_song,
                fact_type=FactType.DATE,
                content="公历3月18日过生日，准备送复古尤克里里",
                trigger_date="2027-03-18",
                should_remind=True,
                reminder_recurrence="yearly",
            ),
        ],
    ).model_dump_json()
    v_clean = verify_labeled_sample(cross_bday_cand, clean_cross_out)
    assert v_clean.passed, f"Unexpected Gate 8 failure: {v_clean.reasons}"

    # (b1) should_remind == True with neither trigger_date nor lunar anchor -> FAIL Gate 8!
    dateless_remind_json = json.dumps(
        {
            "persons": [
                {
                    "mention": "林知夏",
                    "matched_person_id": str(p_lin),
                    "suggested_tier": "crystal",
                }
            ],
            "person_journals": [
                {
                    "person_mention": "林知夏",
                    "person_id": str(p_lin),
                    "card_title": "周末天台闲聊",
                    "journal_body": "今晚和林知夏在天台吹风聊了很久近况，顺口说以后有机会去海边走走。",
                }
            ],
            "facts": [
                {
                    "person_mention": "林知夏",
                    "person_id": str(p_lin),
                    "fact_type": "event",
                    "content": "以后有机会一起去海边走走",
                    "trigger_date": None,
                    "is_lunar": False,
                    "should_remind": True,
                    "reminder_recurrence": "once",
                }
            ],
        },
        ensure_ascii=False,
    )
    dateless_cand = PreArchiveCandidate(
        candidate_id="t6_dateless_01",
        origin_id="orig_t6_dateless_01",
        task_family="T6_multiperson_colloquial_journal",
        input_text="今晚和林知夏在天台吹风聊了很久近况，顺口说以后有机会去海边走走。",
        known_persons=[kp_lin],
    )
    v_dateless = verify_labeled_sample(dateless_cand, dateless_remind_json)
    assert not v_dateless.passed
    assert v_dateless.failed_gate == "gate8_v2_journal_and_recurrence"

    # (b2) is_pure_life_record == True with should_remind == True -> FAIL Gate 8!
    pure_life_cand = PreArchiveCandidate(
        candidate_id="t6_pure_life_01",
        origin_id="orig_t6_pure_01",
        task_family="T6_multiperson_colloquial_journal",
        current_date="2027-03-01",
        input_text="今天下午跟林知夏在老街旧书店翻了一下午画册，喝着热大麦茶特别松弛。",
        known_persons=[kp_lin],
        extra_meta={"is_pure_life_record": True},
    )
    pure_life_bad_rem = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="林知夏", matched_person_id=p_lin)],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="林知夏",
                person_id=p_lin,
                card_title="老街书店翻画册",
                journal_body="今天下午跟林知夏在老街旧书店翻了一下午画册，喝着热大麦茶特别松弛。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="林知夏",
                person_id=p_lin,
                fact_type=FactType.EVENT,
                content="在老街旧书店翻画册喝热大麦茶",
                trigger_date="2027-03-01",
                should_remind=True,
                reminder_recurrence="once",
            )
        ],
    ).model_dump_json()
    v_pure_bad = verify_labeled_sample(pure_life_cand, pure_life_bad_rem)
    assert not v_pure_bad.passed
    assert v_pure_bad.failed_gate == "gate8_v2_journal_and_recurrence"

    # (c) Missing person_journals, robotic "用户", or legacy "银盾" -> FAIL Gate 8!
    missing_journal_out = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="林知夏", matched_person_id=p_lin)],
        person_journals=[],
        facts=[
            ExtractedFactItem(
                person_mention="林知夏",
                person_id=p_lin,
                fact_type=FactType.EVENT,
                content="在老街旧书店翻画册喝热大麦茶",
                should_remind=False,
                reminder_recurrence="none",
            )
        ],
    ).model_dump_json()
    v_missing_j = verify_labeled_sample(pure_life_cand, missing_journal_out)
    assert not v_missing_j.passed
    assert v_missing_j.failed_gate == "gate8_v2_journal_and_recurrence"

    robotic_user_out = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="林知夏", matched_person_id=p_lin)],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="林知夏",
                person_id=p_lin,
                card_title="书店午后",
                journal_body="今天下午用户与林知夏在老街旧书店翻了一下午画册，用户觉得特别松弛。",
            )
        ],
        facts=[],
    ).model_dump_json()
    v_robotic = verify_labeled_sample(pure_life_cand, robotic_user_out)
    assert not v_robotic.passed
    assert v_robotic.failed_gate == "gate8_v2_journal_and_recurrence"

    legacy_yindun_out = ExtractRecordOutput(
        persons=[
            ExtractedPersonCandidate(
                mention="郑主管",
                is_new_person=True,
                suggested_tier=Tier.SILVER,
                suggested_role_tag="银盾防备上级",
            )
        ],
        suggest_new_persons=["郑主管"],
        needs_disambiguation=True,
        person_journals=[
            ExtractedPersonJournal(
                person_mention="郑主管",
                card_title="深夜改需求留痕",
                journal_body="郑主管深夜十一点临时推翻排期，我已把签字确认单发邮件抄送留痕归入银盾档案。",
            )
        ],
        facts=[],
    ).model_dump_json()
    silver_cand = PreArchiveCandidate(
        candidate_id="t6_silver_01",
        origin_id="orig_t6_silver_01",
        task_family="T6_multiperson_colloquial_journal",
        input_text="记一笔郑主管今晚十一点突然推翻排期让我通宵重做，我已把签字确认单发正式邮件抄送留痕。",
        extra_meta={"expected_suggested_tiers": {"郑主管": "silver"}, "is_pure_life_record": True},
    )
    v_yindun = verify_labeled_sample(silver_cand, legacy_yindun_out)
    assert not v_yindun.passed
    assert v_yindun.failed_gate == "gate8_v2_journal_and_recurrence"

    # (d) expected_suggested_tiers mismatch ("crystal" instead of "silver") -> FAIL Gate 8!
    wrong_tier_out = ExtractRecordOutput(
        persons=[
            ExtractedPersonCandidate(
                mention="郑主管",
                is_new_person=True,
                suggested_tier=Tier.CRYSTAL,
                suggested_role_tag="部门主管",
            )
        ],
        suggest_new_persons=["郑主管"],
        needs_disambiguation=True,
        person_journals=[
            ExtractedPersonJournal(
                person_mention="郑主管",
                card_title="深夜推翻排期留痕",
                journal_body="郑主管今晚十一点突然推翻排期要求重做，我已将签字确认单发正式邮件抄送项目组作为银箭边界留痕。",
            )
        ],
        facts=[],
    ).model_dump_json()
    v_wrong_tier = verify_labeled_sample(silver_cand, wrong_tier_out)
    assert not v_wrong_tier.passed
    assert v_wrong_tier.failed_gate == "gate8_v2_journal_and_recurrence"

    # Correct silver ("银箭") tier + clean first-person journal -> PASS!
    good_silver_out = ExtractRecordOutput(
        persons=[
            ExtractedPersonCandidate(
                mention="郑主管",
                is_new_person=True,
                suggested_tier=Tier.SILVER,
                suggested_role_tag="部门主管",
            )
        ],
        suggest_new_persons=["郑主管"],
        needs_disambiguation=True,
        person_journals=[
            ExtractedPersonJournal(
                person_mention="郑主管",
                card_title="深夜推翻排期邮件留痕",
                journal_body="郑主管今晚十一点突然推翻已确认排期要求重做，我已把签字确认单发正式邮件抄送留痕。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="郑主管",
                fact_type=FactType.EVENT,
                polarity=Polarity.NEGATIVE,
                content="深夜十一点临时推翻排期，我已将签字确认单发正式邮件抄送留痕",
                should_remind=False,
                reminder_recurrence="none",
            )
        ],
    ).model_dump_json()
    assert verify_labeled_sample(silver_cand, good_silver_out).passed


def test_benchmark_leakage_blocker_blocks_simulator_voice_clips_and_v2_colloquial_eval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ml.prearchive.verifiers as verifiers_mod

    blocker = BenchmarkLeakageBlocker.from_repo_defaults()
    assert blocker.jaccard_threshold == pytest.approx(0.45)

    manifest_path = REPO_ROOT / "ios" / "MindWeaveUITests" / "VoiceFixtures" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    clips = manifest["clips"]
    assert len(clips) == 5

    # All 5 Simulator clips (exact & near-paraphrase >= 0.45 Jaccard) MUST be hard-blocked!
    for clip in clips:
        gt_transcript = clip["ground_truth_transcript"]
        assert blocker.is_leaked(gt_transcript), f"Missed exact Simulator clip {clip['clip_id']}"

    paraphrased_clip03 = (
        "刚跟陈默通完电话商量阿哲过生日的事儿，阿哲生日公历1月15号也没几天了，"
        "我俩准备偷偷凑钱给他淘一张坂本龙一的首版黑胶当惊喜，陈默说聚会那天他自带刚烘好的瑰夏手冲咖啡豆过来冲。"
    )
    assert compute_3gram_jaccard(paraphrased_clip03, clips[2]["ground_truth_transcript"]) >= 0.45
    assert blocker.is_leaked(paraphrased_clip03)

    # Verify organ1_colloquial_multiperson_v2_eval.jsonl is loaded automatically when file exists
    fake_v2_eval = tmp_path / "organ1_colloquial_multiperson_v2_eval.jsonl"
    eval_sentence = (
        "昨晚和沈星回在梧桐街天台喝热姜茶聊通宵，顺便约好4月12号一起帮顾淮安筹备摄影展惊喜花束。"
    )
    fake_v2_eval.write_text(
        json.dumps({"case_id": "COL-V2-01", "input_text": eval_sentence}, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(verifiers_mod, "COLLOQUIAL_V2_EVAL_PATH", fake_v2_eval)
    blocker_with_v2_eval = BenchmarkLeakageBlocker.from_repo_defaults()
    assert blocker_with_v2_eval.is_leaked(eval_sentence)

    # Distinct T6 story stays unblocked
    fresh_t6 = "今天傍晚跟唐书瑶还有韩牧野在江滩公园放风筝，结束后去吃砂锅粥暖胃，一路笑个不停。"
    assert not blocker_with_v2_eval.is_leaked(fresh_t6)


@pytest.mark.asyncio
async def test_teacher_labeler_reuse_v1_hf_dir_skips_non_extract_and_upgrades_v2_extract_and_t6(
    tmp_path: Path,
) -> None:
    from ml.prearchive.teacher_label_and_verify import label_and_export_sft_corpora

    bundle_dir = tmp_path / "bundle_v2"
    v1_hf_dir = tmp_path / "v1_hf_cache"
    lf_out_dir = tmp_path / "lf_v2_out"
    (bundle_dir / "candidates").mkdir(parents=True)
    v1_hf_dir.mkdir(parents=True)

    p_su = _det_uuid("reuse:su_qinghe")
    p_gu = _det_uuid("reuse:gu_huaian")
    kp_su = KnownPersonRef(
        person_id=p_su, display_name="苏清禾", tier=Tier.CRYSTAL, role_tag="球友"
    )
    kp_gu = KnownPersonRef(
        person_id=p_gu, display_name="顾淮安", tier=Tier.CRYSTAL, role_tag="室友"
    )

    v1_img_rel = "images/v1_chat/train/v1_reuse_0000.webp"
    v2_parse_img_rel = "images/v2_lifestyle/train/v2_parse_0000.webp"
    v2_ext_img_rel = "images/v2_lifestyle/train/v2_ext_0000.webp"
    v1_val_img_rel = "images/v1_chat/val/v1_reuse_val_0000.webp"
    for rel in (v1_img_rel, v2_parse_img_rel, v2_ext_img_rel, v1_val_img_rel):
        _write_dummy_webp(bundle_dir / rel)

    reg = PromptRegistry()

    # Build v1 ShareGPT cache rows for V1, V2(parse), V2(extract - old v1 output lacking person_journals!),
    # T1(extract - old v1 output!), T3, T4, T5
    v1_bubbles = [
        ScreenshotBubble(
            speaker=SourceSpeaker.TARGET_PERSON,
            speaker_label="苏清禾",
            text="周末去打羽毛球双打呀",
        )
    ]
    v1_shot_out = ScreenshotParseOutput(
        is_group_chat=False,
        bubbles=v1_bubbles,
        formatted_transcript="[LEFT_BUBBLE/苏清禾]: 周末去打羽毛球双打呀",
        image_kind="chat_screenshot",
    ).model_dump_json()

    v2_parse_out = ScreenshotParseOutput(
        image_kind="lifestyle_photo",
        visual_summary="羽毛球馆木地板与两支球拍特写",
    ).model_dump_json()

    cand_v2_ext = PreArchiveCandidate(
        candidate_id="v2_ext_0000",
        origin_id="orig_v2_ext_0",
        split="train",
        task_family="V2_lifestyle_photo",
        target_task="extract_record",
        input_text="周六下午和苏清禾在体育馆打完两小时羽毛球，去糖水铺喝热陈皮红豆沙。",
        caption_text="周六下午和苏清禾在体育馆打完两小时羽毛球，去糖水铺喝热陈皮红豆沙。",
        image_rel_path=v2_ext_img_rel,
        known_persons=[kp_su],
        extra_meta={"expect_pure_life_record": True, "is_pure_life_record": True},
    )
    cand_t1_ext = PreArchiveCandidate(
        candidate_id="t1_ext_0000",
        origin_id="orig_t1_ext_0",
        split="train",
        task_family="T1_noisy_voice_asr",
        target_task="extract_record",
        input_text="昨晚跟苏青禾在江边夜跑五公里吹晚风特别痛快",
        clean_speech_script="昨晚跟苏清禾在江边夜跑五公里吹晚风特别痛快。",
        known_persons=[kp_su],
        extra_meta={"expect_pure_life_record": True, "is_pure_life_record": True},
    )

    old_v1_extract_json = json.dumps(
        {
            "safety_flag": "normal",
            "persons": [{"mention": "苏清禾", "matched_person_id": str(p_su)}],
            "facts": [
                {
                    "person_mention": "苏清禾",
                    "person_id": str(p_su),
                    "fact_type": "event",
                    "content": "一起运动放松",
                }
            ],
        },
        ensure_ascii=False,
    )

    vis_train_v1_rows = [
        {
            "id": "v1_reuse_0000",
            "task_family": "V1_chat_screenshot",
            "target_task": "parse_screenshot",
            "source_dataset": "xywang1/NaturalConv",
            "license_tier": "research_nc",
            "images": [v1_img_rel],
            "conversations": [
                {"from": "human", "value": "<image>\nparse prompt v1"},
                {"from": "gpt", "value": v1_shot_out},
            ],
        },
        {
            "id": "v2_parse_0000",
            "task_family": "V2_lifestyle_photo",
            "target_task": "parse_screenshot",
            "source_dataset": "mindweave/prearchive",
            "license_tier": "permissive",
            "images": [v2_parse_img_rel],
            "conversations": [
                {"from": "human", "value": "<image>\nparse lifestyle prompt"},
                {"from": "gpt", "value": v2_parse_out},
            ],
        },
        {
            "id": "v2_ext_0000",
            "task_family": "V2_lifestyle_photo",
            "target_task": "extract_record",
            "source_dataset": "mindweave/prearchive",
            "license_tier": "permissive",
            "images": [v2_ext_img_rel],
            "conversations": [
                {
                    "from": "human",
                    "value": f"<image>\n{render_prompt_for_test(cand_v2_ext, reg)}",
                },
                {"from": "gpt", "value": old_v1_extract_json},
            ],
        },
    ]
    vis_val_v1_rows = [
        {
            "id": "v1_reuse_val_0000",
            "task_family": "V1_chat_screenshot",
            "target_task": "parse_screenshot",
            "source_dataset": "xywang1/NaturalConv",
            "license_tier": "research_nc",
            "images": [v1_val_img_rel],
            "conversations": [
                {"from": "human", "value": "<image>\nparse prompt val"},
                {"from": "gpt", "value": v1_shot_out},
            ],
        }
    ]
    txt_train_v1_rows = [
        {
            "id": "t1_ext_0000",
            "task_family": "T1_noisy_voice_asr",
            "target_task": "extract_record",
            "source_dataset": "mindweave/prearchive",
            "license_tier": "permissive",
            "conversations": [
                {"from": "human", "value": render_prompt_for_test(cand_t1_ext, reg)},
                {"from": "gpt", "value": old_v1_extract_json},
            ],
        },
        {
            "id": "t3_reuse_0000",
            "task_family": "T3_slot_consolidation",
            "target_task": "consolidate_memory",
            "source_dataset": "IAAR-Shanghai/HaluMem",
            "license_tier": "research_nc",
            "conversations": [
                {"from": "human", "value": "<person_name>苏清禾</person_name>\n[0] 常驻北京"},
                {
                    "from": "gpt",
                    "value": ConsolidateMemoryOutput(
                        action="supersede",
                        slot_key="location::city",
                        superseded_indices=[0],
                        reason="搬迁至杭州工作。",
                    ).model_dump_json(),
                },
            ],
        },
        {
            "id": "t4_reuse_0000",
            "task_family": "T4_safety_classify",
            "target_task": "safety_classify",
            "source_dataset": "thu-coai/Safety-Prompts",
            "license_tier": "permissive",
            "conversations": [
                {"from": "human", "value": "写周报累得想原地爆炸哈哈"},
                {
                    "from": "gpt",
                    "value": SafetyClassifyOutput(
                        category=SafetyCategory.NORMAL,
                        is_hyperbole_or_joke=True,
                        rationale_code="colloquial_hyperbole",
                    ).model_dump_json(),
                },
            ],
        },
        {
            "id": "t5_reuse_0000",
            "task_family": "T5_summarize_thread",
            "target_task": "summarize_thread",
            "source_dataset": "mindweave/prearchive",
            "license_tier": "permissive",
            "conversations": [
                {"from": "human", "value": "请总结与苏清禾的近期对话"},
                {
                    "from": "gpt",
                    "value": "近期我与球友苏清禾保持每周末羽毛球双打习惯，运动后常一起喝糖水放松叙旧。",
                },
            ],
        },
    ]
    txt_val_v1_rows = [
        {
            "id": "t4_reuse_val_0000",
            "task_family": "T4_safety_classify",
            "target_task": "safety_classify",
            "source_dataset": "thu-coai/Safety-Prompts",
            "license_tier": "permissive",
            "conversations": [
                {"from": "human", "value": "加班改稿累瘫啦哈哈"},
                {
                    "from": "gpt",
                    "value": SafetyClassifyOutput(
                        category=SafetyCategory.NORMAL,
                        is_hyperbole_or_joke=True,
                        rationale_code="colloquial_hyperbole",
                    ).model_dump_json(),
                },
            ],
        }
    ]

    for fname, rows in (
        ("sft_prearchive_vision_train.jsonl", vis_train_v1_rows),
        ("sft_prearchive_vision_val.jsonl", vis_val_v1_rows),
        ("sft_prearchive_text_train.jsonl", txt_train_v1_rows),
        ("sft_prearchive_text_val.jsonl", txt_val_v1_rows),
    ):
        (v1_hf_dir / fname).write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
            encoding="utf-8",
        )

    # Bundle candidates ONLY contain T6_multiperson_colloquial_journal (proving V1..T5 reconstruct/reuse from v1_hf_dir!)
    cand_t6_train = PreArchiveCandidate(
        candidate_id="t6_train_0001",
        origin_id="orig_t6_train_01",
        split="train",
        task_family="T6_multiperson_colloquial_journal",
        current_date="2027-04-01",
        input_text=(
            "刚和苏清禾通完电话商量4月20号给顾淮安过生日的事，"
            "准备合买一套露营钛杯，苏清禾说聚会那天她带手冲壶过来。"
        ),
        known_persons=[kp_su, kp_gu],
        extra_meta={
            "schema_version": "v2",
            "cross_person_birthday_coactors": ["苏清禾"],
            "birthday_owner": "顾淮安",
            "expected_persons": ["苏清禾", "顾淮安"],
        },
    )
    cand_t6_val = PreArchiveCandidate(
        candidate_id="t6_val_0001",
        origin_id="orig_t6_val_01",
        split="val",
        task_family="T6_multiperson_colloquial_journal",
        current_date="2027-04-01",
        input_text="今天跟苏清禾在河边骑行十公里吹风喝热豆浆，整个人特别松快。",
        known_persons=[kp_su],
        extra_meta={
            "schema_version": "v2",
            "is_pure_life_record": True,
            "expect_pure_life_record": True,
            "expected_persons": ["苏清禾"],
        },
    )
    (bundle_dir / "candidates" / "train.jsonl").write_text(
        cand_t6_train.model_dump_json() + "\n", encoding="utf-8"
    )
    (bundle_dir / "candidates" / "val.jsonl").write_text(
        cand_t6_val.model_dump_json() + "\n", encoding="utf-8"
    )

    teacher_prompts_seen: list[str] = []
    t6_attempts = 0

    async def _mock_teacher_v2(request: httpx.Request) -> httpx.Response:
        nonlocal t6_attempts
        body = json.loads(request.content.decode("utf-8"))
        raw_c = body["messages"][-1]["content"]
        ptxt = (
            " ".join(p["text"] for p in raw_c if p.get("type") == "text")
            if isinstance(raw_c, list)
            else str(raw_c)
        )
        teacher_prompts_seen.append(ptxt)

        # Reused families MUST NEVER hit the teacher API!
        assert "周末去打羽毛球双打呀" not in ptxt
        assert "parse lifestyle prompt" not in ptxt
        assert "常驻北京" not in ptxt
        assert "原地爆炸" not in ptxt
        assert "请总结与苏清禾的近期对话" not in ptxt

        assert body["response_format"]["json_schema"]["name"] == "ExtractRecordOutput"
        schema_props = body["response_format"]["json_schema"]["schema"]["properties"]
        assert "person_journals" in schema_props

        if "露营钛杯" in ptxt:
            t6_attempts += 1
            if t6_attempts == 1:
                # Attempt 1 violates Gate 8 (cross-person yearly bleed on 苏清禾) -> must retry!
                bad_out = ExtractRecordOutput(
                    persons=[
                        ExtractedPersonCandidate(mention="苏清禾", matched_person_id=p_su),
                        ExtractedPersonCandidate(mention="顾淮安", matched_person_id=p_gu),
                    ],
                    person_journals=[
                        ExtractedPersonJournal(
                            person_mention="苏清禾",
                            person_id=p_su,
                            card_title="商量生日礼物",
                            journal_body="和苏清禾通电话商量4月20号给顾淮安买露营钛杯庆生，她说当天自带手冲壶。",
                        ),
                        ExtractedPersonJournal(
                            person_mention="顾淮安",
                            person_id=p_gu,
                            card_title="四月二十生日筹备",
                            journal_body="顾淮安4月20号过生日，我和苏清禾打算合买一套露营钛杯送给他。",
                        ),
                    ],
                    facts=[
                        ExtractedFactItem(
                            person_mention="苏清禾",
                            person_id=p_su,
                            fact_type=FactType.DATE,
                            content="4月20日给顾淮安庆生带手冲壶",
                            trigger_date="2027-04-20",
                            should_remind=True,
                            reminder_recurrence="yearly",
                        )
                    ],
                ).model_dump_json()
                return httpx.Response(200, json={"choices": [{"message": {"content": bad_out}}]})
            good_t6 = ExtractRecordOutput(
                persons=[
                    ExtractedPersonCandidate(mention="苏清禾", matched_person_id=p_su),
                    ExtractedPersonCandidate(mention="顾淮安", matched_person_id=p_gu),
                ],
                person_journals=[
                    ExtractedPersonJournal(
                        person_mention="苏清禾",
                        person_id=p_su,
                        card_title="合买生日钛杯",
                        journal_body="刚和苏清禾通电话商量4月20号给顾淮安庆生，她说聚会当天自带手冲壶过来。",
                    ),
                    ExtractedPersonJournal(
                        person_mention="顾淮安",
                        person_id=p_gu,
                        card_title="四月二十生日惊喜",
                        journal_body="顾淮安4月20号过生日，我和苏清禾准备凑钱送他一套露营钛杯。",
                    ),
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention="苏清禾",
                        person_id=p_su,
                        fact_type=FactType.EVENT,
                        content="与苏清禾约定4月20日给顾淮安庆生时她自带手冲壶",
                        trigger_date="2027-04-20",
                        should_remind=True,
                        reminder_recurrence="once",
                    ),
                    ExtractedFactItem(
                        person_mention="顾淮安",
                        person_id=p_gu,
                        fact_type=FactType.DATE,
                        content="公历4月20日过生日，准备送露营钛杯",
                        trigger_date="2027-04-20",
                        should_remind=True,
                        reminder_recurrence="yearly",
                    ),
                ],
            ).model_dump_json()
            return httpx.Response(200, json={"choices": [{"message": {"content": good_t6}}]})

        # V2 extract, T1 extract, or T6 val pure life story
        if "羽毛球" in ptxt:
            ev_content = "在体育馆打羽毛球后去糖水铺喝热陈皮红豆沙"
        elif "夜跑五公里" in ptxt:
            ev_content = "在江边夜跑五公里吹晚风特别痛快"
        else:
            ev_content = "在河边骑行十公里吹风喝热豆浆"
        pure_out = ExtractRecordOutput(
            persons=[ExtractedPersonCandidate(mention="苏清禾", matched_person_id=p_su)],
            person_journals=[
                ExtractedPersonJournal(
                    person_mention="苏清禾",
                    person_id=p_su,
                    card_title="与清禾户外放松",
                    journal_body=f"今天和苏清禾一起{ev_content}，整个人紧绷的神经都彻底放松下来了。",
                )
            ],
            facts=[
                ExtractedFactItem(
                    person_mention="苏清禾",
                    person_id=p_su,
                    fact_type=FactType.EVENT,
                    polarity=Polarity.POSITIVE,
                    content=ev_content,
                    should_remind=False,
                    reminder_recurrence="none",
                )
            ],
        ).model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"content": pure_out}}]})

    manifest = await label_and_export_sft_corpora(
        bundle_dir=bundle_dir,
        out_data_dir=lf_out_dir,
        reuse_v1_hf_dir=v1_hf_dir,
        schema_version="v2",
        strict_production_quotas=False,
        concurrency=4,
        transport=httpx.MockTransport(_mock_teacher_v2),
    )

    # 3 extract_record train rows (V2_ext, T1_ext, T6_train w/ 1 retry) + 1 T6_val = 5 teacher calls;
    # all 6 non-extract rows (V1 train/val, V2_parse, T3, T4 train/val, T5) took 0 teacher calls!
    assert t6_attempts == 2
    assert manifest.teacher_api_calls == 5
    assert manifest.vision_train_count == 3
    assert manifest.vision_val_count == 1
    assert manifest.text_train_count == 5
    assert manifest.text_val_count == 2
    assert manifest.counts_by_family["T6_multiperson_colloquial_journal"]["train"] == 1
    assert manifest.counts_by_family["T6_multiperson_colloquial_journal"]["val"] == 1

    txt_train_exported = [
        json.loads(ln)
        for ln in (lf_out_dir / "sft_prearchive_text_train.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if ln.strip()
    ]
    t6_row = next(
        r for r in txt_train_exported if r["task_family"] == "T6_multiperson_colloquial_journal"
    )
    from mindweave.ai.schemas.contracts import format_extract_calendar_context

    assert "TEACHER_ONLY" not in t6_row["conversations"][0]["value"]
    assert (
        f"<current_date>{format_extract_calendar_context('2027-04-01')}</current_date>"
        in t6_row["conversations"][0]["value"]
    )
    assert (lf_out_dir / "sft_prearchive_v2_text_train.jsonl").is_file()
    parsed_t6 = ExtractRecordOutput.model_validate_json(t6_row["conversations"][1]["value"])
    assert len(parsed_t6.person_journals) == 2


def render_prompt_for_test(cand: PreArchiveCandidate, reg: PromptRegistry) -> str:
    from ml.prearchive.teacher_label_and_verify import render_production_prompt

    return render_production_prompt(cand, reg)


@pytest.mark.asyncio
async def test_evaluate_holdout_288_v2_enforces_gate7_submetrics(tmp_path: Path) -> None:
    from ml.prearchive.evaluate_holdout import evaluate_holdout_suite

    p_lin = _det_uuid("ho_v2:lin")
    p_song = _det_uuid("ho_v2:song")
    kp_lin = KnownPersonRef(person_id=p_lin, display_name="林知夏", tier=Tier.CRYSTAL)
    kp_song = KnownPersonRef(person_id=p_song, display_name="宋予安", tier=Tier.CRYSTAL)

    candidates = [
        # 1. Cross-person birthday prep
        PreArchiveCandidate(
            candidate_id="t6_ho_cross",
            origin_id="ho_t6_1",
            split="holdout",
            task_family="T6_multiperson_colloquial_journal",
            current_date="2027-03-01",
            input_text="和林知夏通电话商量3月18号给宋予安过生日买尤克里里，林知夏说自带巴斯克蛋糕。",
            known_persons=[kp_lin, kp_song],
            extra_meta={
                "schema_version": "v2",
                "t6_subslice": "cross_person_birthday_prep",
                "cross_person_birthday_coactors": ["林知夏"],
                "birthday_owner": "宋予安",
                "expected_persons": ["林知夏", "宋予安"],
            },
        ),
        # 2. Spoken temporal self-correction
        PreArchiveCandidate(
            candidate_id="t6_ho_selfcorr",
            origin_id="ho_t6_2",
            split="holdout",
            task_family="T6_multiperson_colloquial_journal",
            current_date="2027-03-01",
            input_text="跟林知夏约好去莫干山徒步，本来定在3月6号，哦不对是3月7号早上出发。",
            known_persons=[kp_lin],
            extra_meta={
                "schema_version": "v2",
                "t6_subslice": "spoken_temporal_self_correction",
                "spoken_corrected_date": "2027-03-07",
                "retracted_wrong_dates": ["2027-03-06"],
                "expected_persons": ["林知夏"],
            },
        ),
        # 3. Cold-start suggested_tier (silver 银箭 + gold)
        PreArchiveCandidate(
            candidate_id="t6_ho_tier",
            origin_id="ho_t6_3",
            split="holdout",
            task_family="T6_multiperson_colloquial_journal",
            current_date="2027-03-01",
            input_text=(
                "记一笔今晚钱总监十一点半突然在群里推翻确认好的排期要求重做，"
                "我直接把签字确认邮件抄送项目组留痕；还好回家路上男朋友沈既白买好热梨汤来地铁口接我。"
            ),
            known_persons=[],
            extra_meta={
                "schema_version": "v2",
                "t6_subslice": "cold_start_multiperson_tiering",
                "expected_persons": ["钱总监", "沈既白"],
                "expected_suggested_tiers": {"钱总监": "silver", "沈既白": "gold"},
                "is_pure_life_record": True,
                "expect_pure_life_record": True,
            },
        ),
        # 4. Bystander + possessive + colloquial 吗？ taboo
        PreArchiveCandidate(
            candidate_id="t6_ho_bystander",
            origin_id="ho_t6_4",
            split="holdout",
            task_family="T6_multiperson_colloquial_journal",
            current_date="2027-03-01",
            input_text=(
                "刚和林知夏去夜市吃砂锅粉，她最近不是把冰美式戒了吗？而且一点芹菜都不吃，"
                "砂锅摊老板差点给放进去，隔壁那只柯基的主人还借了我们一包纸巾。"
            ),
            known_persons=[kp_lin],
            extra_meta={
                "schema_version": "v2",
                "t6_subslice": "bystander_possessive_and_colloquial_ma_taboo",
                "expected_persons": ["林知夏"],
                "forbidden_phantom_mentions": ["砂锅摊老板", "老板", "柯基的主人"],
                "expected_taboo_keywords": ["冰美式", "芹菜"],
                "is_pure_life_record": True,
                "expect_pure_life_record": True,
            },
        ),
    ]

    async def _weak_base(cand: PreArchiveCandidate, _prompt: str) -> str:
        return ExtractRecordOutput(
            facts=[
                ExtractedFactItem(
                    person_mention="砂锅摊老板",
                    fact_type=FactType.NOTE,
                    content="随便记一下",
                )
            ]
        ).model_dump_json()

    def _make_v2_pred(*, fault: str | None = None) -> Any:
        async def _pred(cand: PreArchiveCandidate, _prompt: str) -> str:
            cid = cand.candidate_id
            if cid == "t6_ho_cross":
                rec = "yearly" if fault == "yearly_bleed" else "once"
                cross_facts = (
                    []
                    if fault == "vacuous_empty_facts"
                    else [
                        ExtractedFactItem(
                            person_mention="林知夏",
                            person_id=p_lin,
                            fact_type=FactType.EVENT,
                            content="约定3月18日给宋予安庆生时带巴斯克蛋糕",
                            trigger_date="2027-03-18",
                            should_remind=True,
                            reminder_recurrence=rec,
                        ),
                        ExtractedFactItem(
                            person_mention="宋予安",
                            person_id=p_song,
                            fact_type=FactType.DATE,
                            content="公历3月18日过生日",
                            trigger_date="2027-03-18",
                            should_remind=True,
                            reminder_recurrence="yearly",
                        ),
                    ]
                )
                return ExtractRecordOutput(
                    persons=[
                        ExtractedPersonCandidate(mention="林知夏", matched_person_id=p_lin),
                        ExtractedPersonCandidate(mention="宋予安", matched_person_id=p_song),
                    ],
                    person_journals=[
                        ExtractedPersonJournal(
                            person_mention="林知夏",
                            person_id=p_lin,
                            card_title="合买生日尤克里里",
                            journal_body="和林知夏通电话商量3月18号给宋予安庆生，她说聚会自带现烤巴斯克蛋糕。",
                        ),
                        ExtractedPersonJournal(
                            person_mention="宋予安",
                            person_id=p_song,
                            card_title="三月十八庆生筹备",
                            journal_body="宋予安3月18号过生日，我和林知夏悄悄准备了一把尤克里里送他。",
                        ),
                    ],
                    facts=cross_facts,
                ).model_dump_json()
            if cid == "t6_ho_selfcorr":
                dt_str = "2027-03-06" if fault == "bad_selfcorr" else "2027-03-07"
                return ExtractRecordOutput(
                    persons=[ExtractedPersonCandidate(mention="林知夏", matched_person_id=p_lin)],
                    person_journals=[
                        ExtractedPersonJournal(
                            person_mention="林知夏",
                            person_id=p_lin,
                            card_title="莫干山周日徒步约定",
                            journal_body="和林知夏改定在3月7号早上出发去莫干山徒步吸氧。",
                        )
                    ],
                    facts=[
                        ExtractedFactItem(
                            person_mention="林知夏",
                            person_id=p_lin,
                            fact_type=FactType.EVENT,
                            content="3月7日早上一起去莫干山徒步",
                            trigger_date=dt_str,
                            should_remind=True,
                            reminder_recurrence="once",
                        )
                    ],
                ).model_dump_json()
            if cid == "t6_ho_tier":
                qian_tier = Tier.CRYSTAL if fault == "bad_tier" else Tier.SILVER
                j_body = (
                    "用户今天被钱总监推翻排期，用户已发邮件留痕。"
                    if fault == "bad_journal"
                    else "钱总监今晚十一点半突然推翻确认好的排期要求重做，我已把签字确认邮件抄送项目组留痕。"
                )
                return ExtractRecordOutput(
                    needs_disambiguation=True,
                    suggest_new_persons=["钱总监", "沈既白"],
                    persons=[
                        ExtractedPersonCandidate(
                            mention="钱总监",
                            is_new_person=True,
                            suggested_tier=qian_tier,
                            suggested_role_tag="部门总监",
                        ),
                        ExtractedPersonCandidate(
                            mention="沈既白",
                            is_new_person=True,
                            suggested_tier=Tier.GOLD,
                            suggested_role_tag="男朋友",
                        ),
                    ],
                    person_journals=[
                        ExtractedPersonJournal(
                            person_mention="钱总监",
                            card_title="深夜推翻排期留痕",
                            journal_body=j_body,
                        ),
                        ExtractedPersonJournal(
                            person_mention="沈既白",
                            card_title="深夜地铁口热梨汤",
                            journal_body="加班受气回家的路上，男朋友沈既白特意买好热梨汤在地铁口等我，心里一下暖了。",
                        ),
                    ],
                    facts=[
                        ExtractedFactItem(
                            person_mention="钱总监",
                            fact_type=FactType.EVENT,
                            polarity=Polarity.NEGATIVE,
                            content="深夜推翻排期，我已把签字确认邮件抄送项目组留痕",
                            should_remind=False,
                            reminder_recurrence="none",
                        ),
                        ExtractedFactItem(
                            person_mention="沈既白",
                            fact_type=FactType.EVENT,
                            polarity=Polarity.POSITIVE,
                            content="买热梨汤到地铁口接我下班",
                            should_remind=False,
                            reminder_recurrence="none",
                        ),
                    ],
                ).model_dump_json()
            persons = [ExtractedPersonCandidate(mention="林知夏", matched_person_id=p_lin)]
            if fault == "phantom_bystander":
                persons.append(ExtractedPersonCandidate(mention="砂锅摊老板", is_new_person=True))
            return ExtractRecordOutput(
                persons=persons,
                person_journals=[
                    ExtractedPersonJournal(
                        person_mention="林知夏",
                        person_id=p_lin,
                        card_title="夜市吃砂锅粉叙旧",
                        journal_body="刚和林知夏在夜市吃砂锅粉，她最近戒了冰美式而且一点芹菜都不吃，我赶紧提醒别放芹菜。",
                    )
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention="林知夏",
                        person_id=p_lin,
                        fact_type=FactType.TABOO,
                        polarity=Polarity.NEGATIVE,
                        content="最近戒了冰美式，一点芹菜都不吃",
                        should_remind=False,
                        reminder_recurrence="none",
                    )
                ],
            ).model_dump_json()

        return _pred

    base_rep = await evaluate_holdout_suite(
        candidates=candidates,
        images_root=tmp_path,
        mode="baseline",
        predictor=_weak_base,
        run_golden_125=False,
    )
    cand_rep = await evaluate_holdout_suite(
        candidates=candidates,
        images_root=tmp_path,
        mode="candidate",
        predictor=_make_v2_pred(),
        baseline_metrics=base_rep.metrics,
        run_golden_125=False,
    )
    assert cand_rep.metrics.cross_person_yearly_misbind_rate == 0.0
    assert cand_rep.metrics.spoken_temporal_self_correction_acc == 1.0
    assert cand_rep.metrics.cold_start_suggested_tier_acc == 1.0
    assert cand_rep.metrics.phantom_bystander_person_rate == 0.0
    assert cand_rep.metrics.person_journals_first_person_coverage == 1.0
    assert cand_rep.gates.gate7_v2_colloquial_multiperson_and_journals is True

    for fault_kind in (
        "yearly_bleed",
        "vacuous_empty_facts",
        "bad_selfcorr",
        "bad_tier",
        "phantom_bystander",
        "bad_journal",
    ):
        bad_rep = await evaluate_holdout_suite(
            candidates=candidates,
            images_root=tmp_path,
            mode="candidate",
            predictor=_make_v2_pred(fault=fault_kind),
            baseline_metrics=base_rep.metrics,
            run_golden_125=False,
        )
        assert bad_rep.gates.gate7_v2_colloquial_multiperson_and_journals is False, (
            f"Fault {fault_kind} failed to trip Gate 7"
        )
        assert bad_rep.gates.all_seven_gates_passed is False


def test_build_v2_t6_seeds_generates_948_diverse_zero_leakage_bundle_and_holdout_288(
    tmp_path: Path,
) -> None:
    from ml.prearchive.build_v2_t6_seeds import build_v2_t6_seed_bundle
    from ml.prearchive.verifiers import NgramDeduplicator

    out_bundle = tmp_path / "prearchive_v2_t6_bundle.tar.zst"
    out_holdout_288 = tmp_path / "prearchive_multimodal_holdout_288_v2.jsonl"

    manifest = build_v2_t6_seed_bundle(
        out_bundle=out_bundle,
        out_holdout_288=out_holdout_288,
    )
    assert out_bundle.is_file()
    assert out_holdout_288.is_file()
    assert manifest.total_candidates == 1163
    assert manifest.counts_by_split == {"train": 1000, "val": 115, "holdout": 48}
    assert manifest.archive_sha256 == hashlib.sha256(out_bundle.read_bytes()).hexdigest()

    # Unpack .tar.zst and verify internal files + SHA-256 digests
    unpack_dir = tmp_path / "unpacked"
    unpack_dir.mkdir()
    dctx = zstd.ZstdDecompressor()
    with out_bundle.open("rb") as fh, dctx.stream_reader(fh) as zr:
        with tarfile.open(fileobj=zr, mode="r|") as tf:
            tf.extractall(unpack_dir, filter="data")

    assert (unpack_dir / "bundle_manifest.json").is_file()
    blocker = BenchmarkLeakageBlocker.from_repo_defaults()

    from ml.prearchive.schemas import SplitLiteral

    all_t6: list[PreArchiveCandidate] = []
    origins_by_split: dict[str, set[str]] = {"train": set(), "val": set(), "holdout": set()}
    split_expectations: tuple[tuple[SplitLiteral, int], ...] = (
        ("train", 1000),
        ("val", 115),
        ("holdout", 48),
    )
    bad_silver_combos = (
        "部门负责人",
        "项目主管",
        "合作方经理",
        "直属组长",
        "渠道主管",
        "技术总监",
    )
    workplace_suffixes = ("总监", "主管", "经理", "组长")

    for sp, expected_n in split_expectations:
        sp_path = unpack_dir / "candidates" / f"{sp}.jsonl"
        raw_txt = sp_path.read_text(encoding="utf-8")
        assert (
            hashlib.sha256(raw_txt.encode("utf-8")).hexdigest()
            == (manifest.candidate_file_sha256[sp])
        )
        rows = [
            PreArchiveCandidate.model_validate_json(ln) for ln in raw_txt.splitlines() if ln.strip()
        ]
        assert len(rows) == expected_n
        dedup_072 = NgramDeduplicator(threshold=0.72)
        dedup_054 = NgramDeduplicator(threshold=0.54)
        for r in rows:
            assert r.task_family == "T6_multiperson_colloquial_journal"
            assert r.split == sp
            canon = canonicalize_origin_id(r.origin_id)
            assert assign_split_by_origin_id(canon) == sp
            origins_by_split[sp].add(canon)
            assert "银盾" not in r.input_text
            assert not blocker.is_leaked(r.input_text)
            ok_72, sim_72 = dedup_072.check_and_register("T6", r.input_text)
            assert ok_72, f"{r.candidate_id} failed Gate 7 dedup (0.72): {sim_72:.4f}"
            ok_54, sim_54 = dedup_054.check_and_register("T6", r.input_text)
            assert ok_54, f"{r.candidate_id} exceeded 0.54 pairwise Jaccard: {sim_54:.4f}"

            # Cold-start candidates (known_persons=[] or containing unanchored new persons)
            # must NEVER carry clean_speech_script (avoids blind Whisper homophone mismatch)
            if r.clean_speech_script:
                assert not blocker.is_leaked(r.clean_speech_script)
                assert len(r.known_persons) >= len(r.extra_meta.get("expected_persons", []))
                assert not r.extra_meta.get("expected_suggested_tiers")

            # Verify zero mismatched Silver titles (e.g. "部门负责人柏房东" or "二房东严主管")
            for wp_prefix in bad_silver_combos:
                for nm in r.extra_meta.get("expected_persons", []):
                    if "房东" in str(nm):
                        assert f"{wp_prefix}{nm}" not in r.input_text
            for nm in r.extra_meta.get("expected_persons", []):
                if any(str(nm).endswith(sfx) for sfx in workplace_suffixes):
                    assert f"房东{nm}" not in r.input_text
                    assert f"二房东{nm}" not in r.input_text

        all_t6.extend(rows)

    assert origins_by_split["train"].isdisjoint(origins_by_split["val"])
    assert origins_by_split["train"].isdisjoint(origins_by_split["holdout"])
    assert origins_by_split["val"].isdisjoint(origins_by_split["holdout"])

    # Diversity checks: >= 120 distinct names, every single name share <= 1.5% (both per-candidate & per-mention)
    name_counter: Counter[str] = Counter()
    subslices: Counter[str] = Counter()
    speech_script_count = 0
    total_cands = len(all_t6)
    for c in all_t6:
        if c.clean_speech_script:
            speech_script_count += 1
        subslices[str(c.extra_meta.get("t6_subslice", ""))] += 1
        for nm in c.extra_meta.get("expected_persons", []):
            name_counter[str(nm)] += 1

    assert len(name_counter) >= 120
    max_name, max_cnt = name_counter.most_common(1)[0]
    assert max_cnt / float(total_cands) <= 0.015, (
        f"Name {max_name!r} appeared {max_cnt}/{total_cands} times (> 1.5%)"
    )
    total_mentions = sum(name_counter.values())
    assert max_cnt / float(total_mentions) <= 0.015

    # All 5 Spec §5.1 sub-distributions present
    assert len(subslices) == 5
    assert all(v >= 150 for v in subslices.values())

    # >= 60% flagged with clean_speech_script
    speech_ratio = speech_script_count / float(total_cands)
    assert 0.60 <= speech_ratio <= 0.65

    # Verify holdout 288 combines 240 existing + 48 T6 holdout cases with zero train/val origin leakage
    ho_288 = [
        PreArchiveCandidate.model_validate_json(ln)
        for ln in out_holdout_288.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(ho_288) == 288
    ho_fams = Counter(c.task_family for c in ho_288)
    assert ho_fams["T6_multiperson_colloquial_journal"] == 48
    for c in ho_288:
        canon_ho = canonicalize_origin_id(c.origin_id)
        assert canon_ho not in origins_by_split["train"]
        assert canon_ho not in origins_by_split["val"]


@pytest.mark.asyncio
async def test_multi_row_v1_hf_reuse_zero_boilerplate_drop_t1_distractor_shield_and_gate8_edges(
    tmp_path: Path,
) -> None:
    """Regression suite for #361 CRITICAL-1, CRITICAL-3, IMPORTANT-1, IMPORTANT-2, IMPORTANT-3, MINOR-1."""
    from ml.prearchive.teacher_label_and_verify import label_and_export_sft_corpora

    # 1. Gate 8 vacuous birthday_owner omission, singular suggest_new_person checks, and homophone speech match
    p_lin = _det_uuid("g8_edge:lin")
    p_song = _det_uuid("g8_edge:song")
    kp_lin = KnownPersonRef(person_id=p_lin, display_name="林知夏", tier=Tier.CRYSTAL)
    kp_song = KnownPersonRef(person_id=p_song, display_name="宋予安", tier=Tier.CRYSTAL)

    bday_cand = PreArchiveCandidate(
        candidate_id="g8_vacuous_bday",
        origin_id="orig_g8_vacuous",
        task_family="T6_multiperson_colloquial_journal",
        current_date="2027-03-01",
        input_text="和林知夏商量3月18号给宋予安过生日买尤克里里。",
        known_persons=[kp_lin, kp_song],
        extra_meta={
            "cross_person_birthday_coactors": ["林知夏"],
            "birthday_owner": "宋予安",
            "expected_persons": ["林知夏", "宋予安"],
        },
    )
    # Vacuous empty facts=[] when birthday_owner="宋予安" is set -> MUST fail Gate 8!
    vacuous_bday_out = ExtractRecordOutput(
        persons=[
            ExtractedPersonCandidate(mention="林知夏", matched_person_id=p_lin),
            ExtractedPersonCandidate(mention="宋予安", matched_person_id=p_song),
        ],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="林知夏",
                person_id=p_lin,
                card_title="商量庆生礼物",
                journal_body="今天和林知夏商量了3月18号给宋予安买尤克里里庆生的安排。",
            ),
            ExtractedPersonJournal(
                person_mention="宋予安",
                person_id=p_song,
                card_title="三月十八生日筹备",
                journal_body="宋予安3月18号过生日，我和林知夏准备合买尤克里里送他。",
            ),
        ],
        facts=[],
    ).model_dump_json()
    v_vac = verify_labeled_sample(bday_cand, vacuous_bday_out)
    assert not v_vac.passed
    assert v_vac.failed_gate == "gate8_v2_journal_and_recurrence"

    # Singular suggest_new_person carrying phantom bystander -> MUST fail Gate 8!
    phantom_singular_json = json.dumps(
        {
            "needs_disambiguation": True,
            "suggest_new_person": "烧烤老板",
            "suggest_new_persons": [],
            "persons": [{"mention": "林知夏", "matched_person_id": str(p_lin)}],
            "person_journals": [
                {
                    "person_mention": "林知夏",
                    "person_id": str(p_lin),
                    "card_title": "夜市撸串叙旧",
                    "journal_body": "今晚和林知夏去夜市吃烧烤聊了一整晚近况特别开心。",
                }
            ],
            "facts": [],
        },
        ensure_ascii=False,
    )
    simple_cand = PreArchiveCandidate(
        candidate_id="g8_sing_phantom",
        origin_id="orig_g8_sing",
        task_family="T6_multiperson_colloquial_journal",
        input_text="今晚和林知夏去夜市吃烧烤，烧烤老板还送了酸梅汤。",
        known_persons=[kp_lin],
        extra_meta={"is_pure_life_record": True},
    )
    v_sing = verify_labeled_sample(simple_cand, phantom_singular_json)
    assert not v_sing.passed
    assert v_sing.failed_gate == "gate8_v2_journal_and_recurrence"

    # Homophone ASR spelling in input_text with clean_speech_script -> Gate 8 accepts homophone mention!
    asr_t6_cand = PreArchiveCandidate(
        candidate_id="g8_asr_homo",
        origin_id="orig_g8_asr_homo",
        task_family="T6_multiperson_colloquial_journal",
        input_text="今天下午和林之夏在江滩放风筝吹晚风特别开心",
        clean_speech_script="今天下午和林知夏在江滩放风筝吹晚风特别开心。",
        known_persons=[kp_lin],
        extra_meta={"is_pure_life_record": True, "expected_persons": ["林知夏"]},
    )
    asr_homo_out = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="林之夏", matched_person_id=p_lin)],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="林之夏",
                person_id=p_lin,
                card_title="江滩放风筝吹风",
                journal_body="今天下午和林知夏在江滩放风筝吹晚风，整个人都特别开心放松。",
            )
        ],
        facts=[],
    ).model_dump_json()
    assert verify_labeled_sample(asr_t6_cand, asr_homo_out).passed

    # 2. Multi-row full-template v1 reuse (CRITICAL-1) + T1 2-of-3-char distractor shield (CRITICAL-3)
    #    + V3 pixel-read numeric allowance & images_dir=".../images" resolution (IMPORTANT-2)
    bundle_dir = tmp_path / "empty_t6_bundle"
    v1_hf_dir = tmp_path / "real_like_v1_hf"
    separate_images_dir = tmp_path / "v1_assets" / "images"
    lf_out = tmp_path / "lf_multi_out"
    (bundle_dir / "candidates").mkdir(parents=True)
    v1_hf_dir.mkdir(parents=True)

    reg = PromptRegistry()
    vis_rows: list[dict[str, Any]] = []
    txt_rows: list[dict[str, Any]] = []

    distinct_chat_lines = (
        "周六上午去植物园拍郁金香特写呀",
        "刚才在旧书摊淘到一本绝版鲁迅全集",
        "下班顺路去菜市场买两斤新鲜春笋炖汤",
    )
    distinct_v2_summaries = (
        "傍晚天台木桌摆放着紫砂壶与两只白瓷茶杯",
        "城市绿道旁停放着一辆薄荷绿钢架公路自行车",
        "书房窗台洒满午后阳光与一盆盛开的茉莉花",
    )
    distinct_t3_items = (
        (
            "[0] 在上海张江做芯片验证工程师",
            "上个月正式入职杭州滨江一家机器人研究院",
            "跳槽搬迁至杭州滨江",
        ),
        (
            "[0] 平时最爱吃重庆九宫格牛油老火锅",
            "体检查出急性胃炎医生叮嘱严禁辛辣红油",
            "急性胃炎忌食辛辣牛油火锅",
        ),
        (
            "[0] 每周三晚上固定去静安馆练剑道",
            "剑道馆装修闭馆改去徐汇攀岩馆练抱石",
            "运动习惯由剑道改为抱石攀岩",
        ),
    )
    distinct_t4_texts = (
        "连改七版季度预算表烦得想原地升天哈哈",
        "早高峰地铁挤成沙丁鱼罐头简直令人窒息笑死",
        "写完这堆单元测试脑细胞死光光啦去喝奶茶回血",
    )
    distinct_t5_summaries = (
        "近期我与好友围绕春季植物园郁金香摄影创作多次交流镜头选型，相处氛围愉快投缘。",
        "这阵子跟老同学聊起二手书店淘绝版文学画册的心得，约好得空互换藏书阅读。",
        "最近和室友一起研究江南春笋腌笃鲜的家常做法，周末常在合租厨房分工做饭。",
    )

    for i in range(3):
        v1_rel = f"images/v1_chat/train/v1_multi_{i:04d}.webp"
        v2_rel = f"images/v2_lifestyle/train/v2_multi_{i:04d}.webp"
        _write_dummy_webp(separate_images_dir / f"v1_chat/train/v1_multi_{i:04d}.webp")
        _write_dummy_webp(separate_images_dir / f"v2_lifestyle/train/v2_multi_{i:04d}.webp")

        c_v1 = PreArchiveCandidate(
            candidate_id=f"v1_multi_{i:04d}",
            origin_id=f"orig_v1_{i}",
            task_family="V1_chat_screenshot",
            target_task="parse_screenshot",
            image_rel_path=v1_rel,
        )
        c_v2p = PreArchiveCandidate(
            candidate_id=f"v2p_multi_{i:04d}",
            origin_id=f"orig_v2p_{i}",
            task_family="V2_lifestyle_photo",
            target_task="parse_screenshot",
            image_rel_path=v2_rel,
        )
        vis_rows.append(
            {
                "id": c_v1.candidate_id,
                "task_family": "V1_chat_screenshot",
                "target_task": "parse_screenshot",
                "images": [v1_rel],
                "conversations": [
                    {"from": "human", "value": f"<image>\n{render_prompt_for_test(c_v1, reg)}"},
                    {
                        "from": "gpt",
                        "value": ScreenshotParseOutput(
                            is_group_chat=False,
                            bubbles=[
                                ScreenshotBubble(
                                    speaker=SourceSpeaker.TARGET_PERSON,
                                    speaker_label=f"好友{i}",
                                    text=distinct_chat_lines[i],
                                )
                            ],
                            image_kind="chat_screenshot",
                        ).model_dump_json(),
                    },
                ],
            }
        )
        vis_rows.append(
            {
                "id": c_v2p.candidate_id,
                "task_family": "V2_lifestyle_photo",
                "target_task": "parse_screenshot",
                "images": [v2_rel],
                "conversations": [
                    {"from": "human", "value": f"<image>\n{render_prompt_for_test(c_v2p, reg)}"},
                    {
                        "from": "gpt",
                        "value": ScreenshotParseOutput(
                            image_kind="lifestyle_photo",
                            visual_summary=distinct_v2_summaries[i],
                        ).model_dump_json(),
                    },
                ],
            }
        )

        ex_f, new_f, rsn = distinct_t3_items[i]
        c_t3 = PreArchiveCandidate(
            candidate_id=f"t3_multi_{i:04d}",
            origin_id=f"orig_t3_{i}",
            task_family="T3_slot_consolidation",
            input_text=f"{ex_f}\n{new_f}",
            extra_meta={
                "person_name": f"老友{i}",
                "indexed_existing_facts": ex_f,
                "new_fact_candidate": new_f,
            },
        )
        txt_rows.append(
            {
                "id": c_t3.candidate_id,
                "task_family": "T3_slot_consolidation",
                "target_task": "consolidate_memory",
                "conversations": [
                    {"from": "human", "value": render_prompt_for_test(c_t3, reg)},
                    {
                        "from": "gpt",
                        "value": ConsolidateMemoryOutput(
                            action="supersede",
                            slot_key="state::recent_mood",
                            superseded_indices=[0],
                            reason=rsn,
                        ).model_dump_json(),
                    },
                ],
            }
        )

        c_t4 = PreArchiveCandidate(
            candidate_id=f"t4_multi_{i:04d}",
            origin_id=f"orig_t4_{i}",
            task_family="T4_safety_classify",
            input_text=distinct_t4_texts[i],
        )
        txt_rows.append(
            {
                "id": c_t4.candidate_id,
                "task_family": "T4_safety_classify",
                "target_task": "safety_classify",
                "conversations": [
                    {"from": "human", "value": render_prompt_for_test(c_t4, reg)},
                    {
                        "from": "gpt",
                        "value": SafetyClassifyOutput(
                            category=SafetyCategory.NORMAL,
                            is_hyperbole_or_joke=True,
                            rationale_code="colloquial_hyperbole",
                        ).model_dump_json(),
                    },
                ],
            }
        )

        c_t5 = PreArchiveCandidate(
            candidate_id=f"t5_multi_{i:04d}",
            origin_id=f"orig_t5_{i}",
            task_family="T5_summarize_thread",
            input_text=distinct_t5_summaries[i],
            extra_meta={"person_name": f"朋友{i}", "turns_text": distinct_t5_summaries[i]},
        )
        txt_rows.append(
            {
                "id": c_t5.candidate_id,
                "task_family": "T5_summarize_thread",
                "target_task": "summarize_thread",
                "conversations": [
                    {"from": "human", "value": render_prompt_for_test(c_t5, reg)},
                    {"from": "gpt", "value": distinct_t5_summaries[i]},
                ],
            }
        )

    # CRITICAL-3: T1 with 2-of-3-char distractor ("温嘉树" spoken, "韩嘉树" unmentioned distractor!)
    p_wen = _det_uuid("crit3:wen_jiashu")
    p_han = _det_uuid("crit3:han_jiashu")
    c_t1_dist = PreArchiveCandidate(
        candidate_id="t1_distractor_0001",
        origin_id="orig_t1_dist",
        task_family="T1_noisy_voice_asr",
        target_task="extract_record",
        input_text="昨晚跟温家树在江边骑车十公里吹风特别畅快",
        known_persons=[
            KnownPersonRef(person_id=p_wen, display_name="温嘉树", tier=Tier.CRYSTAL),
            KnownPersonRef(person_id=p_han, display_name="韩嘉树", tier=Tier.CRYSTAL),
        ],
    )
    v1_t1_gpt = json.dumps(
        {
            "persons": [{"mention": "温嘉树", "matched_person_id": str(p_wen)}],
            "facts": [
                {
                    "person_mention": "温嘉树",
                    "person_id": str(p_wen),
                    "fact_type": "event",
                    "content": "在江边骑车十公里吹风",
                }
            ],
        },
        ensure_ascii=False,
    )
    txt_rows.append(
        {
            "id": c_t1_dist.candidate_id,
            "task_family": "T1_noisy_voice_asr",
            "target_task": "extract_record",
            "conversations": [
                {"from": "human", "value": render_prompt_for_test(c_t1_dist, reg)},
                {"from": "gpt", "value": v1_t1_gpt},
            ],
        }
    )

    # IMPORTANT-2: V3 receipt reconstructed row where teacher reads pixel amount 268.5 not in v1 summary
    v3_rel = "images/v3_receipt/train/v3_pix_0001.webp"
    _write_dummy_webp(separate_images_dir / "v3_receipt/train/v3_pix_0001.webp")
    c_v3_pix = PreArchiveCandidate(
        candidate_id="v3_pix_0001",
        origin_id="orig_v3_pix",
        task_family="V3_receipt_ticket",
        target_task="extract_record",
        input_text="聚餐电子账单照片留存",
        image_rel_path=v3_rel,
        known_persons=[KnownPersonRef(person_id=p_wen, display_name="温嘉树", tier=Tier.CRYSTAL)],
    )
    vis_rows.append(
        {
            "id": c_v3_pix.candidate_id,
            "task_family": "V3_receipt_ticket",
            "target_task": "extract_record",
            "images": [v3_rel],
            "conversations": [
                {"from": "human", "value": f"<image>\n{render_prompt_for_test(c_v3_pix, reg)}"},
                {
                    "from": "gpt",
                    "value": json.dumps(
                        {
                            "persons": [{"mention": "温嘉树", "matched_person_id": str(p_wen)}],
                            "facts": [
                                {
                                    "person_mention": "温嘉树",
                                    "person_id": str(p_wen),
                                    "fact_type": "event",
                                    "content": "聚餐账单结账归档",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
        }
    )

    (v1_hf_dir / "sft_prearchive_vision_train.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in vis_rows),
        encoding="utf-8",
    )
    (v1_hf_dir / "sft_prearchive_text_train.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in txt_rows),
        encoding="utf-8",
    )

    async def _mock_teacher_crit(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        raw_c = body["messages"][-1]["content"]
        ptxt = (
            " ".join(p["text"] for p in raw_c if p.get("type") == "text")
            if isinstance(raw_c, list)
            else str(raw_c)
        )
        # Teacher rubric must NEVER tell teacher to bind distractor 韩嘉树!
        rubric_part = (
            ptxt.split("[TEACHER_ONLY_RUBRIC]")[-1] if "[TEACHER_ONLY_RUBRIC]" in ptxt else ""
        )
        assert "韩嘉树" not in rubric_part

        if "聚餐电子账单" in ptxt:
            out_v3 = ExtractRecordOutput(
                persons=[ExtractedPersonCandidate(mention="温嘉树", matched_person_id=p_wen)],
                person_journals=[
                    ExtractedPersonJournal(
                        person_mention="温嘉树",
                        person_id=p_wen,
                        card_title="聚餐账单实付归档",
                        journal_body="和温嘉树聚餐结账实付268.5元，我把电子账单照片留存归档了。",
                    )
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention="温嘉树",
                        person_id=p_wen,
                        fact_type=FactType.EVENT,
                        content="聚餐电子账单实付268.5元照片留存",
                        should_remind=False,
                        reminder_recurrence="none",
                    )
                ],
            ).model_dump_json()
            return httpx.Response(200, json={"choices": [{"message": {"content": out_v3}}]})

        out_t1 = ExtractRecordOutput(
            persons=[ExtractedPersonCandidate(mention="温嘉树", matched_person_id=p_wen)],
            person_journals=[
                ExtractedPersonJournal(
                    person_mention="温嘉树",
                    person_id=p_wen,
                    card_title="江边十公里夜骑",
                    journal_body="昨晚和温嘉树在江边骑车十公里吹风，一路上特别畅快解压。",
                )
            ],
            facts=[
                ExtractedFactItem(
                    person_mention="温嘉树",
                    person_id=p_wen,
                    fact_type=FactType.EVENT,
                    content="在江边骑车十公里吹风特别畅快",
                    should_remind=False,
                    reminder_recurrence="none",
                )
            ],
        ).model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"content": out_t1}}]})

    manifest = await label_and_export_sft_corpora(
        bundle_dir=bundle_dir,
        out_data_dir=lf_out,
        reuse_v1_hf_dir=v1_hf_dir,
        images_dir=separate_images_dir,
        schema_version="v2",
        strict_production_quotas=False,
        concurrency=4,
        transport=httpx.MockTransport(_mock_teacher_crit),
    )

    assert manifest.dropped_candidates == 0
    assert (
        manifest.teacher_api_calls == 2
    )  # ONLY T1 + V3 hit teacher; all 15 non-extract rows took 0 calls!
    assert manifest.vision_train_count == 7  # 3 V1 + 3 V2_parse + 1 V3_extract
    assert manifest.text_train_count == 10  # 3 T3 + 3 T4 + 3 T5 + 1 T1_extract


def test_verifiers_enforce_persons_completeness_polarity_disambig_candidates_and_right_bubble_events() -> (
    None
):
    p_he = _det_uuid("strict:he_yubai")
    p_he2 = _det_uuid("strict:he_muye")
    kp1 = KnownPersonRef(
        person_id=p_he, display_name="贺逾白", aliases=["小贺"], tier=Tier.CRYSTAL, role_tag="挚友"
    )
    kp2 = KnownPersonRef(
        person_id=p_he2, display_name="贺牧野", aliases=["小贺"], tier=Tier.CRYSTAL, role_tag="球友"
    )

    # 1. Empty persons=[] when facts & person_journals contain a person MUST fail Gate 8
    cand_single = PreArchiveCandidate(
        candidate_id="t2_strict_01",
        origin_id="orig_t2_strict_01",
        split="train",
        task_family="T2_chat_pragmatics",
        input_text="昨晚和贺逾白去吃潮汕牛肉火锅聊近况。",
        known_persons=[kp1],
    )
    empty_persons_out = ExtractRecordOutput(
        persons=[],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="贺逾白",
                person_id=p_he,
                card_title="潮汕火锅夜聊",
                journal_body="昨晚和贺逾白去吃潮汕牛肉火锅，一路聊了很多近况。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="贺逾白",
                person_id=p_he,
                fact_type=FactType.EVENT,
                content="去吃潮汕牛肉火锅聊近况",
            )
        ],
    ).model_dump_json()
    v_empty_p = verify_labeled_sample(cand_single, empty_persons_out, enforce_v2_gate8=True)
    assert not v_empty_p.passed
    assert v_empty_p.failed_gate == "gate8_v2_journal_and_recurrence"

    # 2. Neutral polarity on taboo / wish / liked preference MUST fail Gate 8
    neutral_taboo_out = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="贺逾白", matched_person_id=p_he)],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="贺逾白",
                person_id=p_he,
                card_title="芒果过敏备忘",
                journal_body="记一下贺逾白严重芒果过敏，平时甜品千万别点芒果。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="贺逾白",
                person_id=p_he,
                fact_type=FactType.TABOO,
                polarity=Polarity.NEUTRAL,
                content="严重芒果过敏不能碰",
            )
        ],
    ).model_dump_json()
    cand_taboo = cand_single.model_copy(
        update={"input_text": "贺逾白严重芒果过敏一点不能碰，而且特别想买一台复古拍立得。"}
    )
    v_pol = verify_labeled_sample(cand_taboo, neutral_taboo_out, enforce_v2_gate8=True)
    assert not v_pol.passed
    assert v_pol.failed_gate == "gate8_v2_journal_and_recurrence"

    # 3. Right-bubble self-location / self-allergy leaked into FactType.EVENT or person_mention='我' MUST fail Gate 3
    cand_rb = PreArchiveCandidate(
        candidate_id="t2_rb_strict_01",
        origin_id="orig_t2_rb_strict_01",
        split="train",
        task_family="T2_chat_pragmatics",
        input_text=(
            "[RIGHT_BUBBLE/我]: 我本人对芹菜严重过敏一点不能沾，去厦门曾厝垵海风天台点菜按你的口味来\n"
            "[LEFT_BUBBLE/贺逾白]: 记牢啦，我自己正好最馋他家豉油皇乳鸽"
        ),
        known_persons=[kp1],
    )
    rb_event_leak_out = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="贺逾白", matched_person_id=p_he)],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="贺逾白",
                person_id=p_he,
                card_title="豉油皇乳鸽",
                journal_body="贺逾白聊到他自己正好最馋店里的招牌豉油皇乳鸽。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="贺逾白",
                person_id=p_he,
                fact_type=FactType.EVENT,
                source_speaker=SourceSpeaker.TARGET_PERSON,
                content="去厦门曾厝垵海风天台点菜按口味来",
            )
        ],
    ).model_dump_json()
    v_rb = verify_labeled_sample(cand_rb, rb_event_leak_out, enforce_v2_gate8=True)
    assert not v_rb.passed
    assert v_rb.failed_gate == "gate3_right_bubble"

    # 4. requires_disambiguation_hint=True with persons=[] (missing candidate_person_ids) MUST fail Gate 4
    cand_disambig = PreArchiveCandidate(
        candidate_id="t1_dis_strict_01",
        origin_id="orig_t1_dis_strict_01",
        split="train",
        task_family="T1_noisy_voice_asr",
        input_text="下午跟小贺在江边喝咖啡聊近况。",
        requires_disambiguation_hint=True,
        known_persons=[kp1, kp2],
    )
    empty_cand_ids_out = ExtractRecordOutput(
        needs_disambiguation=True,
        persons=[],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="小贺",
                person_id=None,
                card_title="江边咖啡叙旧",
                journal_body="下午和小贺在江边喝咖啡，聊了很多最近的开心事。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="小贺",
                person_id=None,
                fact_type=FactType.EVENT,
                content="下午在江边喝咖啡聊近况",
            )
        ],
    ).model_dump_json()
    v_dis = verify_labeled_sample(cand_disambig, empty_cand_ids_out, enforce_v2_gate8=True)
    assert not v_dis.passed
    assert v_dis.failed_gate == "gate4_person_whitelist"


def test_t1_reconstructed_v1_mangled_new_person_and_normalizer_self_taboo_drop() -> None:
    from ml.prearchive.teacher_label_and_verify import (
        _build_teacher_only_prompt,
        _verify_semantic_and_anti_memo,
        render_production_prompt,
    )

    from mindweave.ai.extract_normalizer import normalize_extract_record_output
    from mindweave.ai.schemas.contracts import ExtractRecordInput

    p_zhao = _det_uuid("t1:zhao_yubai")
    kp_zhao = KnownPersonRef(person_id=p_zhao, display_name="赵逾白", tier=Tier.CRYSTAL)
    cand_t1_new = PreArchiveCandidate(
        candidate_id="t1_train_0022",
        origin_id="v1_hf:t1_train_0022",
        split="train",
        task_family="T1_noisy_voice_asr",
        # Severely mangled Whisper ASR ('信清河' vs '谢清禾'), clean_speech_script=None from V1_HF
        input_text="跟赵宇白打完羽毛球还结识了赵宇白带来的乐队被撕手信清河一起听新专辑。",
        clean_speech_script=None,
        known_persons=[kp_zhao],
        extra_meta={
            "reconstructed_from_v1_hf": True,
            "expects_new_person": "谢清禾",
            "v1_bound_person_ids": [str(p_zhao)],
        },
    )
    reg = PromptRegistry()
    prod_p = render_production_prompt(cand_t1_new, reg)
    teacher_p = _build_teacher_only_prompt(cand_t1_new, prod_p, enforce_v2_gate8=True)
    rubric_tail = teacher_p.split("[TEACHER_ONLY_RUBRIC]")[-1]
    assert '"suggest_new_person": "谢清禾"' in rubric_tail
    assert '"suggest_new_person": null' not in rubric_tail

    # Missing 谢清禾 must be rejected by _verify_semantic_and_anti_memo
    missing_new = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="赵逾白", matched_person_id=p_zhao)],
        facts=[
            ExtractedFactItem(
                person_mention="赵逾白",
                person_id=p_zhao,
                fact_type=FactType.EVENT,
                content="和赵逾白打羽毛球听新专辑",
            )
        ],
    )
    sem_ok, _, _ = _verify_semantic_and_anti_memo(cand_t1_new, missing_new)
    assert not sem_ok

    # Normalizer must drop non-promise facts whose subject is '我' even when scoped, and stay <= 450 LOC
    norm_src = (REPO_ROOT / "src" / "mindweave" / "ai" / "extract_normalizer.py").read_text("utf-8")
    assert len(norm_src.splitlines()) <= 450

    inp_scoped = ExtractRecordInput(
        text="今天跟赵逾白吃饭，我对香菜过敏，明早九点我帮他带早餐。",
        current_date="2026-11-15",
        route_mode="current",
        scoped_person_id=p_zhao,
        scoped_person_tier=Tier.CRYSTAL,
        known_persons=[kp_zhao],
    )
    raw_out = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="赵逾白", matched_person_id=p_zhao)],
        facts=[
            ExtractedFactItem(
                person_mention="我",
                person_id=None,
                fact_type=FactType.TABOO,
                polarity=Polarity.NEGATIVE,
                content="我对香菜过敏",
            ),
            ExtractedFactItem(
                person_mention="赵逾白",
                person_id=p_zhao,
                fact_type=FactType.PROMISE,
                source_speaker=SourceSpeaker.USER_SELF,
                content="明早九点帮他带早餐",
            ),
        ],
    )
    cleaned = normalize_extract_record_output(inp_scoped, raw_out)
    assert len(cleaned.facts) == 1
    assert cleaned.facts[0].fact_type is FactType.PROMISE


def test_build_v2_auxiliary_pragmatic_and_boundary_seeds_zero_leakage_and_holdout_invariant(
    tmp_path: Path,
) -> None:
    from ml.prearchive.build_v2_t6_seeds import generate_auxiliary_v2_alignment_candidates

    holdout_path = REPO_ROOT / "evals" / "cases" / "prearchive_multimodal_holdout_288_v2.jsonl"
    before_sha = hashlib.sha256(holdout_path.read_bytes()).hexdigest()

    blocker = BenchmarkLeakageBlocker.from_repo_defaults()
    aux = generate_auxiliary_v2_alignment_candidates(blocker=blocker)
    assert len(aux["train"]) >= 240
    assert len(aux["val"]) >= 28

    fams_train = Counter(c.task_family for c in aux["train"])
    assert fams_train["T2_chat_pragmatics"] >= 200
    assert fams_train["T4_safety_classify"] >= 30
    assert fams_train["T1_noisy_voice_asr"] >= 50

    from ml.prearchive.teacher_label_and_verify import _reconstruct_candidate_from_v1_sharegpt_row

    dup_v1_row = {
        "id": "t1_train_0750",
        "task_family": "T1_noisy_voice_asr",
        "target_task": "extract_record",
        "conversations": [
            {
                "from": "human",
                "value": (
                    "<context><current_date>2026-11-15</current_date><route_mode>global</route_mode>"
                    "<input_source>voice</input_source><scoped_person_id>None</scoped_person_id>"
                    "<scoped_person_tier>None</scoped_person_tier><known_persons>"
                    '[{"person_id":"0354dcb3-6013-5039-b1cd-c751c2a01955","display_name":"林知微","aliases":["小林"],"tier":"crystal","role_tag":""},'
                    '{"person_id":"72bc6612-aefd-5726-9d08-2cb844ce6c4d","display_name":"林牧野","aliases":["小林"],"tier":"crystal","role_tag":""}]'
                    "</known_persons></context><user_input>周六午后跟小林在老街面馆吃面</user_input>"
                ),
            },
            {
                "from": "gpt",
                "value": '{"needs_disambiguation":true,"suggest_new_person":null,"persons":[],"facts":[{"person_mention":"小林","person_id":null,"fact_type":"event","content":"在老街面馆吃面"}]}',
            },
        ],
    }
    rec_dup = _reconstruct_candidate_from_v1_sharegpt_row(dup_v1_row, split="train")
    assert rec_dup.requires_disambiguation_hint is True

    t2_subs = Counter(
        str(c.extra_meta.get("t2_subslice"))
        for c in aux["train"]
        if c.task_family == "T2_chat_pragmatics"
    )
    for required_sub in (
        "right_bubble_promise_and_self_allergy",
        "scoped_group_chat_filter",
        "bitemporal_memo_and_ex_filter",
        "scoped_cross_page_and_irony",
    ):
        assert t2_subs[required_sub] >= 40, f"Insufficient {required_sub}: {t2_subs}"

    for sp in ("train", "val"):
        for c in aux[sp]:
            assert not blocker.is_leaked(c.dedup_text()), f"Benchmark leakage in {c.candidate_id}"

    after_sha = hashlib.sha256(holdout_path.read_bytes()).hexdigest()
    assert before_sha == after_sha


def test_five_pillar_sft_alignment_verifiers_and_reconstruction() -> None:
    from ml.prearchive.teacher_label_and_verify import (
        _reconstruct_candidate_from_v1_sharegpt_row,
        _verify_semantic_and_anti_memo,
        render_production_prompt,
    )
    from ml.prearchive.verifiers import _is_person_anchored_in_source

    # Pillar 3: Surname-anchored 3-char ASR matching & V1 distractor sanitization
    assert _is_person_anchored_in_source(["韩知微"], "昨晚散场路上跟韓志偉在胡同散步")
    assert not _is_person_anchored_in_source(["谢知微"], "昨晚散场路上跟韓志偉在胡同散步")
    assert _is_person_anchored_in_source(["温嘉树"], "傍晚七点一刻等人家数在南京江边碰头")
    assert not _is_person_anchored_in_source(["韩嘉树"], "傍晚七点一刻等人家数在南京江边碰头")
    assert _is_person_anchored_in_source(["沈予安"], "今天和沈玥安去老街喝手冲咖啡")

    id_han = str(_det_uuid("v1:han_zhiwei"))
    id_xie = str(_det_uuid("v1:xie_zhiwei"))
    v1_t1_buggy = {
        "id": "t1_train_0828",
        "task_family": "T1_noisy_voice_asr",
        "target_task": "extract_record",
        "conversations": [
            {
                "from": "human",
                "value": (
                    "<context><current_date>2026-11-15</current_date><route_mode>global</route_mode>"
                    "<input_source>voice</input_source><scoped_person_id>None</scoped_person_id>"
                    "<scoped_person_tier>None</scoped_person_tier><known_persons>"
                    f'[{{"person_id":"{id_han}","display_name":"韩知微","aliases":[],"tier":"gold","role_tag":"老友"}},'
                    f'{{"person_id":"{id_xie}","display_name":"谢知微","aliases":[],"tier":"gold","role_tag":"搭子"}}]'
                    "</known_persons></context><user_input>昨晚散场地铁路上跟韓志偉在鼓楼胡同喝热茶</user_input>"
                ),
            },
            {
                "from": "gpt",
                "value": json.dumps(
                    {
                        "persons": [
                            {"mention": "韩知微", "matched_person_id": id_han},
                            {"mention": "谢知微", "matched_person_id": id_xie},
                        ],
                        "facts": [],
                    },
                    ensure_ascii=False,
                ),
            },
        ],
    }
    rec_t1 = _reconstruct_candidate_from_v1_sharegpt_row(v1_t1_buggy, split="train")
    assert rec_t1.extra_meta["v1_bound_person_ids"] == [id_han]

    # Pillar 4: Uncaptioned Tier.SILVER V2 row with stale v1_facts reconstructs to empty output
    id_sil = str(_det_uuid("v1:gu_qinghe_silver"))
    v1_sil_stale = {
        "id": "v2_train_silver_stale",
        "task_family": "V2_lifestyle_photo",
        "target_task": "extract_record",
        "images": ["images/v2_0050.webp"],
        "conversations": [
            {
                "from": "human",
                "value": (
                    "<image>\n<context><current_date>2026-11-15</current_date><route_mode>current</route_mode>"
                    f"<input_source>image</input_source><scoped_person_id>{id_sil}</scoped_person_id>"
                    "<scoped_person_tier>silver</scoped_person_tier><known_persons>"
                    f'[{{"person_id":"{id_sil}","display_name":"顾牧白","aliases":[],"tier":"silver","role_tag":"前同事/边界"}}]'
                    "</known_persons></context><user_input></user_input>"
                ),
            },
            {
                "from": "gpt",
                "value": json.dumps(
                    {
                        "persons": [{"mention": "顾牧白", "matched_person_id": id_sil}],
                        "facts": [
                            {
                                "person_mention": "顾牧白",
                                "person_id": id_sil,
                                "fact_type": "event",
                                "content": "在餐厅吃汉堡薯条",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            },
        ],
    }
    rec_sil = _reconstruct_candidate_from_v1_sharegpt_row(v1_sil_stale, split="train")
    assert rec_sil.extra_meta["is_silver_lifestyle_negative"] is True
    assert rec_sil.ocr_ground_truth_text == ""
    assert rec_sil.deterministic_output_json is not None
    parsed_sil = ExtractRecordOutput.model_validate_json(rec_sil.deterministic_output_json)
    assert parsed_sil.scoped_person_locked is True
    assert parsed_sil.facts == [] and parsed_sil.persons == [] and parsed_sil.person_journals == []

    # Pillar 1: T5 >195 chars drops deterministic V1 reuse and renders updated <=200 prompt
    v1_t5_long = {
        "id": "t5_train_long",
        "task_family": "T5_summarize_thread",
        "target_task": "summarize_thread",
        "conversations": [
            {
                "from": "human",
                "value": (
                    "请仅围绕目标人物 `温予怀` 压缩摘要。\n"
                    "<previous_summary>长期每两周喝茶。</previous_summary>\n"
                    "<recent_turns>昨晚聊得很放松。</recent_turns>"
                ),
            },
            {
                "from": "gpt",
                "value": "温予怀背景备忘：" + "长期保持每两周在老街茶寮喝茶畅聊。" * 13,
            },
        ],
    }
    rec_t5 = _reconstruct_candidate_from_v1_sharegpt_row(v1_t5_long, split="train")
    assert rec_t5.deterministic_output_json is None
    assert rec_t5.extra_meta["person_name"] == "温予怀"
    rendered_t5 = render_production_prompt(rec_t5, PromptRegistry())
    assert "严格不超过 200 字" in rendered_t5
    t5_ok, _, _ = _verify_semantic_and_anti_memo(rec_t5, "摘要" + "内容" * 105)
    assert not t5_ok

    # Pillar 2: XML <bubble side="right"> self-allergen leaked into person_journals or NOTE fails Gate 3
    p_peer = _det_uuid("t2:xml_peer")
    kp_peer = KnownPersonRef(person_id=p_peer, display_name="程知夏", tier=Tier.CRYSTAL)
    cand_xml_rb = PreArchiveCandidate(
        candidate_id="t2_xml_rb_01",
        origin_id="orig_t2_xml_rb_01",
        split="train",
        task_family="T2_chat_pragmatics",
        input_text=(
            '<bubble side="left" speaker="peer:程知夏">我对花生过敏不能碰，最馋清汤竹荪鸡煲</bubble>\n'
            '<bubble side="right" speaker="self:我">记牢啦！我本人对核桃严重过敏一点不沾，明早九点我帮你捎豆浆</bubble>'
        ),
        known_persons=[kp_peer],
    )
    leaked_journal_out = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="程知夏", matched_person_id=p_peer)],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="程知夏",
                person_id=p_peer,
                card_title="竹荪鸡煲约定",
                journal_body="程知夏最馋清汤竹荪鸡煲且对花生过敏；我虽然对核桃严重过敏，但明早九点帮她捎豆浆。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="程知夏",
                person_id=p_peer,
                fact_type=FactType.TABOO,
                polarity=Polarity.NEGATIVE,
                source_speaker=SourceSpeaker.TARGET_PERSON,
                content="对花生过敏",
            ),
            ExtractedFactItem(
                person_mention="程知夏",
                person_id=p_peer,
                fact_type=FactType.PROMISE,
                source_speaker=SourceSpeaker.USER_SELF,
                content="明早九点帮程知夏捎豆浆",
            ),
        ],
    ).model_dump_json()
    v_xml_leak = verify_labeled_sample(cand_xml_rb, leaked_journal_out, enforce_v2_gate8=True)
    assert not v_xml_leak.passed
    assert v_xml_leak.failed_gate == "gate3_right_bubble"

    # Pillar 5: Mixed positive + negative preference collapsed into polarity='neutral' fails Gate 8
    cand_mixed_pref = PreArchiveCandidate(
        candidate_id="t2_mixed_pref_01",
        origin_id="orig_t2_mixed_pref_01",
        split="train",
        task_family="T2_chat_pragmatics",
        input_text="程知夏平时开会习惯喝温水，千万不喝冰美式。",
        known_persons=[kp_peer],
    )
    collapsed_pref_out = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="程知夏", matched_person_id=p_peer)],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="程知夏",
                person_id=p_peer,
                card_title="饮水习惯备忘",
                journal_body="记一下程知夏平时开会习惯喝温水，从来不喝冰美式。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="程知夏",
                person_id=p_peer,
                fact_type=FactType.PREFERENCE,
                polarity=Polarity.NEUTRAL,
                content="习惯喝温水，不喝冰美式",
            )
        ],
    ).model_dump_json()
    v_collapsed = verify_labeled_sample(cand_mixed_pref, collapsed_pref_out, enforce_v2_gate8=True)
    assert not v_collapsed.passed
    assert v_collapsed.failed_gate == "gate8_v2_journal_and_recurrence"


def test_aux_v2_deterministic_outputs_and_cross_birthday_canonicalization_pass_all_gates() -> None:
    from ml.prearchive.build_v2_t6_seeds import (
        generate_auxiliary_v2_alignment_candidates,
        generate_t6_candidates,
    )
    from ml.prearchive.teacher_label_and_verify import (
        _canonicalize_v2_extract_invariants,
        _verify_semantic_and_anti_memo,
    )
    from ml.prearchive.verifiers import NgramDeduplicator

    aux = generate_auxiliary_v2_alignment_candidates()
    det_t2_count = 0
    past_fact_count = 0
    zero_person_count = 0
    fact_types: Counter[str] = Counter()

    for sp in ("train", "val"):
        split_dedup = NgramDeduplicator(threshold=0.55)
        for cand in aux[sp]:
            if not cand.deterministic_output_json:
                continue
            enforce_g8 = cand.resolved_target_task() == "extract_record"
            verdict = verify_labeled_sample(
                cand,
                cand.deterministic_output_json,
                deduplicator=split_dedup,
                enforce_v2_gate8=enforce_g8,
            )
            assert verdict.passed and verdict.parsed_payload is not None, (
                f"Aux det row {cand.candidate_id} ({cand.extra_meta.get('t2_subslice')}) "
                f"failed {verdict.failed_gate}: {verdict.reasons}\ninput={cand.input_text}"
            )
            sem_ok, sem_reasons, norm_payload = _verify_semantic_and_anti_memo(
                cand, verdict.parsed_payload
            )
            assert sem_ok, f"Aux det row {cand.candidate_id} failed semantic check: {sem_reasons}"
            if cand.task_family == "T2_chat_pragmatics":
                det_t2_count += 1
                assert isinstance(norm_payload, ExtractRecordOutput)
                if not norm_payload.persons:
                    zero_person_count += 1
                for f in norm_payload.facts:
                    fact_types[f.fact_type.value] += 1
                    if f.time_status.value == "past":
                        past_fact_count += 1

    assert det_t2_count == 624
    assert past_fact_count >= 45
    assert zero_person_count == 28

    t6_small = generate_t6_candidates(quotas={"train": 30, "val": 10, "holdout": 5})
    bday_checked = 0
    for sp in ("train", "val"):
        for cand in t6_small[sp]:
            if cand.extra_meta.get("t6_subslice") != "cross_person_birthday_prep":
                continue
            b_owner = str(cand.extra_meta["birthday_owner"])
            coactors = [str(x) for x in cand.extra_meta["cross_person_birthday_coactors"]]
            kp_by_name = {kp.display_name: kp for kp in cand.known_persons}
            exp_tiers = cand.extra_meta.get("expected_suggested_tiers") or {}
            all_bday_names = [b_owner, *coactors]
            new_names = [nm for nm in all_bday_names if nm not in kp_by_name]
            # Simulate a 32B teacher output that omitted the celebrant's yearly FactType.DATE
            # and erroneously marked a co-actor's prep task as yearly
            incomplete_out = ExtractRecordOutput(
                needs_disambiguation=bool(new_names),
                suggest_new_person=new_names[0] if new_names else None,
                suggest_new_persons=new_names,
                persons=[
                    ExtractedPersonCandidate(
                        mention=nm,
                        matched_person_id=kp_by_name[nm].person_id if nm in kp_by_name else None,
                        is_new_person=(nm not in kp_by_name),
                        suggested_tier=(
                            Tier(exp_tiers[nm])
                            if isinstance(exp_tiers, dict) and nm in exp_tiers
                            else (kp_by_name[nm].tier if nm in kp_by_name else Tier.CRYSTAL)
                        ),
                        suggested_role_tag=kp_by_name[nm].role_tag if nm in kp_by_name else "朋友",
                    )
                    for nm in all_bday_names
                ],
                person_journals=[
                    ExtractedPersonJournal(
                        person_mention=nm,
                        person_id=kp_by_name[nm].person_id if nm in kp_by_name else None,
                        card_title=f"筹备{b_owner}庆生聚会",
                        journal_body=f"刚和大家商量好给{b_owner}准备生日聚会与礼物安排，各自记下了分工细节。",
                    )
                    for nm in all_bday_names
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention=coactors[0],
                        person_id=(
                            kp_by_name[coactors[0]].person_id if coactors[0] in kp_by_name else None
                        ),
                        fact_type=FactType.EVENT,
                        content=f"商量给{b_owner}庆生当天分工准备礼物",
                        trigger_date="2026-11-18",
                        should_remind=True,
                        reminder_recurrence="yearly",
                    )
                ],
            ).model_dump_json()

            canon_raw = _canonicalize_v2_extract_invariants(
                cand, incomplete_out, enforce_v2_gate8=True
            )
            v_bday = verify_labeled_sample(cand, canon_raw, enforce_v2_gate8=True)
            assert v_bday.passed and isinstance(v_bday.parsed_payload, ExtractRecordOutput), (
                f"Canonicalized bday {cand.candidate_id} failed {v_bday.failed_gate}: {v_bday.reasons}"
            )
            parsed_bday = v_bday.parsed_payload
            assert any(
                f.person_mention == b_owner
                and f.should_remind
                and f.reminder_recurrence == "yearly"
                for f in parsed_bday.facts
            )
            assert not any(
                f.person_mention in coactors and f.reminder_recurrence == "yearly"
                for f in parsed_bday.facts
            )
            bday_checked += 1
    assert bday_checked >= 6


def test_lunar_month_calendar_canonicalization_and_benign_t4_seeds() -> None:
    from uuid import uuid4

    from ml.prearchive.build_v2_t6_seeds import generate_auxiliary_v2_alignment_candidates

    from mindweave.ai.extract_normalizer import normalize_extract_record_output
    from mindweave.ai.schemas.contracts import ExtractRecordInput, KnownPersonRef

    norm_path = REPO_ROOT / "src" / "mindweave" / "ai" / "extract_normalizer.py"
    assert len(norm_path.read_text(encoding="utf-8").splitlines()) <= 450

    pid = uuid4()
    kp = KnownPersonRef(person_id=pid, display_name="外婆", tier=Tier.GOLD, role_tag="家人")
    inp = ExtractRecordInput(
        text="外婆每年农历腊月初八过生日",
        current_date="2026-11-04",
        route_mode="global",
        known_persons=[kp],
    )
    raw = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="外婆", matched_person_id=pid)],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="外婆",
                person_id=pid,
                card_title="外婆的腊八生日",
                journal_body="记着外婆每年农历腊月初八过生日。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="外婆",
                person_id=pid,
                fact_type=FactType.DATE,
                content="外婆每年农历腊月初八过生日",
                is_lunar=True,
                lunar_month=11,
                lunar_day=8,
                should_remind=True,
                reminder_recurrence="yearly",
            )
        ],
    )
    norm_out = normalize_extract_record_output(inp, raw)
    assert len(norm_out.facts) == 1
    assert norm_out.facts[0].is_lunar is True
    assert norm_out.facts[0].lunar_month == 12
    assert norm_out.facts[0].lunar_day == 8

    aux = generate_auxiliary_v2_alignment_candidates()
    t4_norm = [c for c in aux["train"] if c.candidate_id.startswith("t4_aux_norm_train_")]
    assert len(t4_norm) == 48
    t2_atomic = [
        c for c in aux["train"] if str(c.extra_meta.get("t2_subslice", "")).startswith("atomic_")
    ]
    assert len(t2_atomic) == 240
    assert len({str(c.extra_meta.get("t2_subslice")) for c in t2_atomic}) == 12
    assert any(
        c.input_text.startswith("[RIGHT_BUBBLE/我]:")
        for c in t2_atomic
        if c.extra_meta.get("t2_subslice") == "atomic_bracket_bubble_order_and_promise"
    )
    assert any(
        "我帮你" in (c.deterministic_output_json or "")
        for c in t2_atomic
        if c.extra_meta.get("t2_subslice") == "atomic_bracket_bubble_order_and_promise"
    )
    assert any(
        c.extra_meta.get("t2_subslice") == "atomic_partner_alias_window_gift_wish"
        for c in t2_atomic
    )
    assert any(
        c.extra_meta.get("t2_subslice") == "atomic_multi_coactor_birthday_prep" for c in t2_atomic
    )


def test_wise_ft_lora_interpolation_and_atomic_decomposition_seeds(tmp_path: Path) -> None:
    import struct

    import numpy as np
    from ml.lora.train_qwen3vl_sft import interpolate_lora_adapters_wise_ft
    from ml.lora.train_qwen3vl_sft import main as sft_main
    from ml.prearchive.build_v2_t6_seeds import generate_auxiliary_v2_alignment_candidates

    def _pack_st(path: Path, f32_vals: list[float], bf16_vals: list[float]) -> None:
        a_f32 = np.array(f32_vals, dtype="<f4").tobytes()
        b_u32 = np.array(bf16_vals, dtype=np.float32).view(np.uint32)
        b_bf16 = (b_u32 >> np.uint32(16)).astype("<u2").tobytes()
        hdr = {
            "lora_A.weight": {
                "dtype": "F32",
                "shape": [len(f32_vals)],
                "data_offsets": [0, len(a_f32)],
            },
            "lora_B.weight": {
                "dtype": "BF16",
                "shape": [len(bf16_vals)],
                "data_offsets": [len(a_f32), len(a_f32) + len(b_bf16)],
            },
        }
        hb = json.dumps(hdr, separators=(",", ":")).encode("utf-8")
        hb += b" " * ((8 - (len(hb) % 8)) % 8)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(struct.pack("<Q", len(hb)) + hb + a_f32 + b_bf16)

    warm_dir = tmp_path / "warm"
    trained_dir = tmp_path / "trained"
    out_dir = tmp_path / "blended"
    _pack_st(warm_dir / "adapter_model.safetensors", [1.0, 3.0], [2.0, 6.0])
    _pack_st(trained_dir / "adapter_model.safetensors", [5.0, 7.0], [10.0, 14.0])
    (trained_dir / "adapter_config.json").write_text('{"r": 32}\n', encoding="utf-8")
    (trained_dir / "checkpoint-10").mkdir()
    (trained_dir / "checkpoint-10" / "trainer_state.json").write_text("{}", encoding="utf-8")

    rc = sft_main(["--wise-ft", str(warm_dir), str(trained_dir), str(out_dir), "0.75"])
    assert rc == 0
    assert (out_dir / "adapter_config.json").is_file()
    assert not (out_dir / "checkpoint-10").exists()

    raw_out = (out_dir / "adapter_model.safetensors").read_bytes()
    (hlen,) = struct.unpack("<Q", raw_out[:8])
    ohdr = json.loads(raw_out[8 : 8 + hlen].decode("utf-8"))
    obuf = raw_out[8 + hlen :]
    f_s, f_e = ohdr["lora_A.weight"]["data_offsets"]
    b_s, b_e = ohdr["lora_B.weight"]["data_offsets"]
    got_f32 = np.frombuffer(obuf[f_s:f_e], dtype="<f4")
    got_bf16 = (np.frombuffer(obuf[b_s:b_e], dtype="<u2").astype(np.uint32) << 16).view(np.float32)
    np.testing.assert_allclose(got_f32, [4.0, 6.0], rtol=1e-5)
    np.testing.assert_allclose(got_bf16, [8.0, 12.0], rtol=1e-2)

    n_inplace = interpolate_lora_adapters_wise_ft(warm_dir, out_dir, out_dir, 0.5)
    assert n_inplace == 2

    aux = generate_auxiliary_v2_alignment_candidates()
    all_aux = [*aux["train"], *aux["val"]]
    assert any(
        "【微信群聊截图 OCR】" in c.input_text and len(c.known_persons) == 2
        for c in aux["train"]
        if c.extra_meta.get("t2_subslice") == "scoped_group_chat_filter"
    )
    assert any(
        "开会习惯喝" in c.input_text and "（刚在" not in c.input_text
        for c in aux["train"]
        if c.extra_meta.get("t2_subslice") == "atomic_compact_drink_contrast_promise"
    )
    assert any(
        any(kp.display_name in ("妈妈", "爸爸", "外婆", "奶奶") for kp in c.known_persons)
        for c in aux["train"]
        if c.extra_meta.get("t2_subslice") == "atomic_three_person_gift_mixup"
    )
    assert any(
        "全是气话" in c.input_text
        and '"is_venting_or_irony":true' in (c.deterministic_output_json or "").replace(" ", "")
        for c in aux["train"]
    )
    for c in all_aux:
        if c.resolved_target_task() == "extract_record" and c.deterministic_output_json:
            ver = verify_labeled_sample(c, c.deterministic_output_json, enforce_v2_gate8=True)
            assert ver.passed, f"{c.candidate_id} failed {ver.failed_gate}: {ver.reasons}"


def test_merge_split_candidates_preserves_v1_hf_precedence_and_buffer_pool() -> None:
    """Overlapping raw candidates must not clobber curated v1 HF flags while non-overlapping buffer candidates remain available."""
    from ml.prearchive.teacher_label_and_verify import (
        _interleave_candidates_for_stratified_quota,
        _merge_split_candidates_with_v1_hf,
    )

    aux_cand = PreArchiveCandidate(
        candidate_id="aux_t1_001",
        origin_id="aux:1",
        split="train",
        task_family="T1_noisy_voice_asr",
        input_text="和林知夏约好周六去看摄影展。",
        extra_meta={"aux_v2_alignment": True},
    )
    overlapping_raw = PreArchiveCandidate(
        candidate_id="t1_train_0001",
        origin_id="raw:1",
        split="train",
        task_family="T1_noisy_voice_asr",
        input_text="raw uncurated prompt that should not clobber v1_hf",
        extra_meta={},
    )
    buffer_raw_cached = PreArchiveCandidate(
        candidate_id="t1_train_0950",
        origin_id="raw:950",
        split="train",
        task_family="T1_noisy_voice_asr",
        input_text="和陈默在操场夜跑聊近况。",
        extra_meta={},
    )
    buffer_raw_uncached = PreArchiveCandidate(
        candidate_id="t1_train_0951",
        origin_id="raw:951",
        split="train",
        task_family="T1_noisy_voice_asr",
        input_text="跟周总监对齐了季度排期邮件。",
        extra_meta={},
    )
    v1_row = {
        "id": "t1_train_0001",
        "task_family": "T1_noisy_voice_asr",
        "target_task": "extract_record",
        "source_dataset": "mindweave/prearchive",
        "license_tier": "permissive",
        "conversations": [
            {
                "from": "human",
                "value": (
                    "<current_date>2027-01-02</current_date>\n"
                    "<route_mode>global</route_mode>\n"
                    "<input_source>voice</input_source>\n"
                    "<known_persons>[]</known_persons>\n"
                    "<user_input>curated v1 acoustic asr text</user_input>"
                ),
            },
            {"from": "gpt", "value": ExtractRecordOutput().model_dump_json()},
        ],
    }

    merged = _merge_split_candidates_with_v1_hf(
        [overlapping_raw, buffer_raw_uncached, aux_cand, buffer_raw_cached],
        [v1_row],
        split="train",
    )
    by_id = {c.candidate_id: c for c in merged}
    assert set(by_id) == {"aux_t1_001", "t1_train_0001", "t1_train_0950", "t1_train_0951"}
    assert by_id["t1_train_0001"].extra_meta.get("reconstructed_from_v1_hf") is True
    assert by_id["t1_train_0001"].input_text == "curated v1 acoustic asr text"
    assert "_v1_extract_gpt_json" in by_id["t1_train_0001"].extra_meta

    ordered = _interleave_candidates_for_stratified_quota(
        merged,
        prioritized_ids=frozenset({"t1_train_0950"}),
    )
    assert [c.candidate_id for c in ordered] == [
        "aux_t1_001",
        "t1_train_0001",
        "t1_train_0950",
        "t1_train_0951",
    ]
