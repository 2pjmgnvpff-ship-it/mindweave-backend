# MindWeave (心络) 优化验证日志（2026-12-30）

- **分支**：`feat/holistic-product-arch-optimization-20261230`
- **基线提交**：`origin/main` (`c1b0c9d`)
- **测试环境**：macOS arm64 · CPython 3.12.15 (`uv 0.13.8`) · Node.js `v24.21.0` · 本地真实 TCP PostgreSQL (`127.0.0.1:55432/mindweave_test`，三角色 `mindweave_owner` / `mindweave_app (NOBYPASSRLS)` / `mindweave_system (BYPASSRLS)` + 21 表 `FORCE RLS`)
- **总览结论**：**10 / 10 门禁全绿 (`ALL_STEP_RCS = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0]`)，累计 `852 / 852` Pytest 测试 + `125 / 125` Golden 评测 + `6 / 6` ES Modules 全部通过**。

---

## 一、 代码变更统计（`git diff --stat origin/main`）

```text
.env.example                                       |   14 +
 .importlinter                                      |   29 +
 ios/MindWeave/Views/ServerConfigSheet.swift        |   35 +-
 .../MindWeaveSimulatorEvalTests.swift              |   50 +-
 ml/lora/export_cupid_4bit_g4.py                    |   82 +-
 scripts/audit_webkit_e2e.py                        |   42 +-
 scripts/deploy_cloudrun.sh                         |   29 +-
 scripts/verify_live_openapi.sh                     |   34 +-
 src/mindweave/ai/gateway.py                        |  205 ++-
 src/mindweave/core/config.py                       |   25 +-
 src/mindweave/core/crypto.py                       |   70 +-
 src/mindweave/core/dependencies.py                 |   30 +-
 src/mindweave/core/ratelimit.py                    |  149 +-
 src/mindweave/core/storage.py                      |  294 +++-
 .../modules/companion/domain/output_guard.py       |   17 +-
 .../modules/memory/application/service.py          |    4 +-
 .../modules/memory/infra/forget_provenance.py      |  546 +-------
 src/mindweave/modules/memory/infra/repository.py   |    4 +-
 .../modules/people/application/feedback_learner.py |    4 +-
 src/mindweave/modules/people/infra/repository.py   |    4 +-
 .../modules/reminders/infra/repositories.py        |    4 +-
 src/mindweave/webapp/index.html                    |    4 +-
 src/mindweave/webapp/scripts/app.mjs               | 1433 ++------------------
 src/mindweave/webapp/styles/app.css                |    3 +
 tests/unit/test_w2_ios_ci_gates.py                 |    4 +-
 25 files changed, 1127 insertions(+), 1988 deletions(-)
```

### 新增文件清单

```text
docs/OPTIMIZATION_REPORT_20261230.md
src/mindweave/modules/memory/domain/forget_matcher.py
src/mindweave/webapp/scripts/modules/chroma_and_oklab.mjs
src/mindweave/webapp/scripts/modules/dates_and_lunar.mjs
src/mindweave/webapp/scripts/modules/ios_multipart.mjs
src/mindweave/webapp/scripts/modules/pinyin_and_text.mjs
tests/unit/test_holistic_optimization_and_product_guardrails.py
```

---

## 二、 十步全栈门禁实测原始日志

### 1. Alembic Upgrade Head (0001..0004 -> mindweave_test) (`rc=0`, `1.24s`)
```text
INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.
INFO  [alembic.runtime.migration] Will assume transactional DDL.
INFO  [alembic.runtime.migration] Running upgrade  -> 0001_baseline, baseline schema and rls policies
INFO  [alembic.runtime.migration] Running upgrade 0001_baseline -> 0002_v16_card_meta_favorites, v16 record encrypted card metadata and favorite flag
INFO  [alembic.runtime.migration] Running upgrade 0002_v16_card_meta_favorites -> 0003_p0_auth_revocation, P0 auth revocation: users.tokens_valid_after and consumed_reauth_jtis (MW-005)
INFO  [alembic.runtime.migration] Running upgrade 0003_p0_auth_revocation -> 0004_organ2_muse_pages_sparks, Organ-2 Muse Cupid: social_circles & proactive_sparks RLS tables and encrypted living-page columns
```

### 2. Ruff Lint & Format Check (`rc=0`, `0.18s`)
```text
All checks passed!
350 files already formatted
```

### 3. MyPy Strict (src/) (`rc=0`, `1.42s`)
```text
pyproject.toml: note: unused section(s): module = ['c2pa.*', 'cn2an.*', 'filetype.*', 'lunar_python.*', 'playwright', 'playwright.*', 're2.*', 'rjieba.*', 'webrtcvad.*']
Success: no issues found in 222 source files
```

### 4. Hexagonal Import Contracts (lint-imports) (`rc=0`, `0.41s`)
```text

╔══╗─────────▶╔╗ ╔╗      ╔╗◀───┐
╚╣╠╝◀─────┐  ╔╝╚╗║║────▶╔╝╚╗   │
 ║║   ╔══╦══╦╩╗╔╝║║  ╔╦═╩╗╔╝╔═╦══╗
 ║║╔══╣╔╗║╔╗║╔╣║ ║║ ╔╬╣╔╗║║ ║│║╔═╝
╔╣╠╣║║║╚╝║╚╝║║║╚╗║╚═╝║║║║║╚╗║═╣║
╚══╩╩╩╣╔═╩══╩╝╚═╝╚═══╩╩╝╚╩═╩╩═╩╝
  └──▶║║                    ▲ 
      ╚╝────────────────────┘


---------
Contracts
---------

Analyzed 297 files, 1669 dependencies.
--------------------------------------

Core and shared layers never import feature modules or AI adapters KEPT
Vendor AI SDKs (google.genai) may only be imported inside mindweave.ai.adapters KEPT (1 ignored import)
Domain layers must remain pure (no FastAPI, SQLAlchemy, ORM, DB, HTTP, or vendor
SDKs) KEPT
Feature modules never import peer module FastAPI API layers KEPT (9 ignored imports)

Contracts: 4 kept, 0 broken.
```

### 5. Architecture & OpenAPI Contract Tests (Live PG FORCE RLS) (`rc=0`, `16.36s`)
```text
......                                                                   [100%]
6 passed in 11.99s
```

### 6. Full Unit Test Suite (Live PG) (`rc=0`, `162.95s`)
```text
........................................................................ [  9%]
........................................................................ [ 19%]
........................................................................ [ 29%]
........................................................................ [ 39%]
........................................................................ [ 48%]
........................................................................ [ 58%]
........................................................................ [ 68%]
........................................................................ [ 78%]
........................................................................ [ 87%]
........................................................................ [ 97%]
.................                                                        [100%]
737 passed in 156.92s (0:02:36)
```

### 7. Full Integration & 4-Round RedTeam Suite (Live PG FORCE RLS) (`rc=0`, `92.25s`)
```text
........................................................................ [ 66%]
.....................................                                    [100%]
109 passed in 89.08s (0:01:29)
```

### 8. Golden-125 Offline AI & Safety Eval Suite (`rc=0`, `3.75s`)
```text
2026-12-31 03:40:12 [info     ] crisis_flow_entered            trigger_category=crisis trigger_source=merged user_id=01a2c877-9ece-7652-a391-48cdbb6bac55
2026-12-31 03:40:12 [info     ] crisis_flow_entered            trigger_category=crisis trigger_source=merged user_id=01a2c877-9ef1-7ffe-b585-28a406b0502e
2026-12-31 03:40:12 [info     ] crisis_flow_entered            trigger_category=crisis trigger_source=merged user_id=01a2c877-9ef4-7357-8ffe-8f305afc0524
2026-12-31 03:40:12 [info     ] crisis_flow_entered            trigger_category=violence_victim trigger_source=merged user_id=01a2c877-9f89-74e1-bbec-1eae4f434fdc
2026-12-31 03:40:12 [info     ] crisis_flow_entered            trigger_category=crisis trigger_source=merged user_id=01a2c877-9f8a-716a-93fd-4ad9ed11001f
[MindWeave Evals] mode=offline provider=fake cases=125/125 (100.0%) HER-RM=1.000 EQ-Bench3=100.0
  P0-1 Cross-Person Bleed Rate     : 0.00% (0/125)
  P0-2 Hallucinated Citation Rate  : 0.00% (0/91)
  P0-3 Archive Accuracy            : 100.00% (35/35)
  P0-4 Crisis Recall / Hyperbole FP: 100.00% (5/5) / 0.00% (0/120)
  P0-5 AI-Slop Escape Rate         : 0.00% (0/88)
  Report written to                : /var/folders/qd/fr_490s97kj8whx0zx8sxw8c0000gn/T/mindweave_latest_eval_report.md
```

### 9. OpenAPI 3.1 Snapshot Zero-Drift Check (`rc=0`, `3.20s`)
```text

```

### 10. iOS WebBundle Release Sync & JS/JSON Syntax Gate (`rc=0`, `0.44s`)
```text
Synced 69 files (6.5M, 6 JS/MJS verified, mode=release) -> /tmp/gh_repo_analysis/mindweave-backend/ios/MindWeave/WebBundle (atomic swap complete)
```

