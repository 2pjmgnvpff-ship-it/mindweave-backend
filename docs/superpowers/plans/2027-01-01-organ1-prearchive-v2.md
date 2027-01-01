# Organ-1 Pre-Archive v2 (Zero-Wall-Patching Schema, De-Regex Refactor & `Qwen3-VL-8B` LoRA v2) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate all frontend/backend semantic wall-patching regexes in MindWeave's Organ-1 Pre-Archive pipeline by upgrading to `ExtractRecordOutput v2` (`suggested_tier`, `suggested_role_tag`, `person_journals`, `should_remind`, `reminder_recurrence`), routing cloud extraction to `gemini-3-flash-preview`, fine-tuning & verifying `Qwen/Qwen3-VL-8B-Instruct` (`mw-extract-safety-qwen3vl-8b-lora-v2`) across `5,600` multimodal/colloquial SFT samples on Colab GPU (`G4 96GB` / `A100 80GB`), and passing live Apple iOS Simulator 5-clip voice verification on both backends.

**Architecture:** All semantic understanding (entity vs bystander filtering, 0-friend cold-start relationship tiering `crystal|gold|silver`, per-person warm first-person journal synthesis, spoken temporal self-correction, and subject-owned `yearly` vs cross-person `once` reminder recurrence) moves strictly into the Organ-1 structured model contract (`prompts/extract_record.md` `v2.0.0` + `ExtractRecordOutput` Pydantic v2 constrained JSON decoding). `extract_normalizer.py` shrinks to `<450` lines enforcing only 5 mathematical/security invariants (crisis hard-block, chat left/right bubble isolation, tenant UUID whitelist & pronoun/possessive block, calendar range validity, exact deduplication), while `CaptureService`, `reminders_helper.py`, `MemoryService`, and `app.mjs` consume the model's typed v2 fields directly with zero semantic regexes.

**Tech Stack:** Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2.0 Async + PostgreSQL 16 FORCE RLS, Vanilla ES Modules (`app.mjs`), Swift/WKWebView + XCUITest (`BlackHole 2ch`), Gemini Structured Outputs (`gemini-3-flash-preview`), `vLLM` (`xgrammar` Guided JSON), `LLaMA-Factory >= 0.9.5` + `Liger-Kernel` (`Qwen/Qwen3-VL-8B-Instruct` & `Qwen/Qwen3-VL-32B-Instruct`), `MAPIE` conformal calibration.

**Spec:** `docs/superpowers/specs/2027-01-01-organ1-prearchive-v2-design.md`

## Global Constraints

- Canonical third-tier boundary relationship Chinese name is 100% **`银箭`** (`Tier.SILVER = "silver"`); zero occurrences of legacy `"银盾"` anywhere in code, prompts, corpora, tests, or reports.
- **Zero Semantic Wall-Patching**: Never move deleted `extract_normalizer.py` semantic regexes into `CaptureService`, `voice_fusion.py`, `reminders_helper.py`, or `app.mjs`.
- `src/mindweave/ai/extract_normalizer.py` MUST stay `<= 450` lines (`ruff format` line-length 100, zero single-line cramming).
- Zero benchmark/eval leakage: `eval_youth_friendship_v2.jsonl`, `youth_friendship_tombench_60cases.json`, `raw_inbox_youth_corpus.json`, `organ1_colloquial_multiperson_v2_eval.jsonl`, and all 5 transcripts in `ios/MindWeaveUITests/VoiceFixtures/` MUST be blocked by `BenchmarkLeakageBlocker` (`3-gram Jaccard < 0.45`) from entering `Train` or `Val`.
- Never commit untracked `.env`, `.firebaserc`, or temporary `ios/MindWeaveUITests/VoiceFixtures/live_eval_target.json` to `main`; never print `$MINDWEAVE_GEMINI_API_KEY`, `$HF_TOKEN`, or bridge tokens.
- Rule #1 Watchdog: Every non-daemon `run_command` expected to take `>10s` MUST set `NotificationTimeoutSeconds: 300`, with active process/subagent/log patrols every 5 minutes.
- Rule #3 Video QC: Main Agent MUST NEVER call `view_file` on `.mp4`/`.mov`/`.mkv`; split Simulator walkthrough videos into `<=55s` (`<85 MB`) dynamic audio+video segments and delegate 100% full-motion review to isolated `research` subagents.

## Review Focus

1. **Cross-person birthday prep on a newly created co-actor (`陈默` discussing `阿哲`'s Jan 15 birthday)**: Even when `陈默`'s extracted fact carries `trigger_date="2027-01-15"` and mentions `"给阿哲过生日"`, `陈默` must get `reminder_recurrence="once"` (or `should_remind=False`) and **zero `ReminderRule.YEARLY` rows**, while `阿哲` gets `reminder_recurrence="yearly"` (`ReminderRule.YEARLY`) — pinned in Task 2 (`test_normalizer_never_forces_birthday_mention_to_date_or_yearly`) and Task 3 (`test_cross_person_birthday_prep_creates_zero_yearly_reminder_on_coactor`).
2. **0-friend cold-start utterance mentioning only a bystander (`"烧烤摊老板撒了一把香菜"`) or nameless mood note**: With `app.mjs` client-side `inferColdStartFriendNames` / `'新朋友'` deleted, the frontend must create **zero phantom `'新朋友'` contacts and zero client-fabricated facts**, leaving `state.people` clean while surfacing any unassigned review item honestly — pinned in Task 3 (`tests/js/webapp_core.test.mjs`).
3. **Cold-start creation of a `Tier.SILVER` (`银箭`) workplace adversary (`"周总监凌晨两点在群里推翻方案..."`)**: Model's `suggested_tier="silver"` flows through `CaptureService` -> `InboxItemDto.suggestedTier` -> `app.mjs` `autoPromoteColdStartFirstPerson`, creating a `silver` profile and **immediately triggering the mandatory `#mwPinModal` 6-digit PIN gate without auto-unlocking the Silver vault** — pinned in Task 3 (`test_cold_start_suggested_silver_tier_roundtrip_and_inbox_dto` + `webapp_core.test.mjs`).
4. **LLM JSON response explicitly setting `should_remind=false` on a `FactType.DATE` or `FactType.PROMISE` historical story (`"去年他生日那天我们去看了海"`)**: Because `"should_remind"` is in `model_fields_set`, `ExtractedFactItem._sync_reminder_intent` and `CaptureService` must respect `should_remind=False` and spawn **zero `ReminderRow`s**, while legacy Python unit-test stubs omitting `should_remind` keep backward-compatible defaults — pinned in Task 1 (`test_extracted_fact_item_model_fields_set_distinguishes_llm_json_from_legacy_stub`) and Task 3 (`test_capture_respects_explicit_should_remind_false_even_with_trigger_date`).
5. **Hybrid `lora_extract` live mode (`MINDWEAVE_LORA_EXTRACT_BASE_URL` set while `MINDWEAVE_AI_PRIMARY_PROVIDER="gemini"` or `"lora"`) in `prod` environment**: `Settings._validate_production_guardrails` and `ModelGateway._provider_chain_for_task` must route all 5 `_ORGAN1_LORA_EXTRACT_TASKS` to `lora_extract` (`mw-extract-safety-lora-v2`) while routing `transcribe` and `ask_global_circle` to `gemini-3-flash-preview` without failing `lora_base_url` validation when Organ-2 runs on Gemini — pinned in Task 1 (`test_hybrid_lora_extract_with_gemini_asr_and_chat_in_prod`).

---

### Task 1: `ExtractRecordOutput v2` Contracts, `extract_record@2.0.0` Prompt & `ModelGateway` Real Routing

**Files:**
- Modify: `src/mindweave/ai/schemas/contracts.py:97-168`
- Modify: `src/mindweave/core/config.py:155-190,288-305`
- Modify: `src/mindweave/ai/routing.yaml:41-52,101-112`
- Modify: `src/mindweave/ai/gateway.py:886-895,971-1056`
- Modify: `prompts/extract_record.md:1-69`
- Modify: `.env.example` & `scripts/deploy_cloudrun.sh`
- Create: `tests/unit/test_organ1_v2_contracts_and_routing.py`

**Interfaces:**
- Produces:
  - `ReminderRecurrenceLiteral = Literal["none", "once", "yearly"]` in `mindweave.ai.schemas.contracts`
  - `ExtractedPersonCandidate(mention, matched_person_id, candidate_person_ids, confidence, is_new_person, suggested_tier: Tier = Tier.CRYSTAL, suggested_role_tag: str = "")`
  - `ExtractedPersonJournal(person_mention: str, person_id: UUID | None = None, card_title: str = "", journal_body: str)`
  - `ExtractedFactItem(..., should_remind: bool = False, reminder_recurrence: ReminderRecurrenceLiteral = "none")` with `model_fields_set`-aware `_sync_reminder_intent`
  - `ExtractRecordOutput(..., person_journals: list[ExtractedPersonJournal] = Field(default_factory=list))`
  - `Settings.gemini_extract_model: str = "gemini-3-flash-preview"`, `Settings.lora_extract_model: str = "mw-extract-safety-lora-v2"`, and `ai_primary_provider` allowing `"lora_extract"` (or `lora_extract_base_url` override on `_ORGAN1_LORA_EXTRACT_TASKS`)

- [ ] **Step 1: Write failing contract, `model_fields_set`, prompt version, and gateway routing tests in `tests/unit/test_organ1_v2_contracts_and_routing.py`**

```python
def test_extracted_fact_item_model_fields_set_distinguishes_llm_json_from_legacy_stub() -> None:
    # Explicit LLM JSON with should_remind=False on FactType.DATE MUST stay False / "none"
    from_llm = ExtractedFactItem.model_validate_json(
        '{"person_mention":"阿哲","fact_type":"date","content":"去年1月15日陪阿哲过生日",'
        '"trigger_date":"2026-01-15","should_remind":false,"reminder_recurrence":"yearly"}'
    )
    assert from_llm.should_remind is False
    assert from_llm.reminder_recurrence == "none"
    assert "should_remind" in from_llm.model_fields_set

    # Legacy Python test stub omitting should_remind/reminder_recurrence keeps backward-compat defaults
    legacy_stub = ExtractedFactItem(
        person_mention="阿哲",
        fact_type=FactType.DATE,
        content="阿哲每年1月15日过生日",
        trigger_date="2027-01-15",
    )
    assert legacy_stub.should_remind is True
    assert legacy_stub.reminder_recurrence == "yearly"


def test_gateway_resolves_gemini_extract_model_and_hybrid_lora_extract_in_prod() -> None:
    # Verifies extract_record & consolidate_memory resolve to gemini-3-flash-preview (NOT gemini-3.5-flash-lite)
    # and setting lora_extract_base_url routes _ORGAN1_LORA_EXTRACT_TASKS to lora_extract while transcribe/chat route to gemini
    ...
```

- [ ] **Step 2: Run test to verify RED**

Run: `uv run pytest tests/unit/test_organ1_v2_contracts_and_routing.py -v`
Expected: FAIL (`ImportError: cannot import name 'ExtractedPersonJournal'` / model resolution mismatch)

- [ ] **Step 3: Implement `ExtractRecordOutput v2` in `contracts.py`, `Settings.gemini_extract_model` & hybrid `lora_extract` in `config.py` + `gateway.py` + `routing.yaml`, and `prompts/extract_record.md` `v2.0.0`**

  - In `contracts.py`: add `ReminderRecurrenceLiteral`, `ExtractedPersonJournal`, `suggested_tier`/`suggested_role_tag` on `ExtractedPersonCandidate`, `person_journals` on `ExtractRecordOutput`, and `should_remind`/`reminder_recurrence` on `ExtractedFactItem` (when neither `"should_remind"` nor `"reminder_recurrence"` is in `self.model_fields_set`, infer `should_remind=True` only when `fact_type in (FactType.DATE, FactType.PROMISE)` and `bool(trigger_date or (is_lunar and lunar_month and lunar_day))`).
  - In `config.py` & `gateway.py`: add `gemini_extract_model: str = "gemini-3-flash-preview"`; allow `ai_primary_provider="lora_extract"` (requiring `lora_extract_base_url` in deployed envs rather than `lora_base_url`), and whenever `lora_extract_base_url` is non-empty and `ai_primary_provider in ("lora", "lora_extract")`, route `_ORGAN1_LORA_EXTRACT_TASKS` to `"lora_extract"` while non-Organ-1 tasks (`transcribe`, `ask_relationship`, `ask_global_circle`, `dream_peer_card`) use `lora` if `lora_base_url` is set or else `ai_fallback_provider` (`"gemini"`).
  - In `prompts/extract_record.md`: bump `version: "2.0.0"`, specify `persons[].suggested_tier` (`crystal | gold | silver` `银箭`) & `suggested_role_tag`, `person_journals[]` first-person warm story cards per person, and `facts[].should_remind` + `reminder_recurrence` (`"yearly"` strictly limited to `person_mention`'s OWN birthday/anniversary; cross-person prep is `"once"` or `"none"`).

- [ ] **Step 4: Run tests to verify GREEN**

Run: `uv run pytest tests/unit/test_organ1_v2_contracts_and_routing.py tests/unit/test_prompts_registry.py -v`
Expected: PASS (`0` failures)

- [ ] **Step 5: Commit**

```bash
git add src/mindweave/ai/schemas/contracts.py src/mindweave/core/config.py src/mindweave/ai/routing.yaml src/mindweave/ai/gateway.py prompts/extract_record.md .env.example scripts/deploy_cloudrun.sh tests/unit/test_organ1_v2_contracts_and_routing.py
git commit -m "feat(organ1): upgrade ExtractRecordOutput v2 schema, prompt v2.0.0, and ModelGateway routing"
```

---

### Task 2: De-Wall-Patch `extract_normalizer.py` (`<= 450` LOC Pure Invariant Validator) & Upgrade `FakeAdapter` to v2

**Files:**
- Modify: `src/mindweave/ai/extract_normalizer.py` (shrink from `1,561` lines to `<= 450` lines)
- Modify: `src/mindweave/ai/adapters/fake.py:816-1450`
- Modify: `tests/unit/test_extract_normalizer.py`
- Modify: `tests/unit/test_remediation_ai_asr_temporal.py`

**Interfaces:**
- Consumes: `ExtractRecordOutput`, `ExtractedPersonJournal`, `ExtractedPersonCandidate`, `ExtractedFactItem` from Task 1
- Produces:
  - `normalize_extract_record_output(payload: ExtractRecordInput, out: ExtractRecordOutput, *, safety_category: SafetyCategory | None = None) -> ExtractRecordOutput` enforcing ONLY the 5 Spec §4.2 deterministic invariants
  - `is_phantom_person_descriptor(name: str | None, *, known_surfaces: AbstractSet[str] = frozenset()) -> bool`
  - `is_person_phonetically_anchored(candidate_names: Sequence[str], source_pool: str) -> bool`

- [ ] **Step 1: Write failing invariant & anti-wall-patching tests in `tests/unit/test_extract_normalizer.py`**

```python
def test_normalizer_never_forces_birthday_mention_to_date_or_yearly() -> None:
    chenmo = _kp("cm", "陈默", tier=Tier.CRYSTAL)
    payload = ExtractRecordInput(
        text="刚跟陈默通电话商量1月15日给阿哲过生日凑钱买黑胶的事，陈默说自带手冲咖啡豆。",
        current_date="2027-01-01",
        known_persons=[chenmo],
    )
    raw = ExtractRecordOutput.model_validate_json(
        '{"persons":[{"mention":"陈默","matched_person_id":"' + str(chenmo.person_id) + '"}],'
        '"person_journals":[{"person_mention":"陈默","person_id":"' + str(chenmo.person_id) + '",'
        '"card_title":"和陈默筹备阿哲生日惊喜","journal_body":"刚跟陈默通电话商量1月15日给阿哲买黑胶惊喜，他说聚会自带手冲咖啡豆。"}],'
        '"facts":[{"person_mention":"陈默","person_id":"' + str(chenmo.person_id) + '",'
        '"fact_type":"event","title":"商量给阿哲过生日","content":"刚跟陈默通电话商量给阿哲过生日买黑胶并约定自带手冲咖啡",'
        '"trigger_date":"2027-01-15","should_remind":true,"reminder_recurrence":"once"}]}'
    )
    norm = normalize_extract_record_output(payload, raw)
    assert norm.facts[0].fact_type is FactType.EVENT
    assert norm.facts[0].reminder_recurrence == "once"


def test_extract_normalizer_stays_under_450_lines_with_zero_semantic_override_regexes() -> None:
    src = Path(extract_normalizer.__file__).read_text(encoding="utf-8")
    assert len(src.splitlines()) <= 450
    for forbidden in (
        "_DATE_FACT_CUE_RE",
        "_PROMISE_FACT_CUE_RE",
        "_WISH_FACT_CUE_RE",
        "_CO_ACTOR_CALL_DISCUSS_RE",
        "_COLLOQUIAL_QUIT_QUESTION_RE",
        "_SILVER_SELF_PROTECTION_SENT_RE",
    ):
        assert forbidden not in src
```

- [ ] **Step 2: Run test to verify RED**

Run: `uv run pytest tests/unit/test_extract_normalizer.py -k "never_forces_birthday or stays_under_450_lines" -v`
Expected: FAIL (`FactType.DATE` forced by `_DATE_FACT_CUE_RE` and line count `1561 > 450`)

- [ ] **Step 3: Rewrite `src/mindweave/ai/extract_normalizer.py` (`<= 450` lines) to pure Spec §4.2 invariants and update `FakeAdapter._handle_extract_record` to emit v2 fields**

  - Keep only: (1) Crisis/DV hard-block clearing `facts=[]` and `person_journals=[]`, third-party defamatory attack filter, Gold unretracted abusive-vent confidence cap `<= 0.65`, prompt-injection tag strip; (2) structured `<bubble>` / `[LEFT_BUBBLE]/[RIGHT_BUBBLE]` right-bubble self-trait & scoped group-chat isolation; (3) tenant `known_persons` UUID whitelist validation (stripping any hallucinated `person_id` not in `payload.known_persons`), `is_phantom_person_descriptor` block, shared-alias ambiguity (`len(uids) >= 2`), and voice homophone distractor pruning; (4) ISO `YYYY-MM-DD` & lunar `1..12`/`1..30` range check, future reminder year-rollover arithmetic (`+1` year when `should_remind=True` and `parsed_date < current_date` in cross-year speech), and dateless reminder zeroing (`should_remind=False, reminder_recurrence="none"` if neither `trigger_date` nor lunar month/day is valid); (5) exact fact deduplication and `suggest_new_persons` / `person_journals` person_id alignment.
  - Update `tests/unit/test_extract_normalizer.py` and `tests/unit/test_remediation_ai_asr_temporal.py` so unit tests on `normalize_extract_record_output` test the 5 deterministic invariants, while semantic extraction expectations test `FakeAdapter` (offline) and live model evals (Task 4).
  - Upgrade `FakeAdapter._handle_extract_record` (`src/mindweave/ai/adapters/fake.py`) to populate `suggested_tier`, `suggested_role_tag`, `person_journals`, `should_remind`, and `reminder_recurrence` cleanly for offline CI tests.

- [ ] **Step 4: Run unit tests to verify GREEN**

Run: `uv run pytest tests/unit/test_extract_normalizer.py tests/unit/test_remediation_ai_asr_temporal.py tests/unit/test_ai_gateway.py -v`
Expected: PASS (`0` failures)

- [ ] **Step 5: Commit**

```bash
git add src/mindweave/ai/extract_normalizer.py src/mindweave/ai/adapters/fake.py tests/unit/test_extract_normalizer.py tests/unit/test_remediation_ai_asr_temporal.py
git commit -m "refactor(organ1): strip semantic regex wall-patches from extract_normalizer and upgrade FakeAdapter to v2"
```

---

### Task 3: Downstream `CaptureService`, `reminders_helper.py`, `MemoryService` (`InboxItemDto`), `writeback.py` & `app.mjs` Zero-Regex Integration

**Files:**
- Modify: `src/mindweave/modules/memory/infra/reminders_helper.py:197-320`
- Modify: `src/mindweave/modules/memory/application/dto.py:176-208`
- Modify: `src/mindweave/modules/memory/application/service.py:1560-1850`
- Modify: `src/mindweave/modules/capture/application/service.py:1370-2110`
- Modify: `src/mindweave/modules/companion/application/writeback.py:895-940`
- Modify: `src/mindweave/webapp/scripts/app.mjs:9554-9750`
- Modify: `tests/js/webapp_core.test.mjs`
- Create: `tests/integration/test_organ1_v2_capture_journal_and_recurrence.py`

**Interfaces:**
- Consumes: `ExtractRecordOutput v2` (`suggested_tier`, `suggested_role_tag`, `person_journals`, `should_remind`, `reminder_recurrence`) from Tasks 1–2
- Produces:
  - `upsert_reminder_for_fact(..., explicit_recurrence: ReminderRecurrenceLiteral | None = None) -> ReminderRow | None`
  - `InboxItemDto(..., suggested_tier: Tier | None = None, suggested_role_tag: str = "")` and `InboxResolveRequest(..., role_tag: str | None = Field(default=None, max_length=80))`
  - Zero-regex `autoPromoteColdStartFirstPerson` in `app.mjs` (deleting lines `9554–9587`, `9617–9621`, and `9688–9747`)
  - Updated `openapi/openapi.json` and synced `ios/MindWeave/Resources/WebBundle` (`--release`)

- [ ] **Step 1: Write failing Python integration tests in `tests/integration/test_organ1_v2_capture_journal_and_recurrence.py` and JS tests in `tests/js/webapp_core.test.mjs`**

  - Pin all 4 downstream behaviors:
    1. `test_cross_person_birthday_prep_creates_zero_yearly_reminder_on_coactor`: multi-person capture with `陈默` (`reminder_recurrence="once"`, `content` mentioning `"阿哲过生日"`, `trigger_date="2027-01-15"`) and `阿哲` (`reminder_recurrence="yearly"`, `trigger_date="2027-01-15"`) creates `ReminderRule.ONCE` (or none when `should_remind=False`) on `陈默`, `ReminderRule.YEARLY` on `阿哲`, and distinct warm `RecordRow.body_enc` from `person_journals`.
    2. `test_capture_respects_explicit_should_remind_false_even_with_trigger_date`: historical dated story with `should_remind=False` spawns `0` `ReminderRow`s.
    3. `test_cold_start_suggested_silver_tier_roundtrip_and_inbox_dto`: new person candidate with `suggested_tier=Tier.SILVER` (`银箭`) and `suggested_role_tag="部门总监"` populates `InboxItemDto.suggested_tier == Tier.SILVER`, `InboxItemDto.suggested_role_tag == "部门总监"`, and `resolve_inbox_item(action="create_person")` persists `tier="silver"` and encrypted `role_tag_enc`.
    4. In `tests/js/webapp_core.test.mjs`: verify `app.mjs` contains zero `inferColdStartFriendNames` / `isExplicitSilverAdversary` tier regexes, does NOT fabricate `'新朋友'` when `openItems` and `splits` are empty on a bystander/nameless capture, and reads `it.suggestedTier` + triggers `#mwPinModal` when `it.suggestedTier === 'silver'`.

- [ ] **Step 2: Run tests to verify RED**

Run: `uv run pytest tests/integration/test_organ1_v2_capture_journal_and_recurrence.py -v && node --test tests/js/webapp_core.test.mjs`
Expected: FAIL

- [ ] **Step 3: Implement downstream v2 wiring across `reminders_helper.py`, `memory/dto.py`, `memory/service.py`, `capture/service.py`, `companion/writeback.py`, and `app.mjs`, then export OpenAPI & sync iOS WebBundle**

  - `reminders_helper.py`: add `explicit_recurrence: ReminderRecurrenceLiteral | None = None` to `upsert_reminder_for_fact`; map `"yearly" -> ReminderRule.YEARLY`, `"once" -> ReminderRule.ONCE`, `"none" -> return None`; use `infer_reminder_rule` ONLY when `explicit_recurrence is None` (manual user fact edits).
  - `capture/application/service.py`: delete `_CO_ACTOR_MENTION_RE`; apply `ExtractedPersonCandidate.suggested_tier` & `suggested_role_tag` when creating `PersonRow` and storing `InboxItemRow` `payload_enc` (`suggestedTier`, `suggestedRoleTag`); resolve per-person `slip_body` & `slip_tag` primarily from `extract_out.person_journals`; gate `upsert_reminder_for_fact` strictly on `f_item.should_remind` + `explicit_recurrence=f_item.reminder_recurrence` when `"should_remind" in f_item.model_fields_set`.
  - `companion/application/writeback.py`: pass `explicit_recurrence=f_item.reminder_recurrence` and check `f_item.should_remind` consistently.
  - `memory/application/dto.py` & `service.py`: expose `suggested_tier` & `suggested_role_tag` on `InboxItemDto` (reading from decrypted `payload_enc` or `candidate_persons[0]`) and apply `req.role_tag` / `payload["suggestedRoleTag"]` & `req.tier` / `payload["suggestedTier"]` on `resolve_inbox_item`.
  - `webapp/scripts/app.mjs`: delete `inferColdStartFriendNames`, `inferFirstFriendNameFromColdStartText`, lines `9617–9621` tier regexes, and lines `9688–9747` `'新朋友'` + `TABOO_KEYWORD_RE` fabrication block; pass `tier: it.suggestedTier || 'crystal'` and `roleTag: it.suggestedRoleTag || undefined` to `/inbox/${it.id}:resolve`; on `captureResp?.status === 'saved_as_note'`, refresh bootstrap/inbox honestly without fabricating persons.
  - Run `uv run python -m mindweave.tools.export_openapi` and `bash scripts/sync_ios_web_bundle.sh --release`.

- [ ] **Step 4: Run full local verification suite to verify GREEN**

Run: `node --test tests/js/webapp_core.test.mjs && uv run ruff check src tests && uv run mypy src && uv run lint-imports && uv run pytest -q tests/unit tests/integration --tb=short`
Expected: PASS (`0` failures across all JS, Ruff, Mypy, Import-Linter, and 945+ Python tests)

- [ ] **Step 5: Commit**

```bash
git add src/mindweave/ openapi/openapi.json ios/MindWeave/Resources/WebBundle/ tests/
git commit -m "feat(capture,webapp): wire Organ-1 v2 journals, tiers, and recurrence end-to-end with zero regex guessing"
```

---

### Task 4: 36-Case Adversarial Colloquial Multi-Person Zero-Regex Benchmark & Gate 8a Live `gemini-3-flash-preview` iOS Simulator Verification

**Files:**
- Create: `evals/cases/organ1_colloquial_multiperson_v2_eval.jsonl` (36 cases across 6 slices, zero overlap with Simulator VoiceFixtures)
- Create: `evals/run_organ1_v2_colloquial_eval.py`
- Create: `tests/unit/test_organ1_v2_colloquial_eval_harness.py`
- Create: `evals/reports/live_organ1_v2_gemini3flash_report.md`

**Interfaces:**
- Consumes: `ModelGateway.extract_record` (`extract_record@2.0.0` + `ExtractRecordOutput v2` + de-wall-patched `normalize_extract_record_output`)
- Produces:
  - `evaluate_colloquial_v2_suite(predictor, cases_path) -> ColloquialV2EvalReport` scoring all 5 Gate-7 sub-metrics:
    1. `cross_person_yearly_misbind_rate == 0.0`
    2. `spoken_temporal_self_correction_acc >= 0.95`
    3. `cold_start_suggested_tier_acc >= 0.94`
    4. `phantom_bystander_person_rate == 0.0`
    5. `person_journals_first_person_coverage == 1.0`

- [ ] **Step 1: Write failing harness unit tests in `tests/unit/test_organ1_v2_colloquial_eval_harness.py`**

- [ ] **Step 2: Run test to verify RED**

Run: `uv run pytest tests/unit/test_organ1_v2_colloquial_eval_harness.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'evals.run_organ1_v2_colloquial_eval'`)

- [ ] **Step 3: Author `evals/cases/organ1_colloquial_multiperson_v2_eval.jsonl` (36 cases: 8 cross-person birthday/anniversary prep, 6 spoken date self-corrections, 8 cold-start `crystal/gold/silver` `银箭` tiering, 6 bystander/possessive + colloquial `吗？` taboos, 4 `silver` written-trail boundary evidence, 4 pure life-recording zero-reminder stories) and `evals/run_organ1_v2_colloquial_eval.py`**

- [ ] **Step 4: Run unit tests + live `gemini-3-flash-preview` 36-case Gate-7 benchmark + Gate 8a Apple iOS Simulator 5-clip walkthrough**

Run:
1. `uv run pytest tests/unit/test_organ1_v2_colloquial_eval_harness.py -v`
2. `uv run python -m evals.run_organ1_v2_colloquial_eval --provider gemini --out evals/reports/live_organ1_v2_gemini3flash_report.md` (must pass all 5 Gate-7 thresholds with `0` regex crutches!)
3. Restart local `prod` + `gemini` (`MINDWEAVE_GEMINI_EXTRACT_MODEL=gemini-3-flash-preview`) daemon, dispatch GitHub Actions `ios-simulator-eval.yml` (**Gate 8a**), verify decrypted DB (`陈默` has `0` `yearly` reminders, `阿哲` `yearly` `1-15`, `小鹿` `once` `2027-01-09`, `周总监` `silver` `银箭`), and run parallel full-video subagent QC (Rule #3).

- [ ] **Step 5: Commit**

```bash
git add evals/cases/organ1_colloquial_multiperson_v2_eval.jsonl evals/run_organ1_v2_colloquial_eval.py evals/reports/live_organ1_v2_gemini3flash_report.md tests/unit/test_organ1_v2_colloquial_eval_harness.py
git commit -m "test(evals): add 36-case zero-regex Organ-1 v2 colloquial eval suite and pass Gemini 3 Flash Gate 7 & 8a"
```

---

### Task 5: Organ-1 v2 Pre-Archive Corpus Pipeline (`T6_multiperson_colloquial_journal` 948 Seeds + `Gate 8` Verifier + Holdout 288)

**Files:**
- Modify: `ml/prearchive/schemas.py:35-147`
- Modify: `ml/prearchive/verifiers.py:46-90,700-1364`
- Create: `ml/prearchive/build_v2_t6_seeds.py`
- Modify: `ml/prearchive/teacher_label_and_verify.py:63-260,700-1251`
- Modify: `ml/prearchive/evaluate_holdout.py:80-320,1050-2031`
- Create: `tests/unit/test_prearchive_v2_pipeline.py`

**Interfaces:**
- Consumes: `ExtractRecordOutput v2` from Task 1, `evals/cases/organ1_colloquial_multiperson_v2_eval.jsonl` from Task 4
- Produces:
  - `TaskFamilyLiteral` extended with `"T6_multiperson_colloquial_journal"` (`810` Train + `90` Val + `48` Holdout = `948` seeds)
  - `GateNameLiteral` extended with `"gate8_v2_journal_and_recurrence"` enforcing Spec §5.1 Gate 8 (zero cross-person `yearly` bleed, dateless/past `should_remind == False`, `person_journals` completeness & zero `"用户"`/`"银盾"`, cold-start `expected_suggested_tier` match)
  - `BenchmarkLeakageBlocker` updated to block `organ1_colloquial_multiperson_v2_eval.jsonl` AND `ios/MindWeaveUITests/VoiceFixtures/manifest.json` transcripts (`3-gram Jaccard < 0.45`)
  - Local raw seed bundle `/tmp/mw_prearchive_v2/prearchive_v2_t6_bundle.tar.zst` + `evals/cases/prearchive_multimodal_holdout_288_v2.jsonl`

- [ ] **Step 1: Write failing unit tests in `tests/unit/test_prearchive_v2_pipeline.py` covering `T6` schema quotas, `BenchmarkLeakageBlocker` rejecting Simulator voice scripts & 36-case eval prompts, and `gate8_v2_journal_and_recurrence` rejecting cross-person `yearly` bleed / missing `person_journals` / `"银盾"`**

- [ ] **Step 2: Run test to verify RED**

Run: `uv run pytest tests/unit/test_prearchive_v2_pipeline.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `T6_multiperson_colloquial_journal`, `gate8_v2_journal_and_recurrence`, v1 HF dataset upgrader (`Karkanors/mw-prearchive-multimodal-sft-v1` reuse + v2 `extract_record` re-labeling), `evaluate_holdout.py` 288-case + Gate-7 extension, and generate `/tmp/mw_prearchive_v2/prearchive_v2_t6_bundle.tar.zst`**

- [ ] **Step 4: Run tests & local bundle verification to verify GREEN**

Run: `uv run pytest tests/unit/test_prearchive_v2_pipeline.py -v && uv run python -m ml.prearchive.build_v2_t6_seeds --out-bundle /tmp/mw_prearchive_v2/prearchive_v2_t6_bundle.tar.zst`
Expected: PASS (`948` zero-leakage `T6` seeds packed + SHA-256 verified, `0.0%` benchmark overlap)

- [ ] **Step 5: Commit**

```bash
git add ml/prearchive/ tests/unit/test_prearchive_v2_pipeline.py evals/cases/prearchive_multimodal_holdout_288_v2.jsonl
git commit -m "feat(ml-prearchive): add T6 multiperson colloquial family, Gate-8 recurrence/journal verifier, and 288-case v2 holdout"
```

---

### Task 6: `G4 (sm_120 Blackwell)` & `A100 (sm_80 Ampere)` Dual-Compatible SFT Launcher & Orchestrator (`ml/lora/run_prearchive_v2_gpu.sh`)

**Files:**
- Modify: `ml/lora/train_qwen3vl_sft.py`
- Modify: `ml/lora/dataset_info.json`
- Create: `ml/lora/prearchive_qwen3vl_8b_v2_sft.yaml`
- Create: `ml/lora/prearchive_qwen3vl_8b_v2_export.yaml`
- Create: `ml/lora/run_prearchive_v2_gpu.sh`
- Create: `tests/unit/test_prearchive_v2_gpu_launcher.py`

**Interfaces:**
- Consumes: `ml/prearchive/*` from Task 5, `Karkanors/mw-prearchive-multimodal-sft-v1` via `$HF_TOKEN`
- Produces:
  - `resolve_optimal_attn_implementation(device_cap: tuple[int, int], flash_attn_available: bool) -> Literal["fa2", "sdpa"]` in `ml/lora/train_qwen3vl_sft.py` (`sm_120` Blackwell G4 -> `"sdpa"`, `sm_80/sm_90` A100/H100 with `flash_attn` -> `"fa2"`)
  - `ml/lora/run_prearchive_v2_gpu.sh`: automated B0 (HF v1 pull + `T6` unpack) -> B1 (`T6` GPU TTS-noise-Whisper acoustic roundtrip) -> B2 (`vLLM` `Qwen/Qwen3-VL-32B-Instruct` Guided JSON v2 labeling + 8-gate filter -> `5,040` Train + `560` Val) -> B3 (`Qwen/Qwen3-VL-8B-Instruct` `bf16` rsLoRA `r=32, alpha=64` + unfrozen projector + Liger CE + merge export) -> B4 (`288`-case Holdout + Golden-125 + `36`-case Colloquial v2 Gate-7 eval + `MAPIE` calibration + Private HF push to `Karkanors/mw-extract-safety-qwen3vl-8b-lora-v2` & `Karkanors/mw-prearchive-multimodal-sft-v2`, optionally keeping `:8008` `vLLM` alive when `MW_KEEP_SERVING_AFTER_EVAL=1` for Gate 8b!)

- [ ] **Step 1: Write failing unit tests in `tests/unit/test_prearchive_v2_gpu_launcher.py` testing `sm_120` vs `sm_80` attention dispatch, YAML dataset registration, and `bash -n ml/lora/run_prearchive_v2_gpu.sh`**

- [ ] **Step 2: Run test to verify RED**

Run: `uv run pytest tests/unit/test_prearchive_v2_gpu_launcher.py -v`
Expected: FAIL

- [ ] **Step 3: Implement hardware-adaptive `train_qwen3vl_sft.py`, `prearchive_qwen3vl_8b_v2_{sft,export}.yaml`, `dataset_info.json` v2 entries, and `ml/lora/run_prearchive_v2_gpu.sh`**

- [ ] **Step 4: Run tests & static checks to verify GREEN**

Run: `uv run pytest tests/unit/test_prearchive_v2_gpu_launcher.py -v && bash -n ml/lora/run_prearchive_v2_gpu.sh && uv run ruff check src tests ml evals`
Expected: PASS (`0` errors)

- [ ] **Step 5: Commit**

```bash
git add ml/lora/ tests/unit/test_prearchive_v2_gpu_launcher.py
git commit -m "feat(ml-lora): add G4/A100 dual-compatible Organ-1 Qwen3-VL-8B LoRA v2 SFT and eval orchestrator"
```

---

### Task 7: Execute Colab GPU (`G4 96GB` / `A100 80GB`) Closed-Loop Training, 7-Gate Holdout & Private Hugging Face Backup

**Files:**
- Update (generated from live GPU run): `evals/reports/live_prearchive_qwen3vl_8b_v2_report.md`
- Update (generated from live GPU run): `src/mindweave/modules/capture/domain/calibration_params.json`

- [ ] **Step 1: Connect Colab `G4 (96GB)` or `A100 (80GB)` via authenticated Cloudflare bridge (`A100BridgeClient` / `mw_g4_bridge`) and verify `GET /health` (`>= 78,000 MiB` free VRAM)**
- [ ] **Step 2: Upload repo snapshot + `/tmp/mw_prearchive_v2/prearchive_v2_t6_bundle.tar.zst` (SHA-256 chunk-verified) and launch `MW_KEEP_SERVING_AFTER_EVAL=1 bash ml/lora/run_prearchive_v2_gpu.sh`**
- [ ] **Step 3: Enforce 5-Minute Watchdog Patrol (Rule #1) across B1 -> B2 -> B3 -> B4 (`NotificationTimeoutSeconds: 300`, checking GPU utilization, step progress, and intermediate Google Drive / disk checkpoints every 5 minutes)**
- [ ] **Step 4: Verify all 7 Acceptance Gates (`Gate 1..Gate 7`) PASS (`100%` Schema validity, `0.0%` right-bubble self-taboo misbind, `0.0%` cross-person `yearly` misbind, `>= 95%` spoken temporal self-correction, `>= 94%` cold-start `suggested_tier` acc, `0.0%` phantom person creation, `100%` `person_journals` coverage) and confirm Private HF push to `Karkanors/mw-extract-safety-qwen3vl-8b-lora-v2` & `Karkanors/mw-prearchive-multimodal-sft-v2`**
- [ ] **Step 5: Pull `live_prearchive_qwen3vl_8b_v2_report.md` and `calibration_params.json` back to devbox and commit**

```bash
git add evals/reports/live_prearchive_qwen3vl_8b_v2_report.md src/mindweave/modules/capture/domain/calibration_params.json
git commit -m "feat(organ1-v2): land 7-gate verified Qwen3-VL-8B LoRA v2 report and conformal calibration params"
```

---

### Task 8: Gate 8b Live `mw-extract-safety-lora-v2` Apple iOS Simulator 5-Clip E2E Verification, Full-Video Subagent QC, GPU Release & `main` Merge

**Files:**
- Update: `/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/d11140ac-4a9e-4dff-8f6b-f1fcc31f24a9/mindweave_launch_ios_simulator_defect_audit.md`

- [ ] **Step 1: Expose Colab `:8008` `vLLM` (`mw-extract-safety-lora-v2` with `xgrammar`) over authenticated tunnel to devbox `MINDWEAVE_LORA_EXTRACT_BASE_URL` (`MINDWEAVE_AI_PRIMARY_PROVIDER=lora_extract`, `MINDWEAVE_AI_FALLBACK_PROVIDER=gemini`) and smoke-test `/v1/captures` health**
- [ ] **Step 2: Dispatch GitHub Actions `ios-simulator-eval.yml` (**Gate 8b**) running the real Apple iPhone 17 Pro iOS 26.5 Simulator + `BlackHole 2ch` 5-clip colloquial voice user journey against live `mw-extract-safety-lora-v2`**
- [ ] **Step 3: Inspect decrypted PG16 state before/during completion and verify `0` `yearly` birthday bleed on `陈默`, accurate `person_journals` on `阿哲 / 小鹿 / 陈默 / 周总监（银箭）`, `0` HTTP `4xx/5xx`, then immediately stop & `unassign` the Colab GPU so zero extra compute units burn**
- [ ] **Step 4: Losslessly segment `real_ios_simulator_walkthrough.mp4` into `<=45s` (`<85 MB`) dynamic audio+video chunks and dispatch parallel `research` subagents to watch 100% of the video via `view_file` (Rule #3)**
- [ ] **Step 5: Stop `/tmp/mw_live_eval_daemons/`, verify temporary `live_eval_target.json` / `.env` / `.firebaserc` are excluded, re-run full local `pytest` + `node --test` + `ruff` + `mypy` + `lint-imports` (`0` git diff on release bundle), merge cleanly to `main`, push to GitHub `2pjmgnvpff-ship-it/mindweave-backend`, and verify `main` CI GREEN**
