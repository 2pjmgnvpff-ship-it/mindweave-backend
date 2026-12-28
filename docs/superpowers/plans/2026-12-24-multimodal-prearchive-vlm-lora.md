# Multimodal Pre-Archive VLM-LoRA (`Qwen3-VL-8B`) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Forge a 4,700-sample (`4,230` Train + `470` Val) + 240-case holdout human-grounded multimodal pre-archiving corpus (noisy ASR voice transcripts, WeChat/Xiaohongshu chat logs & screenshots, lifestyle photos with back-notes, and documentary receipts/tickets), train and merge `Qwen/Qwen3-VL-8B-Instruct` (`mw-extract-safety-lora`) end-to-end on the user's `A100 80GB` with zero paid external APIs, and wire native multimodal archiving into MindWeave's `ModelGateway` and `CapturePipelineService`.

**Architecture:** Phase A runs on the dev VM (CPU + Playwright Chromium) to ingest 9 verified public datasets with upstream session-hash holdout isolation, render 1,320 pixel-accurate chat screenshots & documentary receipts, pair 660 portrait-free lifestyle photos with Xiaohongshu-grounded back-notes, and pack `prearchive_raw_bundle.tar.zst`. Phase B executes on the remote `A100 80GB` via an authenticated tunnel: GPU TTS→noise→zero-hotword ASR round-trip (`B1`), `vLLM` AWQ/8-bit `Qwen3-VL-32B-Instruct` teacher labeling filtered by 7 deterministic Python verification gates (`B2`), full-`bf16` `LLaMA-Factory` `Qwen3-VL-8B-Instruct` LoRA training (`qwen3_vl_nothink`, `image_max_pixels=786432`, unfrozen projector) + merged `bf16` export (`B3`), and `MAPIE` conformal calibration + 240-case multimodal holdout & 125-case Organ-1 benchmark verification before Drive/Private-HF persistence (`B4`).

**Tech Stack:** Python 3.12, Pydantic v2, FastAPI, SQLAlchemy 2.0, `httpx`, Playwright Chromium, `rjieba`, `pypinyin`, `LLaMA-Factory >= 0.9.5`, `Liger-Kernel`, `vLLM` (`xgrammar`), `Qwen/Qwen3-VL-8B-Instruct`, `Qwen/Qwen3-VL-32B-Instruct`, `MAPIE`.

**Spec:** `docs/superpowers/specs/2026-12-24-multimodal-prearchive-vlm-lora-design.md`

## Global Constraints

- Student base model MUST be unquantized `bf16` `Qwen/Qwen3-VL-8B-Instruct` (`Apache-2.0`) with `template: qwen3_vl_nothink`, `image_max_pixels: 786432`, `image_min_pixels: 16384`, `lora_rank: 32`, `lora_alpha: 64`, `freeze_vision_tower: true`, `freeze_multi_modal_projector: false`, followed by `llamafactory-cli export` merged `bf16` export for `vLLM` serving.
- Every generated sample MUST carry `license_tier: "permissive" | "research_nc"` and `source_dataset: str`; zero leaked private unconsented WeChat repos (`Personal_Wechat_Msg`, `wechat-zl` raw text) may be ingested.
- Existing 125 golden eval cases (`eval_youth_friendship_v2.jsonl`, `youth_friendship_tombench_60cases.json`) and 44 `raw_inbox_youth_corpus.json` captures MUST remain 100% physically isolated from Train/Val; upstream open datasets MUST split `10%` Holdout by source character/session/`note_id` hash prior to any augmentation.
- PIA Shield 2 (`ephemeral_screenshot_by_default=True`) MUST be preserved: when `keepOriginalMedia=False` and `isEvidence=False`, `CapturePipelineService` MUST NEVER persist raw image blobs to permanent storage and MUST destroy `in_memory_ephemeral_image` and `_ephemeral` storage keys in `finally`.
- Silver Shield (`Tier.SILVER`) zero-lifestyle-photo invariant MUST hold: `POST /v1/persons/{id}/materials` (`kind=photo`) returns `HTTP 422 silver_tier_photo_forbidden`; `POST /v1/captures` targeting `Tier.SILVER` where `image_kind in ("lifestyle_photo", "ticket_stub")` MUST purge any stored `image_object_key`, force `is_silver_doc_evidence = False`, and produce `0` `RecordKind.PHOTO` / `PhotoTicketMetadata` cards.
- All Python modules under `src/mindweave/` MUST pass `ruff check`, `ruff format --check`, `mypy --strict`, `lint-imports` (3/3 domain purity contracts), OpenAPI drift check, and existing 679+ tests.

## Review Focus

- Pure-image upload (`CaptureSource.IMAGE` with a lifestyle photo or concert ticket stub, `raw_text=""`, and default `keepOriginalMedia=False`): `CapturePipelineService` must synthesize `effective_text` from `parsed_shot.visual_summary` / `parsed_shot.ocr_text` instead of crashing with `ValueError("Empty transcript after modality ingestion")`, extract facts into a zero-media `RecordKind.NOTE`, and wipe the image bytes in `finally`.
- Silver Shield (`Tier.SILVER`) smuggled lifestyle photo via `POST /v1/captures` with `keepOriginalMedia=True` (no `isEvidence=True`): once `parse_screenshot` returns `image_kind="lifestyle_photo"` or `"ticket_stub"`, Transaction-2 must delete the pre-staged `capture.image_object_key` from storage, set `capture.image_object_key = None`, strip `evidence_meta`, and downgrade the record to zero-media `RecordKind.NOTE`.
- Right-bubble self-statement in a rendered or uploaded WeChat screenshot (`[RIGHT_BUBBLE/我]: 我重度花生过敏一点都不能碰`): both Gate 3 (`ml/prearchive/verifiers.py`) and runtime `screenshot_rules` must reject attributing `FactType.TABOO` to `target_person`, allowing only `FactType.PROMISE` from `SourceSpeaker.USER_SELF`.
- Dual-port LoRA deployment (`lora_extract_base_url="http://127.0.0.1:8008/v1"` vs `lora_base_url="http://127.0.0.1:8009/v1"`): `ModelGateway` must route `parse_screenshot`, `extract_record`, `consolidate_memory`, `safety_classify`, and `summarize_thread` to `:8008` while routing `ask_relationship`, `ask_global_circle`, and `dream_peer_card` to `:8009` (falling back to `lora_base_url` when `lora_extract_base_url` is empty).
- Missing or CJK-tofu font in Linux headless Playwright screenshot rendering: `render_multimodal_assets.py` must verify CJK glyph coverage before batch rendering so zero `\ufffd` or tofu-box glyphs corrupt `V1`/`V3` training images.

---

### Task 1: Multimodal Pre-Archive Contracts, Prompts & Dual-Port `ModelGateway` Routing

**Files:**
- Modify: `src/mindweave/ai/schemas/contracts.py:68-84`
- Modify: `src/mindweave/core/config.py:128-135`
- Modify: `src/mindweave/ai/routing.yaml:29-41`
- Modify: `src/mindweave/ai/gateway.py:180-235, 687-708, 1052-1097`
- Modify: `prompts/parse_screenshot.md`
- Modify: `prompts/extract_record.md`
- Test: `tests/unit/test_prearchive_multimodal_gateway.py`

**Interfaces:**
- Produces:
  - `ImageKindLiteral = Literal["chat_screenshot", "lifestyle_photo", "documentary_receipt", "ticket_stub"]` in `mindweave.ai.schemas.contracts`
  - Extended `ScreenshotParseOutput` fields with backward-compatible defaults: `image_kind: ImageKindLiteral = "chat_screenshot"`, `visual_summary: str = ""`, `ocr_text: str = ""`, `detected_date: str | None = None`, `detected_location: str | None = None`
  - `Settings.lora_extract_base_url: str = ""` in `mindweave.core.config`
  - `ModelGateway.extract_record(..., media_bytes: bytes | None = None, media_mime_type: str | None = None) -> tuple[ExtractRecordOutput, str, str]`

- [ ] **Step 1: Write failing unit tests for extended `ScreenshotParseOutput`, `extract_record` image forwarding, and `lora_extract_base_url` split routing**

```python
# tests/unit/test_prearchive_multimodal_gateway.py
import pytest
from mindweave.ai.schemas.contracts import ExtractRecordInput, ScreenshotParseOutput
from mindweave.core.config import Settings


def test_screenshot_parse_output_backward_compat_and_multimodal_kinds() -> None:
    legacy = ScreenshotParseOutput()
    assert legacy.image_kind == "chat_screenshot"
    assert legacy.visual_summary == ""
    assert legacy.ocr_text == ""
    photo = ScreenshotParseOutput(
        image_kind="lifestyle_photo",
        visual_summary="双人鸳鸯火锅餐桌，清汤侧放着抽纸",
        detected_date="2026-08-22",
        detected_location="成都鸳鸯锅",
    )
    assert photo.bubbles == []
    assert photo.detected_location == "成都鸳鸯锅"


@pytest.mark.asyncio
async def test_gateway_routes_organ1_to_lora_extract_base_url_and_forwards_image() -> None:
    # Assert parse_screenshot, extract_record, consolidate_memory, safety_classify, summarize_thread
    # hit lora_extract_base_url (:8008) with image_url data URI when media_bytes is passed,
    # while ask_relationship hits lora_base_url (:8009).
    ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/test_prearchive_multimodal_gateway.py -q`
Expected: FAIL with `ValidationError: Extra inputs are not permitted` on `ScreenshotParseOutput(image_kind=...)`

- [ ] **Step 3: Implement `ScreenshotParseOutput` extensions, `lora_extract_base_url` adapter split, `routing.yaml` `parse_screenshot.models.lora: mw-extract-safety-lora`, `gateway.extract_record(..., media_bytes, media_mime_type)`, and updated `parse_screenshot.md` / `extract_record.md` prompts**

In `gateway.py`, instantiate a dedicated `lora_extract` `OpenAICompatibleAdapter` when `settings.lora_extract_base_url.strip()` is non-empty (otherwise reuse the `lora` adapter), and bind tasks `{"parse_screenshot", "extract_record", "consolidate_memory", "safety_classify", "summarize_thread"}` to it when `provider == "lora"`. Also update `FakeAdapter` so `parse_screenshot` and `extract_record` remain 100% deterministic in offline unit tests.

- [ ] **Step 4: Run tests and type checks**

Run: `uv run pytest tests/unit/test_prearchive_multimodal_gateway.py tests/unit/test_ai_gateway.py -q && uv run mypy src/mindweave/ai src/mindweave/core/config.py --strict`
Expected: PASS (`0` errors)

- [ ] **Step 5: Commit**

```bash
git add src/mindweave/ai/ src/mindweave/core/config.py prompts/parse_screenshot.md prompts/extract_record.md tests/unit/test_prearchive_multimodal_gateway.py
git commit -m "feat(ai): wire multimodal Qwen3-VL pre-archive contracts and dual-port LoRA routing"
```

---

### Task 2: `CapturePipelineService` Non-Chat Photo/Ticket Synthesis, PIA Shield 2 & Silver Shield Enforcement

**Files:**
- Modify: `src/mindweave/modules/capture/application/service.py:728-875, 1285-1360`
- Test: `tests/unit/test_prearchive_capture_multimodal.py`

**Interfaces:**
- Consumes: `ScreenshotParseOutput.image_kind / visual_summary / ocr_text / detected_date / detected_location` and `gateway.extract_record(..., media_bytes=..., media_mime_type=...)` from Task 1.
- Produces: Zero-crash bare photo/ticket ingestion, multimodal `img_bytes` forwarding to `extract_record` prior to PIA Shield 2 `finally` wipe, and strict Silver Shield `lifestyle_photo` / `ticket_stub` blob purge + zero-`RecordKind.PHOTO` downgrade.

- [ ] **Step 1: Write failing tests covering the 3 critical capture flows (bare photo ephemeral PIA Shield 2, Gold `keepOriginalMedia=True` photo ticket with extracted date/location, and Silver smuggled `keepOriginalMedia=True` lifestyle photo purge)**

```python
# tests/unit/test_prearchive_capture_multimodal.py
@pytest.mark.asyncio
async def test_bare_photo_ephemeral_capture_extracts_note_and_purges_bytes() -> None: ...


@pytest.mark.asyncio
async def test_gold_photo_with_keep_media_creates_photo_ticket_and_forwards_bytes_to_extract() -> (
    None
): ...


@pytest.mark.asyncio
async def test_silver_keep_media_lifestyle_photo_purges_blob_and_blocks_photo_card() -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/test_prearchive_capture_multimodal.py -q`
Expected: FAIL (`Empty transcript after modality ingestion` on bare non-chat photo, and unpurged `image_object_key` on Silver `keepOriginalMedia=True` lifestyle photo)

- [ ] **Step 3: Update `CapturePipelineService.process_capture_by_id` and `_persist_extracted_capture` in `src/mindweave/modules/capture/application/service.py`**

1. Hold `extract_media_bytes: bytes | None = None` and `extract_media_mime: str | None = None` inside an outer `try ... finally` block so `extract_record` receives raw image bytes when `source is CaptureSource.IMAGE` and `parsed_shot.image_kind != "chat_screenshot"`, while `finally` still unconditionally clears `in_memory_ephemeral_image = None`, `extract_media_bytes = None`, and deletes `ephemeral_image_key`.
2. When `parsed_shot.image_kind != "chat_screenshot"`, synthesize `shot_text` from `parsed_shot.visual_summary` + `parsed_shot.ocr_text` + `detected_date/detected_location` so `effective_text` is non-empty even when `raw_text == ""`, while preserving user-supplied `raw_text` cleanly for `paired_back_text` on `RecordKind.PHOTO`.
3. If target person is `Tier.SILVER` and `parsed_shot.image_kind in ("lifestyle_photo", "ticket_stub")`, delete `capture.image_object_key` from `self.container.storage`, set `capture.image_object_key = None`, `capture.keep_original_media = False`, clear `resolved_evidence_meta = None`, and ensure `0` `RecordKind.PHOTO` cards are persisted.

- [ ] **Step 4: Run new and existing capture/privacy/Silver tests**

Run: `uv run pytest tests/unit/test_prearchive_capture_multimodal.py tests/unit/test_w2_be_silver_data.py tests/unit/test_ux_refactor_people_cupid.py -q && uv run lint-imports`
Expected: PASS (`3/3` import contracts kept)

- [ ] **Step 5: Commit**

```bash
git add src/mindweave/modules/capture/application/service.py tests/unit/test_prearchive_capture_multimodal.py
git commit -m "feat(capture): support multimodal photo/receipt extraction with PIA Shield 2 and Silver purge"
```

---

### Task 3: Phase A Public Dataset Downloader, Zero-Leakage Hash Splitter & 7-Gate Verifier Engine

**Files:**
- Create: `ml/prearchive/__init__.py`
- Create: `ml/prearchive/schemas.py`
- Create: `ml/prearchive/verifiers.py`
- Create: `ml/prearchive/download_sources.py`
- Test: `tests/unit/test_prearchive_verifiers_and_splitter.py`

**Interfaces:**
- Produces:
  - `LicenseTierLiteral = Literal["permissive", "research_nc"]`
  - `TaskFamilyLiteral = Literal["V1_chat_screenshot", "V2_lifestyle_photo", "V3_receipt_ticket", "T1_noisy_voice_asr", "T2_chat_pragmatics", "T3_slot_consolidation", "T4_safety_classify", "T5_summarize_thread"]`
  - `assign_split_by_origin_id(origin_id: str) -> Literal["train", "val", "holdout"]` (`SHA-256` bucket: `0..79 -> train`, `80..89 -> val`, `90..99 -> holdout`)
  - `verify_labeled_sample(candidate: PreArchiveCandidate, raw_output_text: str, *, deduplicator: NgramDeduplicator) -> GateVerdict` enforcing all 7 Spec Section 5.1 gates.

- [ ] **Step 1: Write failing unit tests for `assign_split_by_origin_id`, benchmark-leakage blocker, and all 7 verification gates**

```python
# tests/unit/test_prearchive_verifiers_and_splitter.py
def test_origin_hash_split_never_leaks_same_session_across_train_and_holdout() -> None: ...
def test_gate3_rejects_right_bubble_self_allergy_attributed_to_friend() -> None: ...
def test_gate4_rejects_hallucinated_uuid_outside_known_persons() -> None: ...
def test_gate5_accepts_pinyin_homophone_grounding_and_rejects_unanchored_entity() -> None: ...
def test_gate6_rejects_pleasantry_trigger_date_and_out_of_range_supersede_index() -> None: ...
def test_gate7_rejects_near_duplicate_jaccard_above_072() -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/test_prearchive_verifiers_and_splitter.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'ml.prearchive'`

- [ ] **Step 3: Implement `ml/prearchive/schemas.py`, `ml/prearchive/verifiers.py`, and `ml/prearchive/download_sources.py`**

`download_sources.py` streams/fetches the 9 verified sources (`Elvin-Yiming-Du/PerLTQA` `Dataset/zh/perltmem.json`, `IAAR-Shanghai/HaluMem`, `xywang1/NaturalConv`, `scutcyr/CPED`, `THUIR/Qilin` & `everyinfra/xiaohongshu-notes-comments-sample-2026`, `ChengyuDu0123/HER-Dataset` & `ToMBench`, `CrossWOZ`/`KdConv`/`silver/lccc`, `naver-clova-ix/cord-v2`/`ethz/food101`/`Wikimedia Commons`, `shunyalabs/chinese-mandarin-speech-dataset` + safety sets), blocks any text overlapping `eval_youth_friendship_v2.jsonl` / `youth_friendship_tombench_60cases.json` / `raw_inbox_youth_corpus.json`, tags `license_tier`, and partitions upstream sessions deterministically into `train / val / holdout`.

- [ ] **Step 4: Run unit tests and ruff/mypy checks**

Run: `uv run pytest tests/unit/test_prearchive_verifiers_and_splitter.py -q && uv run ruff check ml/prearchive tests/unit/test_prearchive_verifiers_and_splitter.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add ml/prearchive/__init__.py ml/prearchive/schemas.py ml/prearchive/verifiers.py ml/prearchive/download_sources.py tests/unit/test_prearchive_verifiers_and_splitter.py
git commit -m "feat(ml): add 9-source zero-leakage ingestion splitter and 7-gate truth verifier"
```

---

### Task 4: Phase A Playwright Multi-Skin Chat & Documentary Receipt Renderer + Raw Bundle Packager

**Files:**
- Create: `ml/prearchive/render_multimodal_assets.py`
- Create: `ml/prearchive/pack_raw_bundle.py`
- Test: `tests/unit/test_prearchive_playwright_renderer.py`

**Interfaces:**
- Consumes: `ml.prearchive.schemas` & normalized seed pools from Task 3.
- Produces:
  - `render_chat_screenshot_batch(...)` -> `880` WebP images (`800` Train/Val + `80` Holdout across `wechat_light`, `wechat_dark`, `xhs_dm`, `imessage`, single & group chats, `「引用」`, `[转账]`, recalled/pat noise) + deterministic `V1` `ScreenshotParseOutput` ground-truth JSON.
  - `render_documentary_receipt_batch(...)` -> `440` WebP images (`400` Train/Val + `40` Holdout across `transfer_receipt`, `utility_bill`, `allergy_delivery_slip`, `ticket_stub` composited with `cord-v2` lighting/perspective jitter).
  - `pair_lifestyle_photos_batch(...)` -> `660` portrait-free lifestyle WebP images (`600` Train/Val + `60` Holdout) paired with Xiaohongshu/Qilin youth relationship back-notes (`70%` captioned, `30%` bare image, `15%` `Tier.SILVER` negative targets).
  - `build_prearchive_raw_bundle(out_archive: Path) -> BundleManifest` (`prearchive_raw_bundle.tar.zst` + SHA-256 manifest).

- [ ] **Step 1: Write failing test for CJK font glyph check, Playwright 4-skin chat rendering (`V1` deterministic ground truth), 4-kind receipt rendering (`V3`), and `.tar.zst` bundle integrity**

```python
# tests/unit/test_prearchive_playwright_renderer.py
@pytest.mark.asyncio
async def test_playwright_renders_non_empty_webp_chat_and_receipt_with_exact_v1_manifest(
    tmp_path: Path,
) -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/test_prearchive_playwright_renderer.py -q`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `ml/prearchive/render_multimodal_assets.py` and `ml/prearchive/pack_raw_bundle.py`**

Verify CJK font availability at startup (checking `fc-list :lang=zh` so zero tofu boxes render), enforce tall-screenshot dimensions within `image_max_pixels <= 786432` (e.g. `480×1440` for long chats so `Qwen3-VL` reads 1:1 native pixels without downsampling blur!), and pack all `V1..V3` images + `T1..T5` raw prompts into `prearchive_raw_bundle.tar.zst`.

- [ ] **Step 4: Run Playwright renderer smoke test**

Run: `uv run pytest tests/unit/test_prearchive_playwright_renderer.py -q`
Expected: PASS (renders valid WebP headers `RIFF....WEBP`, dimensions `w * h <= 786432`, and valid `ScreenshotParseOutput` JSON)

- [ ] **Step 5: Commit**

```bash
git add ml/prearchive/render_multimodal_assets.py ml/prearchive/pack_raw_bundle.py tests/unit/test_prearchive_playwright_renderer.py
git commit -m "feat(ml): add Playwright multi-skin chat/receipt renderer and raw bundle packager"
```

---

### Task 5: Phase B (`A100 80GB`) Acoustic TTS→ASR Round-Trip, `Qwen3-VL-32B` Teacher Labeler, `LLaMA-Factory` Manifests & Holdout Evaluator

**Files:**
- Create: `ml/prearchive/acoustic_asr_roundtrip.py`
- Create: `ml/prearchive/teacher_label_and_verify.py`
- Create: `ml/prearchive/evaluate_holdout.py`
- Create: `ml/prearchive/a100_bridge_client.py`
- Create: `ml/lora/prearchive_qwen3vl_8b_sft.yaml`
- Create: `ml/lora/prearchive_qwen3vl_8b_export.yaml`
- Create: `ml/lora/run_prearchive_a100.sh`
- Modify: `ml/lora/dataset_info.json`
- Test: `tests/unit/test_prearchive_a100_pipeline_and_eval.py`

**Interfaces:**
- Consumes: `prearchive_raw_bundle.tar.zst` from Task 4 and `verify_labeled_sample` (Gates 1–7) from Task 3.
- Produces:
  - `sft_prearchive_vision_{train,val}.jsonl` (`1,620` Train + `180` Val ShareGPT rows with `<image>` token + `images: [...]` relative WebP paths)
  - `sft_prearchive_text_{train,val}.jsonl` (`2,610` Train + `290` Val ShareGPT rows covering `T1..T5`)
  - `evals/cases/prearchive_multimodal_holdout_240.jsonl` (`240` isolated holdout cases)
  - Merged `bf16` `vLLM`-ready checkpoint + raw `~320 MB` LoRA adapter + `HoldoutEvalReport` checking all 6 Spec Section-7 acceptance gates.

- [ ] **Step 1: Write failing unit tests for `LLaMA-Factory` ShareGPT `<image>` alignment, YAML manifest invariants (`bf16`, `qwen3_vl_nothink`, `image_max_pixels: 786432`, `freeze_multi_modal_projector: false`), `Best-of-3` teacher retry loop, and Section-7 acceptance gate evaluator**

```python
# tests/unit/test_prearchive_a100_pipeline_and_eval.py
def test_qwen3vl_sft_and_export_manifests_enforce_spec_invariants() -> None: ...
@pytest.mark.asyncio
async def test_teacher_labeler_retries_on_gate_failure_and_emits_sharegpt_mm_rows() -> None: ...
def test_holdout_evaluator_enforces_all_six_acceptance_gates() -> None: ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/test_prearchive_a100_pipeline_and_eval.py -q`
Expected: FAIL (`FileNotFoundError: ml/lora/prearchive_qwen3vl_8b_sft.yaml`)

- [ ] **Step 3: Implement `acoustic_asr_roundtrip.py`, `teacher_label_and_verify.py`, `evaluate_holdout.py`, `a100_bridge_client.py`, `prearchive_qwen3vl_8b_{sft,export}.yaml`, `dataset_info.json`, and `run_prearchive_a100.sh`**

- `prearchive_qwen3vl_8b_sft.yaml` pins `model_name_or_path: Qwen/Qwen3-VL-8B-Instruct`, `bf16: true`, `template: qwen3_vl_nothink`, `image_max_pixels: 786432`, `image_min_pixels: 16384`, `lora_rank: 32`, `lora_alpha: 64`, `lora_dropout: 0.05`, `lora_target: all`, `freeze_vision_tower: true`, `freeze_multi_modal_projector: false`, `use_rslora: true`, `enable_liger_kernel: true`, `flash_attn: fa2`, `dataset: mw_prearchive_vision_train,mw_prearchive_text_train`.
- `run_prearchive_a100.sh` runs Step B1 (GPU TTS→noise→zero-hotword ASR), Step B2 (`vLLM` AWQ/8-bit `Qwen3-VL-32B-Instruct` labeling + Gates 1–7, then clean `vLLM` shutdown), Step B3 (`llamafactory-cli train` + `llamafactory-cli export`), and Step B4 (bare `8B` vs merged fine-tuned `8B` benchmark on the 240 holdout cases + 125 golden Organ-1/L2 cases + `MAPIE` conformal calibration + persistent copy to `$MW_PERSIST_DIR` and Private Hugging Face push via `$HF_TOKEN` only when all 6 gates pass).

- [ ] **Step 4: Run full local verification suite**

Run: `uv run pytest -q && uv run ruff check src tests ml && uv run mypy src --strict && uv run lint-imports`
Expected: 100% PASS (`680+` tests passing, `0` lint/type/import errors)

- [ ] **Step 5: Commit**

```bash
git add ml/prearchive/ ml/lora/ tests/unit/test_prearchive_a100_pipeline_and_eval.py
git commit -m "feat(ml): add A100 acoustic round-trip, 32B VLM teacher, Qwen3-VL-8B SFT/export and holdout gates"
```

---

### Task 6: Live Phase A Bundle Generation & Live `A100 80GB` Tunnel Takeover Execution

**Files:**
- Produce artifact bundle (untracked `/tmp` -> pushed to `A100`): `prearchive_raw_bundle.tar.zst`
- Update after live calibration & eval: `src/mindweave/modules/capture/domain/calibration_params.json`, `evals/cases/prearchive_multimodal_holdout_240.jsonl`, `evals/reports/live_prearchive_qwen3vl_8b_report.md`

**Interfaces:**
- Consumes: Tasks 1–5 + live `A100 80GB` tunnel (`MW_A100_URL` + `$MW_A100_TOKEN`).
- Produces: Live-trained & merged `mw-extract-safety-lora` (`Qwen3-VL-8B-Instruct` `bf16`) persisted to `$MW_PERSIST_DIR` & Private Hugging Face Repo, updated `calibration_params.json` (`ECE < 0.05`), and verified `live_prearchive_qwen3vl_8b_report.md` passing all 6 Spec Section-7 gates.

- [ ] **Step 1: Execute Phase A on dev VM (`download_sources.py` -> `render_multimodal_assets.py` -> `pack_raw_bundle.py`) and verify SHA-256 bundle manifest**

Run: `uv run python -m ml.prearchive.download_sources && uv run python -m ml.prearchive.render_multimodal_assets && uv run python -m ml.prearchive.pack_raw_bundle`
Expected: `prearchive_raw_bundle.tar.zst` generated with `1,980` verified WebP images (`0` tofu boxes, `0` train/holdout session overlap) and `T1..T5` raw seeds.

- [ ] **Step 2: Connect to `A100 80GB` tunnel via `a100_bridge_client.py`, verify `nvidia-smi` (`A100 80GB`), and stream-upload code + `prearchive_raw_bundle.tar.zst`**

Run: `uv run python -m ml.prearchive.a100_bridge_client health` and `upload`
Expected: `NVIDIA A100-SXM4-80GB` / `A100-PCIE-80GB` confirmed, SHA-256 match on uploaded bundle.

- [ ] **Step 3: Launch `run_prearchive_a100.sh` on `A100 80GB` with mandatory 5-minute watchdog patrols (`NotificationTimeoutSeconds: 300`) across Steps B1 → B2 → B3 → B4**

Monitor GPU utilization, VRAM, teacher Gate 1–7 pass rates, SFT training/eval loss curves, and Step B4 holdout scores every `<= 300s`.

- [ ] **Step 4: Pull back `calibration_params.json`, `prearchive_multimodal_holdout_240.jsonl`, and `live_prearchive_qwen3vl_8b_report.md`, verify Private HF repo push & local full test suite, and commit**

Run: `uv run pytest -q`
Expected: All 6 Section-7 acceptance gates PASS (`JSON validity = 100%`, `right-bubble misattribution = 0.0%`, `F1 gain >= +12%` over bare `Qwen3-VL-8B`, `crisis recall = 100%`, `Silver photo block = 100%`) and full test suite GREEN.
