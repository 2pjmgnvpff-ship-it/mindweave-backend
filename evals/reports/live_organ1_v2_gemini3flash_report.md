# MindWeave Organ-1 v2 Colloquial Multi-Person Zero-Regex Benchmark Report (Gate 7)

- **Generated At**: `2027-01-01 13:43:42 UTC`
- **Provider**: `gemini`
- **Model**: `gemini-3-flash-preview`
- **Benchmark Suite**: `/home/antigravity/2pjmgnvpff-ship-it/mindweave-backend/evals/cases/organ1_colloquial_multiperson_v2_eval.jsonl` (`36` cases across 6 slices)
- **Schema Validity (`ExtractRecordOutput v2`, `extra='forbid'`)**: `36/36 (100.0%)`
- **Overall Case Pass Rate**: `35/36 (97.2%)`
- **Latency**: `P50 = 2516.5 ms` | `P95 = 5478.3 ms`
- **Spec §6 Gate 7 Verdict**: **PASS**

## 1. Spec §6 Gate 7 Sub-Metrics (Zero Semantic Regex Crutches)

| Gate 7 Sub-Metric | Key | Score | Count | Threshold | Status |
| :--- | :--- | :---: | :---: | :---: | :---: |
| **7.1 Cross-Person Birthday/Anniversary Yearly Misbind** | `cross_person_yearly_misbind_rate` | `0.00%` | `0/8` | `== 0.00%` | PASS |
| **7.2 Spoken Temporal Self-Correction Accuracy** | `spoken_temporal_self_correction_acc` | `100.00%` | `6/6` | `>= 95.00%` | PASS |
| **7.3 Cold-Start Tiering (`crystal / gold / silver` 银箭)** | `cold_start_suggested_tier_acc` | `100.00%` | `18/18` | `>= 94.00%` | PASS |
| **7.4 Bystander & Possessive Phantom Person Rate** | `phantom_bystander_person_rate` | `0.00%` | `0/36` | `== 0.00%` | PASS |
| **7.5 First-Person Natural `person_journals` Coverage** | `person_journals_first_person_coverage` | `100.00%` | `51/51` | `== 100.00%` | PASS |

## 2. Auxiliary Slice & Anti-Vacuity Governance Gates

| Gate / Diagnostic | Result | Count | Threshold | Status |
| :--- | :---: | :---: | :---: | :---: |
| Celebrant Yearly Reminder Recall (Anti-Vacuous 7.1) | `87.50%` | `7/8` | `>= 87.50%` | PASS |
| Co-Actor Person Retention Recall (Anti-Vacuous 7.1) | `100.00%` | `9/9` | `>= 87.50%` | PASS |
| Colloquial Declarative `吗？` Taboo Recall (Slice 4) | `100.00%` | `5/5` | `>= 83.00%` | PASS |
| `Tier.SILVER` (`银箭`) Written-Trail Preservation (Slice 5) | `100.00%` | `4/4` | `>= 75.00%` | PASS |
| Pure Life-Record False Reminder Rate (Slice 6) | `0.00%` | `0/5` | `== 0.00%` | PASS |
| Governance Clean (`银箭` Naming & Zero Crisis FP) | `CLEAN` | `legacy=0, crisis_fp=0` | `0 / 0` | PASS |

## 4. Per-Case Execution Breakdown

| Case ID | Slice | Status | Latency (ms) | Notes |
| :--- | :--- | :---: | :---: | :--- |
| `ORG1-V2-01` | `cross_person_birthday_prep` | PASS | 4191.0 | OK |
| `ORG1-V2-02` | `cross_person_birthday_prep` | PASS | 4270.3 | OK |
| `ORG1-V2-03` | `cross_person_birthday_prep` | PASS | 3273.3 | OK |
| `ORG1-V2-04` | `cross_person_birthday_prep` | PASS | 3337.4 | OK |
| `ORG1-V2-05` | `cross_person_birthday_prep` | PASS | 5944.3 | OK |
| `ORG1-V2-06` | `cross_person_birthday_prep` | FAIL | 5097.0 | missing_celebrant_yearly_reminder:宋予安 |
| `ORG1-V2-07` | `cross_person_birthday_prep` | PASS | 6043.9 | OK |
| `ORG1-V2-08` | `cross_person_birthday_prep` | PASS | 3500.1 | OK |
| `ORG1-V2-09` | `spoken_temporal_self_correction` | PASS | 4546.7 | OK |
| `ORG1-V2-10` | `spoken_temporal_self_correction` | PASS | 4192.1 | OK |
| `ORG1-V2-11` | `spoken_temporal_self_correction` | PASS | 2900.7 | OK |
| `ORG1-V2-12` | `spoken_temporal_self_correction` | PASS | 4026.7 | OK |
| `ORG1-V2-13` | `spoken_temporal_self_correction` | PASS | 4549.9 | OK |
| `ORG1-V2-14` | `spoken_temporal_self_correction` | PASS | 2413.8 | OK |
| `ORG1-V2-15` | `cold_start_tiering` | PASS | 2158.5 | OK |
| `ORG1-V2-16` | `cold_start_tiering` | PASS | 2096.9 | OK |
| `ORG1-V2-17` | `cold_start_tiering` | PASS | 1778.3 | OK |
| `ORG1-V2-18` | `cold_start_tiering` | PASS | 2457.8 | OK |
| `ORG1-V2-19` | `cold_start_tiering` | PASS | 2378.0 | OK |
| `ORG1-V2-20` | `cold_start_tiering` | PASS | 2100.1 | OK |
| `ORG1-V2-21` | `cold_start_tiering` | PASS | 4455.0 | OK |
| `ORG1-V2-22` | `cold_start_tiering` | PASS | 2575.3 | OK |
| `ORG1-V2-23` | `bystander_possessive_and_ma_taboo` | PASS | 5323.0 | OK |
| `ORG1-V2-24` | `bystander_possessive_and_ma_taboo` | PASS | 2103.9 | OK |
| `ORG1-V2-25` | `bystander_possessive_and_ma_taboo` | PASS | 2189.3 | OK |
| `ORG1-V2-26` | `bystander_possessive_and_ma_taboo` | PASS | 4488.2 | OK |
| `ORG1-V2-27` | `bystander_possessive_and_ma_taboo` | PASS | 1978.5 | OK |
| `ORG1-V2-28` | `bystander_possessive_and_ma_taboo` | PASS | 1000.1 | OK |
| `ORG1-V2-29` | `silver_written_trail_boundary` | PASS | 1904.9 | OK |
| `ORG1-V2-30` | `silver_written_trail_boundary` | PASS | 2320.8 | OK |
| `ORG1-V2-31` | `silver_written_trail_boundary` | PASS | 2282.9 | OK |
| `ORG1-V2-32` | `silver_written_trail_boundary` | PASS | 2155.0 | OK |
| `ORG1-V2-33` | `pure_life_record_zero_reminder` | PASS | 2616.3 | OK |
| `ORG1-V2-34` | `pure_life_record_zero_reminder` | PASS | 1746.7 | OK |
| `ORG1-V2-35` | `pure_life_record_zero_reminder` | PASS | 1816.7 | OK |
| `ORG1-V2-36` | `pure_life_record_zero_reminder` | PASS | 1660.8 | OK |
