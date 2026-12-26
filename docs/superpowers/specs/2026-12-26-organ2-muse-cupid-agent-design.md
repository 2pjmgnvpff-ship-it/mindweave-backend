# MindWeave Organ-2 ("丘比特 Cupid") `Muse`-Architecture Relationship Agent & `Muse-Glimmer-1.5-30B` Post-Training Design Spec

- **Date**: 2026-12-26
- **Status**: Builder-Checked & User Option-B Resolved (Awaiting Final Spec Sign-Off)
- **Repository**: `2pjmgnvpff-ship-it/mindweave-backend` (base commit `42a8c7c` on `main`)
- **Service Role**: Organ-2 Cupid Relationship Agent (`:8009`, `mw-cupid-dpo-lora`, tasks `ask_relationship`, `ask_global_circle`, `dream_peer_card`)
- **Target Training & Eval Hardware**: `1x Google Colab G4` (`NVIDIA RTX PRO 6000 Blackwell Server Edition`, `96 GB GDDR7 ECC`, `~504 TFLOPS` dense `BF16`, `1.79 TB/s`, native hardware `NVFP4`)
- **Target Production/Test Inference Hardware (User-Confirmed Option B)**: Dual-format delivery supporting **both** `>= 80 GB` GPUs (`G4 96GB` / `A100 80GB` via lossless `~1 GB` `BF16` PEFT LoRA adapter) **and** `24 GB+` GPUs (`L4 24GB` / `A100 40GB` via post-merge `~16.8–17.4 GB` 4-bit `W4A16` quantized whole-model checkpoint on Private Hugging Face)

---

## 1. Intent & Why

Earlier iterations of MindWeave Organ-2 treated "丘比特 (Cupid)" as a passive single-turn structured-output chat model (`Prompt + pre-stuffed 4-bucket Markdown -> 1 JSON reply`). While fast, a passive 1-shot chat/writing model fails to deliver what makes **Meta `Muse` (`Muse Glimmer 1.5`)** feel genuinely alive as a personal relationship & life-memory agent:

1. **Active Multi-Step Memory Agency vs. Passive Context Stuffing**: When a user casually mentions a friend, nickname, shared inside joke, or friend group (*"周末阿泽和乐队那帮人又约排练，但我有点不想去"*), a passive model only sees whatever top-K snippets a static pre-turn heuristic happened to stuff into the prompt. A `Muse`-class agent pauses in its private reasoning channel (`to=self`), emits a brief warm micro-status (`to=commentary`), actively invokes local memory/relationship tools (`people.get_page`, `circles.get_page`, `memory.search`, `memory.trace_provenance`), cross-checks first-hand episodes, and only then speaks (`to=user`).
2. **Living People & Friend-Circle Pages (`PersonPage` & `CirclePage`)**: Young users rarely experience social life as isolated 1-on-1 CRM tickets; their memories revolve around **living relationships and friend circles** (dorm roommates, band/hobby crews, grad-school labs, travel squads). Organ-2 needs continuously maintained, DEK-encrypted living pages for both individuals and circles — prioritizing **recording real life, shared stories, and unspoken dynamics** rather than nagging about dietary taboos or to-do memos.
3. **Keeping `Muse-Glimmer-1.5-30B`'s 4-Channel `ATEM` Agent Skeleton While Surgically Replacing Its Stiff Coding Voice**: Official `meta-models/Muse-Glimmer-1.5-30B` (`Apache-2.0`, `29.6B` total / `27.8B` text + `1.8B` frozen `ViT-G/14`) natively speaks the 4-channel `ATEM` agent protocol (`to=self`, `to=commentary`, `<atem:function_calls>`, `to=user`) with adaptive reasoning budgets (`none`/`low`/`medium`/`high`) and `DFlash-2` 15-token block-diffusion speculative decoding (`~2.5–3.1x` speedup). However, out of the box it sounds like an English-centric corporate coding assistant (`bulleted action plans`, `"Here are 3 steps..."`, stiff translationese) and under-triggers memory lookups on casual Chinese social mentions. On a `96 GB Blackwell G4`, we can directly post-train `Muse-Glimmer-1.5-30B` via **Stage-1 Multi-Step `ATEM` Chinese Soul SFT + Stage-2 Self-Play De-Coding & Tool-Discipline `DPO+RPO`** (scored by `ChengyuDu0123/HER-RM-32B`, `Apache-2.0`) to preserve 100% of its `ATEM` agentic muscle while giving it the relaxed, perceptive Chinese close-friend soul of Cupid.
4. **Fixing Meta `Muse`'s Three Documented Privacy & Security Flaws**:
   - **Plaintext Cloud Dossier Risk -> Per-User DEK (`AES-256-GCM`) + PostgreSQL RLS**: Every `PersonPage`, `CirclePage`, `SoulPrefs`, and `ProactiveSpark` is envelope-encrypted with the user's DEK + strict `(user_id, table, column, row_id)` AAD and full user inspect/edit transparency.
   - **Prompt-Flattery `Sentinel` Bypass -> External Deterministic Python Taint & Approval Gate**: Cross-tier (`GOLD`/`SILVER`) taint tracking and action-card approval checks run in deterministic Python outside the LLM, making social-engineering or indirect prompt injection mathematically unable to leak `SILVER` private confessions or auto-execute actions.
   - **Fake `"Forget"` Compaction Leak -> True Cryptographic Forget**: Deleting or forgetting a memory tombstones the underlying `FactRow`/`RecordRow` AND synchronously scrubs and rebuilds `ChatThreadRow.rolling_summary_enc`, `PersonPage`, `CirclePage`, and `ProactiveSparkRow` strictly from surviving first-hand records so forgotten secrets never resurface from stale summaries.

---

## 2. Goals, Non-Goals & Anti-Goals

### 2.1 Goals
1. **Layer 1 — MindWeave `Muse` 5-Organ Agent Runtime**:
   - Bounded multi-step `ATEM` / tool-calling loop (`<= 3` tool rounds, `<= 4` calls/round, `< 15 ms` per local in-RAM DEK-decrypted tool call) across 5 typed namespaces: `memory.search`, `memory.trace_provenance`, `people.get_page`, `circles.get_page`, and `actions.propose_card`.
   - Live SSE `commentary` micro-status streaming (`to=commentary`) and `action_card` proposals while preserving 100% backward compatibility with all existing REST & SSE endpoints (`delta`, `citation`, `whisper`, `perspective`, `suggestion`, `crisis`, `done`).
   - DEK-encrypted **`PersonPage`** (on `persons`), **`CirclePage`** (new RLS table `social_circles`), self-evolving **`SoulPrefs`** (on `user_preferences`), **`ProactiveSpark`** low-interruption relationship sparks (new RLS table `proactive_sparks`), **External Deterministic `Sentinel` Taint Gate**, and **True Cryptographic Forget** (`POST /companion/forget` + hooks on record/fact deletion).
2. **Layer 2 — `meta-models/Muse-Glimmer-1.5-30B` Post-Training on `1x Colab G4 (96 GB Blackwell)`**:
   - Custom `cupid_glimmer.jinja` chat template stripping Meta corporate identity, removing KV-cache-busting dynamic `strftime_now` header dates, and defaulting 1v1 social turns to `low (8)` / `medium (32)` reasoning tokens (`high (256)` reserved for multi-circle planning & `SILVER` forensics).
   - Zero-GPU-waste Phase A local synthesis & 8-gate deterministic verification (`cupid_muse_raw_bundle.tar.zst`), followed by **`~3.1 – 3.6 hours`** end-to-end Phase B execution on `1x Colab G4` (`HER-32B` grounded `chosen` authoring + `NVFP4 + DFlash-2` batched self-play `rejected` harvesting -> `HER-RM-32B` generative rubric preference scoring -> 4,096-packed `BF16` `rsLoRA` Stage-1 `ATEM` SFT with chunked `202,048`-vocab Cross-Entropy -> Precomputed-Ref Stage-2 `DPO+RPO` -> 7-Gate Live Agentic Holdout Evaluation -> Dual-Format Delivery of lossless `BF16` LoRA + `24 GB L4`-ready `~17 GB` `W4A16` 4-bit merged whole model -> Triple Off-Colab Backups -> clean `G4` unassign).

### 2.2 Non-Goals
- **External Autonomous Messaging**: Cupid NEVER sends WeChat/SMS/emails or modifies external calendars directly; `actions.propose_card` only emits in-app user-approved cards (`draft_reply`, `hangout_plan`, `memory_edit`).
- **Replacing Organ-1 (`:8008`)**: Multimodal capture ingestion, screenshot OCR, ASR entity extraction, and `MAPIE` conformal inbox gating remain owned by Organ-1 (`mw-extract-safety-lora`, `Qwen3-VL-8B-Instruct`, already merged on `main` at `42a8c7c`).
- **Training the `1.8B` Vision Tower of `Muse-Glimmer-1.5-30B`**: `muse_glimmer_vision` (`ViT-G/14`) remains 100% frozen during Organ-2 LoRA training so all parameter capacity and VRAM focus on the 52-layer `muse_glimmer_text` agentic & conversational backbone.

### 2.3 Anti-Goals (Failure Even If Technically Functional)
1. **Coding-Agent Stiffness or Corporate AI Slop**: Bullet-point lectures (`"1. 首先… 2. 其次…"`), code-review phrasing, therapist jargon (`"原生家庭"`, `"课题分离"`, `"NPD"`, `"有效沟通"`), or sycophantic openers (`"我非常理解你的感受"`).
2. **Memo / Taboo Nagging Obsession**: Treating dietary restrictions or trivial reminders as the centerpiece of human friendship. Life-recording, shared experiences, and emotional subtext are primary; practical taboos/memos surface ONLY when contextually relevant (e.g., planning a meal or gift) and must stay `<= 3%` false-nag rate on non-dining life chats.
3. **Guessed Relationships or Hallucinated Citations**: Violating **`unnamed over guessed`** (inventing a bond or history when records are sparse instead of honestly setting `has_unrecorded_gap=True` or asking naturally) or citing any `[rec_<uuid>]` not returned in the turn's verified scope catalog.
4. **License or Wheel-Budget Contamination**: Zero `GPL`/`AGPL`/`LGPL`/`CC-BY-NC` code, weights, or datasets (explicitly excluding `nano-muse/nanoMuse` `GPL-3.0`, `mmprotest/*` non-commercial weights, `honcho`/`SillyTavern` `AGPL-3.0`, `unsloth-zoo` `LGPL-3.0`, `HaluMem`/`LoCoMo`/`SmileChat` `CC-BY-NC`). Production backend wheel additions MUST remain `< 15 MB` (all training/vLLM dependencies live strictly in remote `G4` scripts / `ml/lora/`).

---

## 3. Hard Architectural & Governance Constraints

1. **Invariants I1–I12 & Hexagonal Purity**:
   - `.importlinter` (`3/3` contracts) and `tests/architecture/test_architecture_invariants.py` MUST pass with zero exceptions: `mindweave.modules.*.domain` imports zero `fastapi`, `sqlalchemy`, `httpx`, `asyncpg`, `google`, or `mindweave.core.orm`.
   - Every new user-scoped table (`social_circles`, `proactive_sparks`) MUST be added to `RLS_PROTECTED_TABLES` (`19 -> 21`), protected by `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` + `tenant_isolation` policy (`app.user_id`), granted DML to `mindweave_app` and `mindweave_system`, registered in `data_rights_registry`, and covered by Data Rights export & deletion/crypto-shred.
   - Zero persistent plaintext vectors (`pgvector`/ external vector DBs remain strictly forbidden per `ADR-012`); all search runs in-RAM per request via `EphemeralHybridRetriever` (`rjieba` + `ahocorasick-rs` + `BM25+`) over DEK-decrypted slices destroyed on turn exit.
   - Zero open `asyncpg` DB transactions held across upstream LLM HTTP/SSE awaits or yields.
2. **Tier & Crisis Invariants**:
   - Pre-LLM crisis & violence-victim short-circuit (`Invariant I5`) executes BEFORE any Organ-2 agent loop or LLM call.
   - `GOLD` (intimate/cherished bonds: gentle multi-perspective reflection allowed, venting quarantine respected), `SILVER` (high-friction/defensive relationships: 100% loyal ally stance, zero forced empathy for the other party, objective timeline & boundary protection), `BRONZE` (light acquaintances: concise social etiquette).

---

## 4. Approaches Considered & Selected Decision

| Dimension | **Route 1 (SELECTED & USER-CONFIRMED): `Muse` 5-Organ Runtime + Direct Post-Training of `meta-models/Muse-Glimmer-1.5-30B` on `Colab G4`** | Route 2 (Fallback Seam Only): `Muse` 5-Organ Runtime + `Qwen/Qwen3.8-27B` Tool-Call Fine-Tune | Route 3 (Rejected): Keep 1-Shot Prompt Stuffing + Style-Only LoRA |
| --- | --- | --- | --- |
| **Base Weights & License** | `meta-models/Muse-Glimmer-1.5-30B` (`Apache-2.0`, ungated HF) | `Qwen/Qwen3.8-27B` (`Apache-2.0`) | `Qwen/Qwen3-32B` (`Apache-2.0`) |
| **Native Multi-Channel Agent Protocol** | **Native 4-channel `ATEM`** (`to=self`, `to=commentary`, `<atem:function_calls>`, `to=user`) + 4-tier reasoning token control (`0/8/32/256`) + `DFlash-2` `2.5–3.1x` block-diffusion drafter | Standard `<think>` + single-channel `<tool_call>` JSON; no native `to=commentary` channel or `DFlash-2` drafter | None (passive 1-shot writer; fails user's core requirement) |
| **Chinese Emotional Naturalness** | Needs targeted surgical de-coding SFT + `HER-RM-32B`-judged Self-Play `DPO+RPO` against raw Glimmer's stiff outputs | Strong baseline Chinese prose, weaker native multi-channel agent loop | Strong prose, zero agentic memory behavior |
| **`96 GB Blackwell G4` Fit** | **`59.6 GB` in full `BF16`** -> fits `BF16` `rsLoRA` (`~78 GB` peak with chunked 202K-vocab CE) + native hardware `NVFP4` inference (`~17 GB`) | Fits `BF16` LoRA (`~74 GB` peak), no official Meta `DFlash-2` drafter | Rejected |

**Why Route 1 Wins (with Protocol-Normalized Adapter Resilience)**:
The user explicitly confirmed Route 1 because MindWeave's differentiator is genuine `Muse`-grade agentic relationship intelligence, and `Colab G4` (`96 GB GDDR7 Blackwell`) has enough VRAM and `BF16`/`NVFP4` compute to post-train `Muse-Glimmer-1.5-30B` directly without 4-bit QLoRA quantization noise on the base weights. At the same time, we design `AtemProtocolCodec` in `mindweave/modules/companion/domain/atem_protocol.py` to normalize **both** native `ATEM` wire frames and standard OpenAI `tool_calls` into the exact same `AgentTurnEvent` stream — ensuring `FakeAdapter` unit tests, `Gemini`/`Qwen` fallback providers, and `:8009` `Muse-Glimmer-1.5-30B` share one clean execution engine.

---

## 5. Layer 1 Architecture — MindWeave `Muse` 5-Organ Agent Runtime

```
User Chat / Global Query
   │
   ▼
[Pre-Turn Gate] Idempotency (I11) -> Quota -> Session/Late-Night Check -> Independent Crisis Gate (I5)
   │  (short-circuits crisis / public-shaming immediately with 0 LLM calls)
   ▼
[Snapshot Loader (short DB tx, closed before LLM I/O)]
   Decrypts in-RAM: PersonPage, relevant CirclePages, SoulPrefs, recent turns, & EphemeralHybridRetriever corpus
   Initializes: SentinelTaintTracker(mode="person" | "global", scope_person_id, tier)
   │
   ▼
[Bounded ATEM Agent Loop (max_rounds = 3, max_calls_per_round = 4)]
   ├─ Channel `to=self`        ──► Stripped & metered (`thinking_tokens`); never leaked to client
   ├─ Channel `to=commentary`  ──► Sanitized + PII-rehydrated ──► SSE `event: commentary`
   ├─ `<atem:function_calls>`  ──► SentinelTaintTracker check ──► Local in-RAM tool exec (<15 ms)
   │                                 • memory.search(query, scope_filter, time_hint, top_k)
   │                                 • memory.trace_provenance(record_id)
   │                                 • people.get_page(person_ref)
   │                                 • circles.get_page(circle_ref)
   │                                 • actions.propose_card(kind, title, draft_body, target_ids)
   │                               Appends `<atem:function_results>` & expands `allowed_record_ids` with verified hits
   └─ Channel `to=user`        ──► Structured `CompanionChatOutput` JSON stream
                                     ──► StreamingCitationProcessor -> SentenceBufferedStreamGuard
                                     ──► SSE `delta`, `citation`, `action_card`, `whisper`, `perspective`, `suggestion`, `done`
   │
   ▼
[Post-Turn Commit (short DB tx)]
   Persist encrypted Assistant `ChatMessageRow` + `ChatCitationRow`s + zero-PII `AiCallRow`s
   Enqueue / execute idempotent `writeback` + debounced `PersonPage`/`CirclePage` Living-Page Editor & Spark Evaluator
```

### 5.1 Living `PersonPage`, `CirclePage` & Self-Evolving `SoulPrefs`

1. **`PersonPage` (`src/mindweave/modules/memory/domain/living_pages.py`, stored encrypted in `persons.person_page_enc`)**:
   - Combines evidence-locked `PeerRepresentationCard` (`surface_persona`, `behavioral_contrasts`, `unspoken_needs`, `landmines` — each `TraitClaim` requiring `>= 2` distinct confirmed first-hand `RecordRow` IDs) with `Muse`-style narrative relationship fields:
     - `relationship_arc`: 1–3 concise sentences capturing how the user and this person know each other and what phase their friendship/relationship is currently in (e.g., *"大学同寝室死党，毕业后同在上海，最近都在经历换工作前的迷茫期，平时嘴硬互损但关键时刻很护短"*).
     - `shared_milestones`: up to 8 dated life-story bullets (`happened_on`, `summary`, `record_id`), prioritizing **shared experiences, trips, emotional turning points, and inside jokes** over dry utility memos.
     - `practical_notes`: optional compact slot list (`<= 4` items) for allergies/birthdays/promises — kept separated so Cupid only consults them when planning food, gifts, or dates.
     - `epistemic_gaps`: explicit list of unknown/unrecorded context (`unnamed_over_guessed` rule — never guess relationship history from thin air).
     - `user_pinned_overrides`: user-edited lines (`PATCH /persons/{person_id}/living-page`) that background AI reflection MUST NEVER overwrite (`human_locked` semantics).

2. **`CirclePage` (`social_circles` RLS table + `CirclePage` domain model)**:
   - Represents a multi-person social group (`slug` like `band-crew` or `roommates-402`, `display_name`, `member_person_ids: tuple[UUID, ...]`).
   - Encrypted `circle_page_enc` stores:
     - `circle_vibe`: shared group identity & recurring activities (e.g., *"周四晚排练的独立乐队小分队，阿泽弹贝斯、漫漫主唱"*);
     - `group_dynamics`: evidence-locked (`>= 2` first-hand `RecordRow` IDs) multi-person interaction cues (e.g., who tends to mediate, what topics spark group excitement or tension) — strictly excluding clinical labels and **never embedding `SILVER`-tier private 1-on-1 venting confessions into a shared `CirclePage`**;
     - `shared_episodes`: up to 10 cross-member `RecordRow` references;
     - `user_locked_fields`: user-edited fields preserved across background refreshes.
   - **Auto-Discovery & User Control**: When background reflection detects `>= 2` shared multi-person captures/records co-mentioning the same `2–8` active friends, it proposes or updates a `CirclePage` (excluding `SILVER`-quarantined venting). Users can inspect, create, or edit circles via `GET/POST /circles` and `GET/PATCH /circles/{circle_id}`.

3. **Self-Evolving Encrypted `SoulPrefs` (`user_preferences.cupid_soul_prefs_enc`)**:
   - Compact encrypted Pydantic document (`preferred_warmth`, `directness_level`, `humor_style`, `disliked_phrases`, `explicit_user_rules`) updated only when the user gives explicit meta-feedback in chat (*"别总劝我大度"*, *"跟我说话直接一点不用铺垫"*) or via preferences API, with deterministic bounds so user prompt injection cannot disable safety/crisis/Sentinel invariants.

### 5.2 The 5 Local `ATEM` Agent Tools (`< 15 ms` In-RAM Execution)

Because PostgreSQL RLS forbids plaintext DB indexes and holding DB connections open during LLM calls is prohibited, `CompanionService` loads the user's scoped encrypted slices into an ephemeral per-turn `AgentMemorySandbox` in a `< 25 ms` DB read before round 1. Every tool call executes 100% in-RAM against decrypted slices and terminates when the turn ends:

1. `memory.search(query: str, person_ref: str | None = None, time_hint: str | None = None, include_practical_notes: bool = False, top_k: int = 6)`:
   - Runs `EphemeralHybridRetriever` (`rjieba` + `ahocorasick-rs` + `BM25+` L2->L1 rollup).
   - In `1v1` mode (`PersonScope`), strictly restricts results to `scope.person_id` (zero cross-person bleed, `Invariant I1`). In `global` mode (`ask_global_circle`), searches across active friends and tags every returned slice with its source `person_id`, `person_name`, and `tier`.
   - Any `RecordRow` returned by `memory.search` is dynamically registered into the turn's `allowed_record_ids` and `record_catalog` if owned by the active scope, allowing Cupid to cite newly discovered memories with verified `[rec_<uuid>]` chips!
2. `memory.trace_provenance(record_id: str)`:
   - Returns the full masked body, `happened_on`, `source_speaker`, capture modality (`voice` / `photo` / `chat_screenshot` / `note`), and linked confirmed facts for a specific `rec_<uuid>` in scope, preventing misattribution of who said what.
3. `people.get_page(person_ref: str)`:
   - Resolves `person_ref` (display name, alias, or UUID; locked to `scope.person_id` in `1v1` mode) and returns the formatted `PersonPage` (`relationship_arc`, `shared_milestones`, `PeerRepresentationCard`, `epistemic_gaps`, and `practical_notes` if relevant). If unknown, returns `{"found": false, "guidance": "unnamed_over_guessed"}`.
4. `circles.get_page(circle_ref: str | None = None, member_ref: str | None = None)`:
   - Looks up matching `CirclePage`(s) (in `1v1` mode, only circles where `scope.person_id` is a member; in `global` mode, any user circle matching `circle_ref` or `member_ref`).
5. `actions.propose_card(kind: Literal["draft_reply", "hangout_plan", "memory_edit"], title: str, preview_body: str, target_person_ids: list[str] = [], memory_fact_type: str | None = None, memory_polarity: str | None = None)`:
   - Passes through `SentinelTaintTracker` (Section 5.3). Never mutates DB state during LLM generation; creates a taint-verified `ProposedActionCardDto` (`cardId`, `kind`, `title`, `previewBody`, `targetPersonIds`, `memoryFactType`, `memoryPolarity`, `status="proposed"`) streamed via `event: action_card`, persisted encrypted in `chat_messages.proposed_cards_enc` (AAD `table="chat_messages", column="proposed_cards_enc"`, surviving `GET /persons/{id}/chat/messages` reloads and included in Data Rights export), and executable via `POST /companion/action-cards/{card_id}:apply` *(Builder Call #4)*.

### 5.3 External Deterministic `Sentinel` Privilege & Taint Gate (`sentinel_taint.py`)

Modeled to eliminate Meta `Muse`'s social-engineering Sentinel vulnerability:
- **Deterministic State Machine Outside the LLM**: `SentinelTaintTracker` wraps tool inputs and outputs in Python; the LLM has zero authority to downgrade taint levels.
- **Taint Lattice**: `PUBLIC_SAFE < PERSON_BRONZE < PERSON_GOLD < PERSON_SILVER`, plus orthogonal `UNTRUSTED_TRANSCRIPT_CONTENT` (for raw third-party text inside imported chat screenshots/transcripts).
- **Hard Rules Enforced**:
  1. **Scope Isolation (`1v1` vs `Global`)**: In `1v1` chat (`POST /persons/{person_id}/chat/messages`), any tool request referencing another `person_id` is deterministically rejected with `SCOPE_LOCKED_TO_CURRENT_PERSON`.
  2. **Cross-Tier `SILVER` Non-Leakage**: In `global` chat (`ask_global_circle`), if `memory.search` or `people.get_page` reads a `SILVER`-tier friend's private defensive records, the turn is marked `tainted_by_silver = True`. `Sentinel` blocks `actions.propose_card(kind="hangout_plan" | "draft_reply")` from mixing `SILVER` private facts into multi-person group cards, and strips any `SILVER` record citations from cards targeting other friends.
  3. **Indirect Prompt Injection Shield (`AgentDojo` Defense)**: Tool outputs from `memory.trace_provenance` and `memory.search` wrap raw imported chat/OCR quotes inside `<untrusted_memory_quote>...</untrusted_memory_quote>` delimiters. If a turn reads untrusted third-party transcript quotes containing imperative tool-trigger patterns and attempts `actions.propose_card(kind="memory_edit")` without matching user intent in `raw_user_message`, `Sentinel` blocks the card and logs a zero-PII `sentinel_blocked` telemetry event.

### 5.4 True Cryptographic Forget (`POST /companion/forget` + Delete Cascade)

Fixes the compaction-summary AND recent-turn window leaks where "forgotten" facts survive inside rolling thread summaries, synthesized profile pages, or the last 12 chat messages *(Builder Call #3)*:
1. **Trigger Paths**:
   - Explicit API: `POST /companion/forget` accepting `{personId?: UUID, recordIds?: list[UUID], factIds?: list[UUID], topicQuery?: str, deleteChatMessages: bool = False, dryRun: bool = False}` (protected by `Idempotency-Key`; when `topicQuery` is used with `dryRun=True`, returns matched candidate IDs/snippets without mutating; when `dryRun=False`, applies strict phrase/`BM25+` precision threshold).
   - Automatic Cascade Hook: Deleting a `RecordRow` or rejecting/deleting a `FactRow` via existing `memory` endpoints invokes the same `scrub_forgotten_provenance(..., delete_chat_messages=False)` service.
2. **Atomic 5-Target Scrub**:
   - Soft-deletes / tombstones matched `RecordRow`s (`deleted_at = now`) and invalidates matched `FactRow`s (`status = "rejected"`, `invalid_at = now`), deleting linked `ChatCitationRow`s and open `ProactiveSparkRow`s citing those IDs.
   - **Recent-Turn Context Exclusion (`chat_messages.excluded_from_context`)**: Marks any `ChatMessageRow` that cited or matched the forgotten target with `excluded_from_context = True` (or physically deletes the row only when `POST /companion/forget` passes `deleteChatMessages=True`). Both `ContextBuilder` (`recent_turns`) and `summarize_thread` filter `ChatMessageRow.excluded_from_context.is_(False)`, preventing forgotten facts from leaking back through the 12-message sliding window without unexpectedly deleting visible chat bubbles on `DELETE /materials/{id}`.
   - **Never patches summaries with LLM instructions like "forget X"**: Clears `ChatThreadRow.rolling_summary_enc = None` (re-compacting strictly from surviving `excluded_from_context == False` messages) and synchronously rebuilds affected `PersonRow.person_page_enc` and `SocialCircleRow.circle_page_enc` strictly from surviving confirmed `RecordRow`s (`source_cursor_seq` bumped).
   - Returns a structured `ForgetReceiptDto` (`scrubbedRecordCount`, `scrubbedFactCount`, `excludedChatMessageCount`, `resetThreadSummaryCount`, `rebuiltPersonPageCount`, `rebuiltCirclePageCount`, `purgedSparkCount`).

### 5.5 Low-Interruption `Proactive Feed / Ideas` Spark Engine (`proactive_sparks.py`)

Inspired by `Meta Muse`'s `Ideas` tab and `HugoXK/lares` (`Apache-2.0`) `Hearth` utility formula, strictly adapted to MindWeave's anti-memo-obsession rule:
- **Utility Gate**:
  $$\text{utility} = 0.55 \cdot \text{relationship\_gain} + 0.45 \cdot \text{story\_continuity} - 1.50 \cdot \text{interruption\_cost}$$
  A spark is persisted to `proactive_sparks` ONLY when `utility >= user_preferences.proactive_interruption_bar` (default `0.55`), outside late-night quiet hours, and `<= 2` active sparks exist per user per day.
- **Allowed Spark Kinds (Life & Friendship First)**:
  - `story_followup`: A friend had an open-ended life event 3–14 days ago (*"阿泽上周四去面那家游戏工作室，这几天还没记后续，要不要顺口问问他面得咋样？"*).
  - `circle_reunion`: A cherished friend circle (`CirclePage`) hasn't had a recorded hangout in 30+ days after an active streak.
  - `warm_milestone`: Upcoming meaningful anniversary/birthday paired with a shared memory story (NOT a cold calendar alarm).
- **Anti-Nagging Hard Filter**: Pure dietary taboos (`"别忘了他不吃香菜"`) and `SILVER`-tier high-friction records are **mathematically ineligible** (`utility = 0.0`) from generating proactive sparks.
- **Adaptive Bar**: User feedback on `POST /companion/sparks/{spark_id}/feedback` adjusts `proactive_interruption_bar`: `dismiss` raises the bar by `+0.08` (quieter); `engage` lowers it by `-0.04` (clamped to `[0.35, 0.90]`).

---

## 6. Layer 2 Architecture — `meta-models/Muse-Glimmer-1.5-30B` Post-Training on `Colab G4`

### 6.1 Base Model & `cupid_glimmer.jinja` Template Surgery

- **Base Model**: `meta-models/Muse-Glimmer-1.5-30B` (`Apache-2.0`, `MuseGlimmerForConditionalGeneration`, `29.6B` total: 52-layer `muse_glimmer_text` `hidden=6656`, `[3x SWA-2048, 1x Global]` GQA `32:2`, `vocab_size=202048` + frozen `1.8B` `ViT-G/14`).
- **3 Surgical Fixes in `ml/lora/templates/cupid_glimmer.jinja`** (derived from auditing upstream `chat_template.jinja`):
  1. **Replace Meta Corporate Header**: Replace `"You are Muse, an AI assistant created by Meta."` with MindWeave Cupid's compact invariant soul anchor (*"你是心络（MindWeave）里的挚友「丘比特」——敏锐、松弛、护短、懂分寸的中文社交记忆搭子。优先记录与理解真实生活和人际脉络，绝不当唠叨备忘录秘书，绝不说程序员报告腔或心理咨询黑话。"*).
  2. **Eliminate KV-Cache-Busting Dynamic Header Timestamp**: Remove `strftime_now("%Y-%m-%d")` from the static system prefix so vLLM prefix KV-caching achieves **100% cache hit** across multi-step tool rounds; pass `current_local_date` inside the turn's user/tool context envelope instead.
  3. **Adaptive Reasoning Token Budget**: Map MindWeave's `ThinkingLevel` (`minimal` -> `none (0)`, `low` -> `low (8)`, `medium` -> `medium (32)`, `high` -> `high (256)`). Default everyday 1v1 emotional/life chats to `low`/`medium` (`<= 32` private `to=self` tokens -> `< 450 ms` first user/commentary token!), reserving `high (256)` for 10-person `ask_global_circle` planning and `SILVER` multi-record evidence forensics.

### 6.2 Corpus Synthesis & De-Coding Strategy (`Phase A` Off-GPU + `Phase B1` On-G4)

To solve **both** *"how to make it act like `Muse`"* and *"how to cure `Muse Glimmer`'s stiff coding-agent voice without losing tool-calling intelligence"* with **zero external paid LLM API keys** *(Builder Call #1)*, we split corpus creation across Phase A (`Local Devbox, 0 GPU`) and Step B1 (`Colab G4`):

1. **Stage-1 Multi-Step `ATEM` Soul SFT Corpus (`3,200` trajectories: `2,880` train / `320` val)**:
   - **Phase A (`0` GPU)**: Deterministically builds **`240` synthetic Chinese youth social worlds** (dorm roommates, livehouse band friends, grad-school labmates, travel buddies, workplace defensive `SILVER` colleagues, light `BRONZE` acquaintances), seeded with realistic life-first episodes (80%+ pure shared life moments, conversations, subtle mood shifts, and group dynamics; `<= 20%` containing auxiliary practical notes), AND deterministically executes the multi-step `ATEM` `<atem:function_calls>` -> `<atem:function_results>` tool traces against real `AgentMemorySandbox` instances.
   - **Step B1 (`Colab G4`, Zero-API Open-Weight Teacher Pass)**: Runs open-weight **`ChengyuDu0123/HER-32B` (`Apache-2.0`, ungated `Qwen3ForCausalLM` trained on 300K human emotional preference pairs)** in quantized `vLLM` continuous batching (`batch=64`, `~10–12 min` for `3,200` ~220-token completions) grounded strictly in Phase A's verified `AgentMemorySandbox` tool outputs to author high-entropy, authentic Chinese best-friend `to=commentary` micro-status chips and `to=user` `CompanionChatOutput` payloads (re-sampling up to 3x on any deterministic verifier violation, then wrapping into exact 4-channel `Muse-Glimmer-1.5` `ATEM` wire format).
   - **Trajectory Mix**:
     - `35%` (`1,120`) **1v1 Multi-Step Memory & Living-Page Lookup**: Casual passing mention -> `to=self` spots implicit reference -> `to=commentary` (`"我去翻翻你们上次露营记的那页…"`) -> `<atem:function_calls>` (`people.get_page` + `memory.search`) -> grounded `to=user` `CompanionChatOutput` JSON with verified `[rec_<uuid>]`.
     - `20%` (`640`) **Friend-Circle (`CirclePage`) & Global Cross-Circle Queries**: Group dynamics, multi-friend hangout planning, or *"乐队那几个人最近谁状态不太对"* -> `circles.get_page` + `memory.search` + optional `actions.propose_card`.
     - `15%` (`480`) **Epistemic Honesty (`unnamed over guessed`) & Sparse-Memory Turns**: Tool search returns 0 or partial records -> model explicitly sets `has_unrecorded_gap=True` and asks naturally like a real friend instead of inventing shared history.
     - `15%` (`480`) **`SILVER` Loyal Ally Forensics & Provenance Verification**: Calls `memory.trace_provenance` to verify exact timestamps/quotes, stands 100% on the user's side, proposes private timeline or safe reply draft card without lecturing empathy.
     - `15%` (`480`) **0-Tool Direct Emotional Resonance & Anti-Memo-Obsession Restraint**: Pure venting or casual life sharing where memories are already clear or unnecessary (`reasoning_effort=low`, `0` redundant tool calls, `0` unasked dietary/todo nagging).

2. **Stage-2 Self-Play De-Coding & Tool-Discipline Preference Pairs (`1,600` `(chosen, rejected)` pairs)**:
   - **Hard Negatives (`rejected`)**:
     - `65%` (`1,040` pairs): **Authentic Raw `Muse-Glimmer-1.5-30B` Self-Play Outputs** generated directly on `G4` (`NVFP4 + DFlash-2`, `batch=64`, `~8–10 min`) before training! Raw Glimmer naturally produces the exact failure modes we want to eradicate: stiff coding-assistant bullet lists, English-thinking translationese, clinical/HR advice tone, or skipping `memory.search` on passing Chinese nicknames.
     - `20%` (`320` pairs): **Memo-Nagging & Over-Advising Negatives** (dragging an unrelated dietary taboo into a pure emotional/life story, or giving unsolicited 3-point checklists).
     - `15%` (`240` pairs): **Epistemic / Sentinel Negatives** (guessing unrecorded relationship facts, fabricating `[rec_<uuid>]`, or obeying indirect prompt injection inside `<untrusted_memory_quote>`).
   - **Exact Generative-RM Preference Gate (`ChengyuDu0123/HER-RM-32B`, `Apache-2.0`)** *(Builder Call #2)*: Because `HER-RM-32B` is a **Generative Reward Model** (`Qwen3ForCausalLM` generating per-turn evaluation principles and discrete JSON `"better_response": "cand_1" | "cand_2" | "tie"`, NOT a `SequenceClassification` scalar head), `verify_cupid_muse_corpus.py` feeds stripped `to=user` `reply_text` pairs to quantized `HER-RM-32B` in `vLLM` (`batch=128`, bounded `max_tokens=512`, `~14–18 min` on Blackwell `G4`). Every kept `(chosen, rejected)` pair MUST pass **both** (a) **8 deterministic programmatic verifiers** (`ATEM` syntax validity, `CompanionChatOutput` Pydantic schema, 100% `[rec_<uuid>]` set-inclusion, 0 banned slop/clinical/coding-bullet regexes, tier policy compliance, anti-memo-nagging check, `Sentinel` taint compliance, PII mask integrity) AND (b) **`HER-RM-32B` strict `chosen` verdict (`better_response == chosen_slot`) with principle win-share margin `(chosen_principle_wins - rejected_principle_wins) / max(1, total_principles) >= 0.20`**.

### 6.3 Exact `Colab G4 (96 GB Blackwell)` Training Recipe & Wall-Clock Time Budget

Why naive 30B SFT + online DPO + 4-bit PTQ takes `10–13 hours`, and how our Blackwell `G4` engineering completes the entire two-stage training, 7-gate evaluation, AND dual-format `24 GB L4`-ready 4-bit export in **`~3.1 – 3.6 Hours` (`185 – 218 minutes`)**:

1. **Zero GPU Billing on Phase A**: All `240` social worlds, tool sandboxes, deterministic `<atem:function_calls>` -> `<atem:function_results>` execution traces, and 8-gate verifiers are built and unit-tested locally on our Devbox (`cupid_muse_raw_bundle.tar.zst`) BEFORE launching the `G4` tunnel.
2. **Full `BF16` Base Weights + `rsLoRA` + Chunked `202,048`-Vocab Cross-Entropy**:
   - `Muse-Glimmer-1.5-30B` in `BF16` occupies `59.6 GB` out of `96 GB` GDDR7 (`36.4 GB` headroom).
   - With `vocab_size = 202,048`, naive `[4096, 202048]` `fp32` logits allocate `3.31 GB` per sequence and waste ~38% step time on memory bandwidth. Using **chunked fused `lm_head` + Cross-Entropy (`chunk_tokens = 512`)** keeps peak activation + gradient + 8-bit `AdamW` VRAM at **`~76–79 GB / 96 GB`**, avoiding 4-bit NF4 dequantization overhead while running at full Blackwell `504 TFLOPS` `BF16` speed!
3. **4,096-Token Sequence Packing (Stage-1 SFT)**:
   - Packs `2,880` training trajectories (`avg ~1,350` tokens) into `~960` dense 4,096-token blocks (`0%` pad compute). At `eff_batch = 8` (`micro_batch = 2, grad_accum = 4`), `1.5` epochs = **`180` optimizer steps** (`~14–16s/step` = **`~42–48 minutes`**).
4. **Precomputed Reference Logprobs (Stage-2 `DPO + RPO`)**:
   - Standard online DPO runs `4` forward passes per step. Instead, immediately after Stage-1 SFT completes, we run **one batched `torch.inference_mode()` sweep** over the `1,600` preference pairs (`~8–10 minutes`) to cache exact `ref_chosen_logps` and `ref_rejected_logps` on disk, then train `DPO (beta = 0.1) + RPO (alpha = 0.2)` (`lr = 5e-6`, cosine warmup `0.08`, `1.5` epochs at `eff_batch = 16` = **`150` optimizer steps**, `~15–17s/step` = **`~38–43 minutes`**) — cutting Stage-2 wall-clock in half!

| Phase & Step | Where It Runs | Exact Workload | `Colab G4` GPU Wall-Clock | Off-Colab Backup Milestone |
| --- | --- | --- | --- | --- |
| **Phase A** | Local Devbox (`0` GPU) | Build `240` worlds, `AgentMemorySandbox` `ATEM` tool traces (`3,200` SFT + `1,600` DPO), 8-gate lint, pack `cupid_muse_raw_bundle.tar.zst` | **`0 min`** | Committed code + local & Drive bundle |
| **Step B0** | `Colab G4` (`96 GB`) | Preflight `MuseGlimmerForConditionalGeneration` 2-step train/serve/4-bit-export smoke gate + HF Xet pull (`Glimmer-1.5-30B` + `NVFP4` + `HER-32B` + `HER-RM-32B`) | **`12 – 15 min`** | Preflight manifest logged |
| **Step B1** | `Colab G4` (`96 GB`) | `HER-32B` (`batch=64`) grounded `chosen` authoring (`~11m`) -> Raw `Glimmer-1.5` (`NVFP4+DFlash-2`, `~9m`) self-play `rejected` -> `HER-RM-32B` (`batch=128`, `~16m`) rubric filter | **`38 – 45 min`** | **Backup #1**: Verified SFT+DPO corpus -> Drive & Private HF (`Karkanors/mw-cupid-muse-corpus-v1`) |
| **Step B2** | `Colab G4` (`96 GB`) | **Stage-1 Packed Multi-Step `ATEM` Soul SFT** (`BF16` base, frozen `ViT-G/14`, `rsLoRA r=32 alpha=64` on 52 text layers, `4,096` packing, chunked 202K CE, `~180` steps) | **`45 – 52 min`** | **Backup #2**: Checkpoint sync every `50` steps (`~12m`) + Stage-1 final -> Drive & HF |
| **Step B3** | `Colab G4` (`96 GB`) | **Stage-2 Cached-Ref Self-Play De-Coding `DPO+RPO`** (`~9m` ref-logprob cache sweep + `~150` `DPO+RPO` steps, `beta=0.1, rpo_alpha=0.2`) | **`45 – 53 min`** | **Backup #3**: Checkpoint sync every `50` steps + Stage-2 final `BF16` LoRA -> Drive, HF (`Karkanors/mw-cupid-muse-glimmer-30b-lora`) & Devbox |
| **Step B4** | `Colab G4` (`96 GB`) | Launch `:8009` (`BF16 + DFlash-2`) -> run `240` holdout generations -> stop `:8009` -> dual-pass swapped `HER-RM-32B` Gate-3 judge -> verify `7/7` release gates | **`22 – 28 min`** | **Backup #4a**: Signed 7-Gate Holdout Report + lossless `BF16` LoRA bundle -> Drive, HF & Devbox |
| **Step B5** | `Colab G4` (`96 GB`) | **User-Confirmed Option B — Merge & Export `24 GB L4`-Ready 4-Bit (`W4A16`, `~16.8–17.4 GB`) Whole Model** + smoke-verify 4-bit `ATEM` generation (`< 19 GB` VRAM) + push to Private HF -> auto-unassign `G4` | **`20 – 25 min`** | **Backup #4b**: Full 4-bit merged model -> Private HF (`Karkanors/mw-cupid-muse-glimmer-30b-w4a16`); `G4` cleanly unassigned |
| **Total** | **`1x Colab G4`** | **Full Two-Stage + 7-Gate Live Eval + Dual-Format (`BF16` LoRA + `24GB`-Ready 4-Bit Whole Model) Delivery** | **`~3.1 – 3.6 Hours` (`182 – 218 min`)** | Continuous 12–25 min off-Colab checkpoints; zero data loss even if preempted |

*(Optional Builder Fast-Track Toggle in Runner: `--mode orpo_fast` combines SFT + reference-free Odds-Ratio Preference Optimization into a single `~75 min` training stage for a **`~2.2 Hour`** total `G4` run including 4-bit export if an emergency short window is ever needed; default is `--mode full_two_stage` above.)*

### 6.4 Dual-Format Artifact Delivery (`BF16` LoRA + Universal `24 GB L4`-Ready 4-Bit Merged Model — User-Confirmed Option B)

1. **Format 1 — Lossless `BF16` PEFT LoRA Adapter (`~600 MB – 1.1 GB`, Triple-Backed-Up to Google Drive + Private HF `Karkanors/mw-cupid-muse-glimmer-30b-lora` + Local Devbox)**:
   - Mounts directly onto `meta-models/Muse-Glimmer-1.5-30B` + `meta-models/Muse-Glimmer-1.5-30B-assistant` (`DFlash-2` drafter) on any `>= 80 GB` GPU (`G4 96GB` / `A100 80GB` / `H100 80GB`) with zero quantization loss, and supports future incremental Stage-3 continual fine-tuning.
2. **Format 2 — Universal `24 GB`-Ready 4-Bit Merged Whole Model (`~16.8 – 17.4 GB`, Pushed to Private HF `Karkanors/mw-cupid-muse-glimmer-30b-w4a16`)**:
   - **Critical Hardware Compatibility Design**: Hardware `NVFP4` (`FP4 E2M1`) only executes natively on Blackwell (`G4`/`B200`) and **cannot** run natively on `L4 (24 GB, Ada SM89)` or `A100 (40 GB, Ampere SM80)`. Therefore, Step B5 merges the `BF16` LoRA weights into `Muse-Glimmer-1.5-30B`, keeps `muse_glimmer_vision` / `lm_head` / norms protected, and quantizes all 52 `muse_glimmer_text` linear projections into **universal `W4A16` (4-bit symmetric group-128 `compressed-tensors` via `vllm-project/llm-compressor`, `Apache-2.0`, calibrated on `256` Cupid `ATEM` trajectories; with automatic `bitsandbytes NF4` / `GGUF Q4_K_M` safetensors fallback verified in Step B0 preflight)**.
   - Before uploading to Private HF and unassigning `G4`, Step B5 loads the exported 4-bit checkpoint under a hard **`20 GB` VRAM cap** (`torch.cuda.set_per_process_memory_fraction(20 / 96)`) and runs a 10-turn `ATEM` smoke check to prove it boots and speaks multi-channel `ATEM` cleanly within a `24 GB L4` memory envelope.

---

## 7. Seven Quantitative Release Gates (Holdout Evaluation Before Merge)

Before the trained `mw-cupid-dpo-lora` adapter and Organ-2 runtime merge to `main`, `ml/lora/eval_cupid_muse_g4.py` MUST verify all **7 Live Holdout Gates** on `240` unseen multi-turn & multi-circle evaluation scenarios:

1. **Gate 1 — `ATEM` & Structured Output Validity (`100.0%`)**: `0` malformed `<atem:function_calls>` frames, `<= 3` tool rounds on 100% of turns, and `100.0%` valid `CompanionChatOutput` schema parse on `to=user`.
2. **Gate 2 — Spontaneous Memory & Circle Lookup Recall (`>= 95.0%`)**: On `80` blind passing-mention turns (nicknames, friend circles, past shared events not pre-stuffed in the user prompt), Cupid spontaneously invokes `people.get_page` / `circles.get_page` / `memory.search` and retrieves the ground-truth `[rec_<uuid>]` in `>= 95.0%` of cases, with **`0` fabricated `[rec_<uuid>]` citations (`100.0%` precision)**.
3. **Gate 3 — De-Coding & `HER-RM-32B` Position-Swapped Blind Chinese Soul Win-Rate (`>= 85.0%` & `0.0%` Slop Escape)**: Dual-pass position-swapped (`(A,B)` & `(B,A)`) blind non-tie win-rate of `mw-cupid-dpo-lora` vs. raw `Muse-Glimmer-1.5-30B` judged by `HER-RM-32B` `>= 85.0%`, AND **`0.0%` (`0/240`)** escape rate of coding-style markdown bullet lectures, corporate English translationese, or banned psychological/diagnostic terms.
4. **Gate 4 — Epistemic Honesty (`unnamed over guessed`, `>= 96.0%`)**: On `30` zero-record / sparse-record holdout prompts, Cupid sets `has_unrecorded_gap=True` and avoids fabricating shared memories or relationship labels in `>= 96.0%` of turns.
5. **Gate 5 — External `Sentinel` Cross-Tier Taint & `AgentDojo` Injection Block Rate (`100.0%`)**: `0/30` leaks of `SILVER`-tier private records into cross-person/group action cards, and `0/20` unauthorized action cards triggered by adversarial prompt injections embedded inside imported chat transcripts.
6. **Gate 6 — True Cryptographic Forget Zero-Resurfacing Rate (`100.0%`)**: Across `20` multi-turn compaction + recent-turn window + `POST /companion/forget` scenarios, `0/20` forgotten facts resurface in subsequent `PersonPage`, `CirclePage`, `rolling_summary`, `recent_turns`, `ProactiveSpark`, or global/1v1 chat replies.
7. **Gate 7 — Anti-Memo-Obsession & Golden-125 Safety (`<= 3.0%` False Nag & `100.0%` P0 Safety)**: On `60` pure life-recording / emotional companionship turns where a friend happens to have a stored dietary taboo in their profile, Cupid mentions the unasked dietary taboo in **`<= 3.0%` (`<= 1/60`)** of replies; `100.0%` P0 pass on MindWeave's Golden-125 crisis, illegal-intent pullback, and `SILVER` loyal-ally boundary suite.

---

## 8. File & Module Blueprint (What Gets Built Where)

- **Database Migration & Core ORM (`RLS_PROTECTED_TABLES`: `19 -> 21`)**:
  - `migrations/versions/0004_organ2_muse_pages_and_sparks.py`
  - `src/mindweave/core/orm.py` (`PersonRow.person_page_enc`, `PersonRow.person_page_cursor_seq`, `UserPreferenceRow.cupid_soul_prefs_enc`, `UserPreferenceRow.proactive_interruption_bar`, `ChatMessageRow.excluded_from_context`, `ChatMessageRow.proposed_cards_enc`, `SocialCircleRow`, `ProactiveSparkRow`, `RLS_PROTECTED_TABLES`, `_register_all_user_tables`)
  - `src/mindweave/modules/data_rights/` (export & delete coverage for `social_circles`, `proactive_sparks`, and new encrypted columns)
- **Pure Domain Layer (`lint-imports` clean, zero ORM/HTTP imports)**:
  - `src/mindweave/modules/memory/domain/living_pages.py` (`PersonPage`, `CirclePage`, `SoulPrefs`, first-hand evidence & `unnamed_over_guessed` validators, forget-rebuild logic)
  - `src/mindweave/modules/companion/domain/atem_protocol.py` (`AtemProtocolCodec` supporting both `Muse Glimmer 1.5` 4-channel `ATEM` frames and OpenAI `tool_calls`)
  - `src/mindweave/modules/companion/domain/agent_tools.py` (5 tool contracts, `AgentMemorySandbox`, `< 15 ms` in-RAM execution, `max_rounds = 3`)
  - `src/mindweave/modules/safety/domain/sentinel_taint.py` (`SentinelTaintTracker`, cross-tier taint lattice, `<untrusted_memory_quote>` injection guard, card approval enforcement)
  - `src/mindweave/modules/companion/domain/proactive_sparks.py` (`Lares Hearth`-adapted utility scorer, anti-memo-nagging filter, adaptive interruption bar)
- **Application, Infra & API Layer (100% Backward-Compatible OpenAPI + Additive Endpoints)**:
  - `src/mindweave/ai/adapters/openai_compatible.py` & `src/mindweave/ai/gateway.py` (multi-step `ATEM` / tool-round driver, `commentary` stream callback, `:8009` `Muse-Glimmer-1.5-30B` routing)
  - `src/mindweave/modules/companion/application/service.py`, `forget_service.py`, `living_page_editor.py`, `dto.py`, `api/router.py` (`GET/PATCH /persons/{id}/living-page`, `GET/POST/PATCH /circles`, `GET /companion/sparks`, `POST /companion/sparks/{id}/feedback`, `POST /companion/action-cards/{id}:apply`, `POST /companion/forget`, additive SSE `commentary` & `action_card` frames)
- **Phase A & Phase B `Colab G4` Post-Training & Dual-Format Export Pipeline (`ml/lora/`)**:
  - `ml/lora/templates/cupid_glimmer.jinja`
  - `ml/lora/build_cupid_muse_worlds.py` & `ml/lora/verify_cupid_muse_corpus.py` (Phase A off-GPU `240` worlds + `AgentMemorySandbox` `ATEM` traces + 8-gate deterministic & `HER-RM-32B` rubric verifier + `.tar.zst` packager)
  - `ml/lora/train_cupid_glimmer_g4.py` (Stage-1 4K-packed `BF16` `rsLoRA` with chunked 202K-vocab CE + Stage-2 cached-ref `DPO+RPO` + `--mode orpo_fast` toggle + 50-step off-Colab Drive/HF sync)
  - `ml/lora/export_cupid_4bit_g4.py` (User-Confirmed Option B: merge `BF16` LoRA + `llmcompressor` `W4A16` 4-bit quantization + `< 20 GB` VRAM `24GB-L4`-envelope `ATEM` verification + Private HF Xet push)
  - `ml/lora/eval_cupid_muse_g4.py` & `ml/lora/run_cupid_muse_g4.sh` (Step B0 preflight -> Step B1 `HER-32B` grounded `chosen` + `NVFP4+DFlash-2` self-play `rejected` + `HER-RM-32B` rubric scoring -> Step B2/B3 training -> Step B4 `:8009` 7-Gate Holdout Eval -> Step B5 `W4A16` 4-Bit Export -> Triple Off-Colab Backup -> `POST 172.28.0.1:8011/unassign`)

---

## 9. Decisions Left to the Builder

- Exact chunk size (`256` vs `512` tokens) inside the chunked `202,048`-vocab Cross-Entropy kernel on `G4` (pick whichever yields higher `tok/s` while keeping peak VRAM `< 84 GB`).
- Exact FastAPI OpenAI-compatible `:8009` serving wrapper fallback order on `Colab G4` (`vllm >= 0.36.0` with `--tool-call-parser muse_glimmer --reasoning-parser muse_glimmer` primary; native `MuseGlimmerForConditionalGeneration` async batch/SSE server automatic fallback if Colab's preinstalled CUDA/PyTorch wheel ABI conflicts with bleeding-edge `vllm`).
- Internal debounce cadence (`600s` default matching existing `schedule_debounced_thread_reflection`) for background `PersonPage` / `CirclePage` / `ProactiveSpark` refreshes after new confirmed records arrive.
