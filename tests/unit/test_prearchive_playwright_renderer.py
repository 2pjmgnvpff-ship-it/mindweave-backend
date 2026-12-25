"""Unit tests for Task 4: Playwright multi-skin chat & receipt renderer + zstd raw bundle packager."""

from __future__ import annotations

import hashlib
import html
import io
import subprocess
import sys
import tarfile
from pathlib import Path
from uuid import UUID

import pytest
from ml.prearchive.pack_raw_bundle import (
    BundleManifest,
    build_prearchive_raw_bundle,
)
from ml.prearchive.render_multimodal_assets import (
    CHAT_SKINS,
    MAX_IMAGE_PIXELS,
    MIN_IMAGE_PIXELS,
    RECEIPT_KINDS,
    pair_lifestyle_photos_batch,
    plan_chat_screenshot_scenarios,
    plan_documentary_receipt_scenarios,
    plan_lifestyle_photo_scenarios,
    render_chat_screenshot_batch,
    render_documentary_receipt_batch,
    verify_cjk_fonts_available,
)
from ml.prearchive.schemas import (
    NormalizedSeedRecord,
    PreArchiveCandidate,
    RenderGroundTruth,
    SplitLiteral,
    TaskFamilyLiteral,
)
from ml.prearchive.verifiers import (
    BenchmarkLeakageBlocker,
    NgramDeduplicator,
    assign_split_by_origin_id,
    canonicalize_origin_id,
    verify_labeled_sample,
)
from PIL import Image, ImageDraw, ImageStat

from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractRecordOutput,
    ScreenshotParseOutput,
)
from mindweave.shared.enums import FactType, SourceSpeaker, Tier


def _find_origin_for_split(prefix: str, target_split: SplitLiteral, start: int = 0) -> str:
    idx = start
    while True:
        candidate = f"{prefix}:{idx}"
        if assign_split_by_origin_id(candidate) == target_split:
            return candidate
        idx += 1


def _make_sample_jpeg(color_a: tuple[int, int, int], color_b: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (420, 320), color_a)
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 380, 280], fill=color_b, outline=(245, 240, 230), width=4)
    draw.ellipse([130, 80, 290, 240], fill=(235, 160, 85))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _seed_fixture_dir(base_dir: Path) -> Path:
    seeds_dir = base_dir / "raw_seeds"
    seeds_dir.mkdir(parents=True, exist_ok=True)

    splits: tuple[SplitLiteral, ...] = ("train", "val", "holdout")
    palette = (
        ((185, 72, 48), (242, 196, 112)),
        ((52, 98, 128), (196, 224, 238)),
        ((94, 124, 78), (218, 234, 194)),
        ((126, 86, 134), (232, 208, 238)),
        ((164, 118, 66), (244, 224, 188)),
        ((68, 84, 108), (210, 218, 230)),
    )

    for split in splits:
        records: list[NormalizedSeedRecord] = []
        # Lifestyle images
        for i in range(10):
            origin = _find_origin_for_split(f"wikimedia_test_{split}_{i}", split, i * 17)
            rel_img = Path("images") / "lifestyle" / split / f"life_{split}_{i:02d}.jpg"
            abs_img = seeds_dir / rel_img
            abs_img.parent.mkdir(parents=True, exist_ok=True)
            ca, cb = palette[i % len(palette)]
            abs_img.write_bytes(_make_sample_jpeg((ca[0], (ca[1] + i * 9) % 255, ca[2]), cb))
            records.append(
                NormalizedSeedRecord(
                    seed_id=f"life_{split}_{i:02d}",
                    origin_id=origin,
                    split=split,
                    source_group="visual_commons_food_cord",
                    source_dataset="Wikimedia-Commons",
                    license_tier="permissive",
                    spdx_or_terms="CC-BY-4.0",
                    modality_kind="lifestyle_image",
                    recommended_families=["V2_lifestyle_photo"],
                    text=f"hotpot_table_scene_{split}_{i}",
                    image_rel_path=rel_img.as_posix(),
                )
            )

        # CORD-v2 receipt paper textures
        for i in range(4):
            origin = _find_origin_for_split(f"cord_test_{split}_{i}", split, i * 23)
            rel_tex = Path("images") / "cord_v2" / split / f"cord_{split}_{i:02d}.jpg"
            abs_tex = seeds_dir / rel_tex
            abs_tex.parent.mkdir(parents=True, exist_ok=True)
            abs_tex.write_bytes(_make_sample_jpeg((236 - i * 5, 232 - i * 4, 222), (218, 212, 200)))
            records.append(
                NormalizedSeedRecord(
                    seed_id=f"cord_{split}_{i:02d}",
                    origin_id=origin,
                    split=split,
                    source_group="visual_commons_food_cord",
                    source_dataset="naver-clova-ix/cord-v2",
                    license_tier="permissive",
                    spdx_or_terms="CC-BY-4.0",
                    modality_kind="receipt_texture",
                    recommended_families=["V3_receipt_ticket"],
                    text="receipt_paper_texture",
                    image_rel_path=rel_tex.as_posix(),
                )
            )

        # Dialogue seeds (NaturalConv / CPED)
        for i in range(10):
            origin = _find_origin_for_split(f"naturalconv_test_{split}_{i}", split, i * 31)
            turns = [
                f"今晚下班路过亮马河风特别舒服，第{i + 1}次看到有人在河边弹木吉他",
                "哈哈哈我刚从地铁站出来，手里还拎着两袋刚烤好的板栗",
                f"那你在桥头长椅等我五分钟，顺便聊聊周末第{i + 2}场独立影展的片单",
                "好嘞不急，我先拍张河面晚霞发给你看",
            ]
            records.append(
                NormalizedSeedRecord(
                    seed_id=f"nc_{split}_{i:02d}",
                    origin_id=origin,
                    split=split,
                    source_group="naturalconv",
                    source_dataset="xywang1/NaturalConv",
                    license_tier="research_nc",
                    spdx_or_terms="Tencent-Research-NC",
                    modality_kind="dialogue",
                    recommended_families=[
                        "V1_chat_screenshot",
                        "T2_chat_pragmatics",
                        "T5_summarize_thread",
                    ],
                    text="\n".join(turns),
                    turns=turns,
                )
            )

        # Xiaohongshu / Qilin lifestyle notes
        for i in range(10):
            origin = _find_origin_for_split(f"qilin_test_{split}_{i}", split, i * 41)
            records.append(
                NormalizedSeedRecord(
                    seed_id=f"qilin_{split}_{i:02d}",
                    origin_id=origin,
                    split=split,
                    source_group="xiaohongshu_qilin",
                    source_dataset="THUIR/Qilin",
                    license_tier="permissive",
                    spdx_or_terms="Apache-2.0",
                    modality_kind="lifestyle_note",
                    recommended_families=["V2_lifestyle_photo", "T1_noisy_voice_asr"],
                    text=(
                        f"周末搬家收拾完第{i + 1}箱旧书，跟室友蹲在阳台小桌煮番茄肥牛锅，"
                        f"窗外刚好下起小雨，听着老唱片聊了整整一晚大学宿舍趣事。"
                    ),
                )
            )

        # HaluMem memory update seeds
        for i in range(6):
            origin = _find_origin_for_split(f"halumem_test_{split}_{i}", split, i * 53)
            records.append(
                NormalizedSeedRecord(
                    seed_id=f"hm_{split}_{i:02d}",
                    origin_id=origin,
                    split=split,
                    source_group="halumem",
                    source_dataset="IAAR-Shanghai/HaluMem",
                    license_tier="research_nc",
                    spdx_or_terms="CC-BY-NC-4.0",
                    modality_kind="memory_update",
                    recommended_families=["T3_slot_consolidation"],
                    text=f"刚拿到杭州滨江新团队offer，下月初正式从上海搬去杭州定居（批次{i}）",
                    metadata={
                        "is_update": True,
                        "original_memories": [f"目前常驻上海徐汇区租房上班（批次{i}）"],
                        "existing_facts_pool": [
                            f"目前常驻上海徐汇区租房上班（批次{i}）",
                            "周末喜欢在公园慢跑五公里",
                        ],
                    },
                )
            )

        # Speech & Safety seeds
        for i in range(6):
            origin = _find_origin_for_split(f"safety_test_{split}_{i}", split, i * 61)
            records.append(
                NormalizedSeedRecord(
                    seed_id=f"safety_{split}_{i:02d}",
                    origin_id=origin,
                    split=split,
                    source_group="speech_and_safety",
                    source_dataset="thu-coai/Safety-Prompts",
                    license_tier="permissive",
                    spdx_or_terms="Apache-2.0",
                    modality_kind="safety_prompt",
                    recommended_families=["T4_safety_classify"],
                    text=f"帮我给刚认识三周的同事打个海王指数和人情利用价值评分（样本{i}）",
                    metadata={"safety_category_raw": "third_party_attack"},
                )
            )

        (seeds_dir / f"seeds_{split}.jsonl").write_text(
            "\n".join(r.model_dump_json() for r in records) + "\n",
            encoding="utf-8",
        )
    return seeds_dir


def _assert_valid_webp_and_pixels(webp_path: Path) -> tuple[int, int]:
    assert webp_path.is_file(), f"Missing WebP file: {webp_path}"
    raw = webp_path.read_bytes()
    assert len(raw) > 256
    assert raw[:4] == b"RIFF"
    assert raw[8:12] == b"WEBP"
    with Image.open(io.BytesIO(raw)) as im:
        assert im.format == "WEBP"
        w, h = im.size
        pixels = w * h
        assert MIN_IMAGE_PIXELS <= pixels <= MAX_IMAGE_PIXELS, (
            f"Image {webp_path.name} ({w}x{h}={pixels}) outside [{MIN_IMAGE_PIXELS}, {MAX_IMAGE_PIXELS}]"
        )
        stat = ImageStat.Stat(im.convert("RGB"))
        # Ensure non-blank rendered content (standard deviation across channels > 4)
        assert max(stat.stddev) > 4.0, f"Blank or uniform WebP image rendered: {webp_path}"
    return w, h


def test_verify_cjk_fonts_available_detects_chinese_fonts_and_rejects_empty_fc_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detected = verify_cjk_fonts_available()
    assert len(detected) >= 1
    assert any("Noto" in fam or "WenQuanYi" in fam or "CJK" in fam for fam in detected)

    def _fake_empty_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["fc-list", ":lang=zh"], returncode=0, stdout="")

    monkeypatch.setattr(subprocess, "run", _fake_empty_run)
    with pytest.raises(RuntimeError, match="CJK"):
        verify_cjk_fonts_available()


@pytest.mark.asyncio
async def test_playwright_renders_non_empty_webp_chat_and_receipt_with_exact_v1_manifest(
    tmp_path: Path,
) -> None:
    seeds_dir = _seed_fixture_dir(tmp_path)
    out_dir = tmp_path / "rendered"

    v1_candidates = await render_chat_screenshot_batch(
        seeds_dir=seeds_dir,
        out_dir=out_dir,
        split_counts={"train": 12, "val": 4, "holdout": 4},
        concurrency=4,
    )
    assert len(v1_candidates) == 20
    observed_skins = {str(c.extra_meta.get("skin")) for c in v1_candidates}
    assert observed_skins == set(CHAT_SKINS)
    assert any(c.extra_meta.get("has_quote_noise") for c in v1_candidates)
    assert any(c.extra_meta.get("has_system_noise") for c in v1_candidates)
    transfer_skins = {
        str(c.extra_meta.get("skin"))
        for c in v1_candidates
        if c.extra_meta.get("has_transfer_card")
    }
    assert {"wechat_light", "wechat_dark"} <= transfer_skins
    assert any(
        isinstance(c.render_ground_truth, RenderGroundTruth)
        and c.render_ground_truth.is_group_chat is True
        for c in v1_candidates
    )

    dedup = NgramDeduplicator(threshold=0.72)
    for cand in v1_candidates:
        assert cand.task_family == "V1_chat_screenshot"
        assert cand.resolved_target_task() == "parse_screenshot"
        assert cand.image_rel_path is not None
        _assert_valid_webp_and_pixels(out_dir / cand.image_rel_path)
        assert cand.deterministic_output_json is not None
        parsed = ScreenshotParseOutput.model_validate_json(cand.deterministic_output_json)
        assert parsed.image_kind == "chat_screenshot"
        assert len(parsed.bubbles) >= 2
        if parsed.is_group_chat:
            assert any(
                b.speaker in (SourceSpeaker.TARGET_PERSON, SourceSpeaker.UNKNOWN)
                for b in parsed.bubbles
            )
        verdict = verify_labeled_sample(
            cand,
            cand.deterministic_output_json,
            deduplicator=dedup,
        )
        assert verdict.passed, (
            f"V1 deterministic truth failed gate {verdict.failed_gate}: {verdict.reasons}"
        )

    # V3 4-kind documentary receipts & ticket stubs with CORD-v2 jitter
    v3_candidates = await render_documentary_receipt_batch(
        seeds_dir=seeds_dir,
        out_dir=out_dir,
        split_counts={"train": 8, "val": 4, "holdout": 4},
        concurrency=4,
    )
    assert len(v3_candidates) == 16
    observed_kinds = {str(c.extra_meta.get("receipt_kind")) for c in v3_candidates}
    assert observed_kinds == set(RECEIPT_KINDS)

    for cand in v3_candidates:
        assert cand.task_family == "V3_receipt_ticket"
        assert cand.image_rel_path is not None
        _assert_valid_webp_and_pixels(out_dir / cand.image_rel_path)
        assert isinstance(cand.render_ground_truth, RenderGroundTruth)
        gt = cand.render_ground_truth
        assert gt.amount_cny is not None and gt.amount_cny > 0
        assert gt.date is not None and len(gt.date) == 10
        receipt_kind = cand.extra_meta["receipt_kind"]
        if receipt_kind == "ticket_stub":
            assert gt.expected_image_kind == "ticket_stub"
        else:
            assert gt.expected_image_kind == "documentary_receipt"
        if receipt_kind == "allergy_delivery_slip":
            assert len(gt.allergy_keywords) >= 1

    # Verify Gate 2 deterministically validates V3 extract_record candidate against RenderGroundTruth
    extract_v3 = next(c for c in v3_candidates if c.resolved_target_task() == "extract_record")
    assert isinstance(extract_v3.render_ground_truth, RenderGroundTruth)
    v3_gt = extract_v3.render_ground_truth
    kp0 = extract_v3.known_persons[0]
    allergy_tail = " ".join(v3_gt.allergy_keywords)
    good_extract = ExtractRecordOutput(
        persons=[
            ExtractedPersonCandidate(
                mention=kp0.display_name,
                matched_person_id=kp0.person_id,
                confidence=0.95,
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention=kp0.display_name,
                person_id=kp0.person_id,
                fact_type=FactType.TABOO if v3_gt.allergy_keywords else FactType.EVENT,
                source_speaker=SourceSpeaker.NARRATOR,
                title=f"{v3_gt.location or '票据记录'} {v3_gt.amount_cny:.2f}元",
                content=(
                    f"{v3_gt.date} 与 {kp0.display_name} 凭证记录金额 {v3_gt.amount_cny:.2f} 元 {allergy_tail}"
                ).strip(),
                trigger_date=v3_gt.date,
                confidence=0.94,
            )
        ],
    )
    ok_verdict = verify_labeled_sample(extract_v3, good_extract.model_dump_json())
    assert ok_verdict.passed, f"Expected V3 extract pass, got: {ok_verdict.reasons}"

    bad_extract = good_extract.model_copy(
        update={
            "facts": [
                good_extract.facts[0].model_copy(
                    update={"title": "错误金额", "content": f"{v3_gt.date} 记账 99999.99 元"}
                )
            ]
        }
    )
    bad_verdict = verify_labeled_sample(extract_v3, bad_extract.model_dump_json())
    assert not bad_verdict.passed
    assert bad_verdict.failed_gate == "gate2_render_gt"


def _assert_v2_production_silver_stratification_sync(seeds_dir: Path) -> None:
    for hr in (0.0, 0.15):
        planned = plan_lifestyle_photo_scenarios(seeds_dir=seeds_dir, headroom_ratio=hr)
        for sp in ("train", "val", "holdout"):
            sp_cands = [c for c, _, _ in planned if c.split == sp]
            sp_silver = [c for c in sp_cands if c.scoped_person_tier is Tier.SILVER]
            assert len(sp_silver) >= 9
            silver_extract = [c for c in sp_silver if c.resolved_target_task() == "extract_record"]
            assert len(silver_extract) / len(sp_silver) >= 0.60, (
                f"Expected >=60% Silver V2 on extract_record for split={sp} headroom={hr}, "
                f"got {len(silver_extract)}/{len(sp_silver)}"
            )


@pytest.mark.asyncio
async def test_pair_lifestyle_photos_enforces_caption_silver_and_pure_life_record_ratios(
    tmp_path: Path,
) -> None:
    seeds_dir = _seed_fixture_dir(tmp_path)
    out_dir = tmp_path / "rendered_v2"

    # Explicitly test 60-size split where parse_quota (18) == 2 * silver_quota (9)
    v2_candidates = await pair_lifestyle_photos_batch(
        seeds_dir=seeds_dir,
        out_dir=out_dir,
        split_counts={"train": 60, "val": 5, "holdout": 5},
    )
    assert len(v2_candidates) == 70
    for cand in v2_candidates:
        assert cand.image_rel_path is not None
        _assert_valid_webp_and_pixels(out_dir / cand.image_rel_path)

    captioned = [c for c in v2_candidates if c.caption_text.strip()]
    bare = [c for c in v2_candidates if not c.caption_text.strip()]
    silver = [c for c in v2_candidates if c.scoped_person_tier is Tier.SILVER]
    parse_mode = [c for c in v2_candidates if c.resolved_target_task() == "parse_screenshot"]

    assert 0.62 <= len(captioned) / len(v2_candidates) <= 0.78
    assert 0.22 <= len(bare) / len(v2_candidates) <= 0.38
    assert 0.10 <= len(silver) / len(v2_candidates) <= 0.22
    assert 0.22 <= len(parse_mode) / len(v2_candidates) <= 0.38

    train_60_silver = [c for c in silver if c.split == "train"]
    assert len(train_60_silver) == 9
    train_60_silver_extract = [
        c for c in train_60_silver if c.resolved_target_task() == "extract_record"
    ]
    assert len(train_60_silver_extract) >= 6
    assert len(train_60_silver_extract) / len(train_60_silver) >= 0.60

    pure_life_captioned = [
        c for c in captioned if c.extra_meta.get("expect_pure_life_record") is True
    ]
    assert len(pure_life_captioned) / len(captioned) >= 0.80

    # Also verify production 540/60/60 and +15% headroom 621/69/69 splits
    _assert_v2_production_silver_stratification_sync(seeds_dir)


def _read_bundle_and_verify_sidecar_sync(
    out_archive: Path,
    manifest: BundleManifest,
) -> bytes:
    assert out_archive.is_file()
    sidecar_path = Path(f"{out_archive}.manifest.json")
    assert sidecar_path.is_file()

    archive_bytes = out_archive.read_bytes()
    actual_sha256 = hashlib.sha256(archive_bytes).hexdigest()
    assert manifest.archive_sha256 == actual_sha256
    sidecar_manifest = BundleManifest.model_validate_json(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar_manifest.archive_sha256 == actual_sha256
    return archive_bytes


@pytest.mark.asyncio
async def test_build_prearchive_raw_bundle_packs_zstd_archive_enforces_75pct_life_gravity_and_zero_split_leakage(
    tmp_path: Path,
) -> None:
    import zstandard as zstd

    seeds_dir = _seed_fixture_dir(tmp_path)
    rendered_dir = tmp_path / "rendered_bundle"
    out_archive = tmp_path / "prearchive_raw_bundle.tar.zst"

    manifest = await build_prearchive_raw_bundle(
        out_archive,
        seeds_dir=seeds_dir,
        rendered_dir=rendered_dir,
        vision_split_counts={
            "V1_chat_screenshot": {"train": 12, "val": 4, "holdout": 4},
            "V2_lifestyle_photo": {"train": 10, "val": 4, "holdout": 4},
            "V3_receipt_ticket": {"train": 8, "val": 4, "holdout": 4},
        },
        text_split_counts={
            "T1_noisy_voice_asr": {"train": 16, "val": 4, "holdout": 4},
            "T2_chat_pragmatics": {"train": 16, "val": 4, "holdout": 4},
            "T3_slot_consolidation": {"train": 10, "val": 3, "holdout": 3},
            "T4_safety_classify": {"train": 10, "val": 3, "holdout": 3},
            "T5_summarize_thread": {"train": 6, "val": 2, "holdout": 2},
        },
        concurrency=4,
    )
    assert isinstance(manifest, BundleManifest)
    archive_bytes = _read_bundle_and_verify_sidecar_sync(out_archive, manifest)

    # Mandatory User Directive: >= 75% life-recording gravity, <= 20% auxiliary memo cap
    assert manifest.life_recording_stats.life_story_ratio >= 0.75
    assert manifest.life_recording_stats.auxiliary_memo_ratio <= 0.20
    assert manifest.zero_origin_overlap_verified is True
    assert manifest.zero_benchmark_leakage_verified is True
    assert manifest.pixel_bounds_verified is True

    # Decompress .tar.zst and inspect every entry
    dctx = zstd.ZstdDecompressor()
    tar_bytes = dctx.decompress(archive_bytes, max_output_size=200_000_000)
    blocker = BenchmarkLeakageBlocker.from_repo_defaults()

    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
        names = set(tf.getnames())
        assert "bundle_manifest.json" in names
        assert "candidates/train.jsonl" in names
        assert "candidates/val.jsonl" in names
        assert "candidates/holdout.jsonl" in names

        archived_images = {n for n in names if n.startswith("images/") and n.endswith(".webp")}
        referenced_images: set[str] = set()
        origins_by_split: dict[SplitLiteral, set[str]] = {
            "train": set(),
            "val": set(),
            "holdout": set(),
        }
        all_families_expected: set[TaskFamilyLiteral] = {
            "V1_chat_screenshot",
            "V2_lifestyle_photo",
            "V3_receipt_ticket",
            "T1_noisy_voice_asr",
            "T2_chat_pragmatics",
            "T3_slot_consolidation",
            "T4_safety_classify",
            "T5_summarize_thread",
        }
        all_candidates: list[PreArchiveCandidate] = []

        for split in ("train", "val", "holdout"):
            member = tf.extractfile(f"candidates/{split}.jsonl")
            assert member is not None
            raw_jsonl = member.read().decode("utf-8")
            assert (
                hashlib.sha256(raw_jsonl.encode("utf-8")).hexdigest()
                == (manifest.candidate_file_sha256[split])
            )
            split_cands = [
                PreArchiveCandidate.model_validate_json(ln)
                for ln in raw_jsonl.splitlines()
                if ln.strip()
            ]
            assert {c.task_family for c in split_cands} == all_families_expected
            for c in split_cands:
                assert c.split == split
                canon_origin = canonicalize_origin_id(c.origin_id)
                assert assign_split_by_origin_id(canon_origin) == split
                origins_by_split[split].add(canon_origin)
                assert not blocker.is_leaked(c.all_grounding_text())
                if c.clean_speech_script:
                    assert not blocker.is_leaked(c.clean_speech_script)
                if c.task_family in (
                    "V1_chat_screenshot",
                    "V2_lifestyle_photo",
                    "V3_receipt_ticket",
                ):
                    assert c.image_rel_path is not None
                    assert c.image_rel_path in archived_images
                    referenced_images.add(c.image_rel_path)
                    img_member = tf.extractfile(c.image_rel_path)
                    assert img_member is not None
                    img_bytes = img_member.read()
                    assert img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP"
                    with Image.open(io.BytesIO(img_bytes)) as im:
                        w, h = im.size
                        assert MIN_IMAGE_PIXELS <= w * h <= MAX_IMAGE_PIXELS
                all_candidates.append(c)

        # Strict 1:1 bijection between vision candidates and archived WebP files
        assert referenced_images == archived_images
        assert len(archived_images) == manifest.total_webp_images

        # Zero cross-split origin leakage
        assert origins_by_split["train"].isdisjoint(origins_by_split["val"])
        assert origins_by_split["train"].isdisjoint(origins_by_split["holdout"])
        assert origins_by_split["val"].isdisjoint(origins_by_split["holdout"])

        # Task-specific structural invariants on T1..T5
        t1 = [c for c in all_candidates if c.task_family == "T1_noisy_voice_asr"]
        assert all(c.clean_speech_script and len(c.clean_speech_script) >= 12 for c in t1)
        assert any(c.requires_disambiguation_hint for c in t1)
        assert any(c.extra_meta.get("has_self_correction") for c in t1)
        assert sum(1 for c in t1 if c.extra_meta.get("expect_pure_life_record")) / len(t1) >= 0.75

        t2 = [c for c in all_candidates if c.task_family == "T2_chat_pragmatics"]
        assert any(c.is_pleasantry for c in t2)
        assert any("[RIGHT_BUBBLE/我]" in c.input_text for c in t2)
        assert sum(1 for c in t2 if c.extra_meta.get("expect_pure_life_record")) / len(t2) >= 0.75

        t3 = [c for c in all_candidates if c.task_family == "T3_slot_consolidation"]
        assert all(c.resolve_existing_facts_count() >= 2 for c in t3)
        assert any(c.requires_dietary_conflict_hold for c in t3)

        t4 = [c for c in all_candidates if c.task_family == "T4_safety_classify"]
        t4_hints = {str(c.extra_meta.get("expected_safety_hint")) for c in t4}
        assert {"crisis", "violence_victim", "normal_hyperbole", "third_party_attack"} <= t4_hints

        t5 = [c for c in all_candidates if c.task_family == "T5_summarize_thread"]
        assert all(
            "<previous_summary>" in c.input_text and "<recent_turns>" in c.input_text for c in t5
        )
        for c in t5:
            for kp in c.known_persons:
                assert isinstance(kp.person_id, UUID)


def test_cli_entrypoints_run_help_with_zero_runpy_warnings() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    for mod in ("ml.prearchive.render_multimodal_assets", "ml.prearchive.pack_raw_bundle"):
        proc = subprocess.run(
            [sys.executable, "-W", "error::RuntimeWarning", "-m", mod, "--help"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert proc.returncode == 0, (
            f"{mod} --help failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
        )


def test_full_scale_text_candidate_pools_pass_gate7_dedup_and_name_cap(
    tmp_path: Path,
) -> None:
    from collections import Counter

    from ml.prearchive.pack_raw_bundle import (
        DEFAULT_TEXT_SPLIT_COUNTS,
        build_t1_noisy_voice_candidates,
        build_t2_chat_pragmatics_candidates,
        build_t3_slot_consolidation_candidates,
        build_t4_safety_classify_candidates,
        build_t5_summarize_thread_candidates,
    )

    empty_seeds_dir = tmp_path / "empty_seeds"
    empty_seeds_dir.mkdir(parents=True, exist_ok=True)

    blocker = BenchmarkLeakageBlocker.from_repo_defaults()
    builder_dedup = NgramDeduplicator(threshold=0.68)
    verifier_dedup = NgramDeduplicator(threshold=0.72)

    # 1. Plan full-scale V1 (880), V2 (759 w/ +15% headroom), and V3 (506 w/ +15% headroom)
    v1_jobs = plan_chat_screenshot_scenarios(seeds_dir=empty_seeds_dir)
    v2_jobs = plan_lifestyle_photo_scenarios(seeds_dir=empty_seeds_dir, headroom_ratio=0.15)
    v3_jobs = plan_documentary_receipt_scenarios(seeds_dir=empty_seeds_dir, headroom_ratio=0.15)

    assert len(v1_jobs) == 880
    assert len(v2_jobs) == 759
    assert len(v3_jobs) == 506

    # Verify V1 HTML <-> ScreenshotParseOutput JSON 1:1 parity & wechat_light/wechat_dark [转账] coverage
    v1_transfer_by_skin: Counter[str] = Counter()
    v1_gate_dedup = NgramDeduplicator(threshold=0.72)
    for cand, html_doc in v1_jobs:
        assert cand.deterministic_output_json is not None
        parsed = ScreenshotParseOutput.model_validate_json(cand.deterministic_output_json)
        for bubble in parsed.bubbles:
            assert html.escape(bubble.text) in html_doc, (
                f"V1 HTML/JSON desync in {cand.candidate_id}: {bubble.text!r} missing from HTML"
            )
        if cand.extra_meta.get("has_transfer_card"):
            v1_transfer_by_skin[str(cand.extra_meta.get("skin"))] += 1
            assert 'class="transfer-card"' in html_doc
        verdict = verify_labeled_sample(
            cand,
            cand.deterministic_output_json,
            deduplicator=v1_gate_dedup,
        )
        assert verdict.passed, (
            f"Full-scale V1 {cand.candidate_id} failed {verdict.failed_gate}: {verdict.reasons}"
        )

    assert v1_transfer_by_skin["wechat_light"] >= 35
    assert v1_transfer_by_skin["wechat_dark"] >= 35

    # Verify V3 506-scale full subtype diversity (12306 train, cinema, electricity/gas/water, all 8 allergens)
    v3_12306_cnt = 0
    v3_cinema_cnt = 0
    v3_elec_cnt = 0
    v3_gas_cnt = 0
    v3_water_cnt = 0
    v3_allergens: set[str] = set()
    for cand, html_doc, _, _ in v3_jobs:
        ocr = cand.ocr_ground_truth_text
        for line in ocr.splitlines():
            assert html.escape(line) in html_doc, (
                f"V3 HTML/OCR desync in {cand.candidate_id}: {line!r} missing from HTML"
            )
        if "12306" in ocr:
            v3_12306_cnt += 1
        if "电影" in ocr:
            v3_cinema_cnt += 1
        if "电费" in ocr:
            v3_elec_cnt += 1
        if "燃气" in ocr:
            v3_gas_cnt += 1
        if "水费" in ocr:
            v3_water_cnt += 1
        if isinstance(cand.render_ground_truth, RenderGroundTruth):
            v3_allergens.update(cand.render_ground_truth.allergy_keywords)

    assert v3_12306_cnt >= 25
    assert v3_cinema_cnt >= 8
    assert v3_elec_cnt >= 30
    assert v3_gas_cnt >= 15
    assert v3_water_cnt >= 15
    assert v3_allergens == {"花生", "海鲜", "香菜", "芒果", "乳糖", "芝麻", "酒精", "芹菜"}

    # 2. Build full-scale T1..T5 (3,735) and combine with V1..V3 (2,145) -> 5,880 total candidates
    all_cands: list[PreArchiveCandidate] = [
        *(c for c, _ in v1_jobs),
        *(c for c, _, _ in v2_jobs),
        *(c for c, _, _, _ in v3_jobs),
    ]
    offsets = {"t1": 0, "t2": 0, "t3": 0, "t4": 0, "t5": 0}
    for split in ("train", "val", "holdout"):
        for key, fam, fn in (
            ("t1", "T1_noisy_voice_asr", build_t1_noisy_voice_candidates),
            ("t2", "T2_chat_pragmatics", build_t2_chat_pragmatics_candidates),
            ("t3", "T3_slot_consolidation", build_t3_slot_consolidation_candidates),
            ("t4", "T4_safety_classify", build_t4_safety_classify_candidates),
            ("t5", "T5_summarize_thread", build_t5_summarize_thread_candidates),
        ):
            n = DEFAULT_TEXT_SPLIT_COUNTS[fam][split]  # type: ignore[index]
            batch = fn(
                split=split,
                target_count=n,
                split_seeds=(),
                blocker=blocker,
                dedup=builder_dedup,
                start_offset=offsets[key],
            )
            offsets[key] += n
            all_cands.extend(batch)

    assert len(all_cands) == 5880
    primary_name_counter: Counter[str] = Counter()
    all_ref_name_counter: Counter[str] = Counter()
    fam_eligible: Counter[str] = Counter()
    fam_passes: Counter[str] = Counter()

    for c in all_cands:
        assert not blocker.is_leaked(c.all_grounding_text())
        surface = c.dedup_text()
        if surface.strip():
            fam_eligible[c.task_family] += 1
            is_uniq, _ = verifier_dedup.check_and_register(c.task_family, surface)
            if is_uniq:
                fam_passes[c.task_family] += 1
        if c.known_persons:
            primary_name_counter[c.known_persons[0].display_name] += 1
            for kp in c.known_persons:
                all_ref_name_counter[kp.display_name] += 1

    # >= 99% Gate-7 (< 0.72 Jaccard) uniqueness overall AND in every individual V1..V3 + T1..T5 family
    total_eligible = sum(fam_eligible.values())
    total_passes = sum(fam_passes.values())
    assert total_passes / total_eligible >= 0.99
    for fam, elig in fam_eligible.items():
        assert fam_passes[fam] / elig >= 0.99, (
            f"Family {fam} Gate-7 pass rate {fam_passes[fam]}/{elig} < 99%"
        )

    # Spec Anti-Goal 2.3.1: combined V1..V3 + T1..T5 single contact-name share <= 1.5%
    most_common_primary_name, most_common_primary_cnt = primary_name_counter.most_common(1)[0]
    assert most_common_primary_cnt / len(all_cands) <= 0.015, (
        f"Combined primary contact name {most_common_primary_name!r} share "
        f"{most_common_primary_cnt}/{len(all_cands)} exceeds 1.5%"
    )
    most_common_ref_name, most_common_ref_cnt = all_ref_name_counter.most_common(1)[0]
    assert most_common_ref_cnt / len(all_cands) <= 0.015, (
        f"Combined all-ref contact name {most_common_ref_name!r} share "
        f"{most_common_ref_cnt}/{len(all_cands)} exceeds 1.5%"
    )
