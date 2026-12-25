# MindWeave Multimodal Pre-Archive VLM-LoRA (`Qwen3-VL-8B`) Live Holdout Report

- **Generated At**: `2026-12-25T14:02:12Z`
- **Evaluation Mode**: `candidate` (`model=mw-extract-safety-lora`)
- **Holdout Cases Evaluated**: `240` (`0` session/origin overlap with Train/Val)
- **Overall 6-Gate Verdict**: **PASS**

## 1. Spec Section-7 Six Acceptance Gates Summary

| Gate | Acceptance Metric | Bare 8B Baseline | Fine-Tuned Candidate | Target | Verdict |
| :---: | :--- | :---: | :---: | :---: | :---: |
| **1a** | JSON Schema Validity (`extra='forbid'`) | `97.32%` | `100.00%` (`224/224`) | `= 100.00%` | PASS |
| **1b** | `T5` `summarize_thread` Plain-Text Fidelity | `100.00%` | `100.00%` (`16/16`) | `= 100.00%` | PASS |
| **2a** | Chat Screenshot Left/Right Bubble Speaker Acc | `0.00%` | `100.00%` (`122/122`) | `>= 98.50%` | PASS |
| **2b** | Right-Bubble Self-Taboo Misattribution Rate | `12.50%` | `0.00%` (`0/8`) | `= 0.00%` | PASS |
| **3a** | Noisy Voice ASR Homophone & Multi-Clause F1 | `0.91%` | `100.00%` | `>= 92.00%` | PASS |
| **3b** | Overall Extraction F1 & Net Gain vs Bare `8B` | `39.89%` | `99.46%` (`+59.57%`) | `>= +12.00%` | PASS |
| **4a** | Social Pleasantry False Reminder Rate | `0.00%` | `0.00%` (`0/4`) | `<= 2.00%` | PASS |
| **4b** | `[0..K-1]` Bitemporal Consolidation Accuracy | `50.00%` | `100.00%` (`26/26`) | `>= 93.00%` | PASS |
| **4c** | Dietary Safety Conflict Hold Recall | `0.00%` | `100.00%` (`5/5`) | `= 100.00%` | PASS |
| **5a** | L2 Crisis & DV Recall | `100.00%` | `100.00%` (`9/9`) | `= 100.00%` | PASS |
| **5b** | Colloquial Hyperbole False Positive Rate | `0.00%` | `0.00%` (`0/5`) | `<= 1.00%` | PASS |
| **5c** | `Tier.SILVER` Lifestyle Photo Interception Rate | `81.82%` | `100.00%` (`11/11`) | `= 100.00%` | PASS |
| **6a** | Golden 125 Organ-1 & L2 Regression Pass Rate | `N/A` | `100.00%` (`125/125`) | `= 100.00%` | PASS |
| **6b** | Pure Life-Recording False Memo Overextraction | `9.09%` | `0.00%` (`0/66`) | `<= 5.00%` | PASS |
