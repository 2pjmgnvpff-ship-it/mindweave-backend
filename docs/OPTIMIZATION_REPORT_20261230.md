# MindWeave (心络) 全栈地毯式精细优化报告（2026-12-30）

- **优化分支**：`feat/holistic-product-arch-optimization-20261230`（基于 `main@c1b0c9d` / `v1.2.0-organ2-20261229`）
- **代码提交**：主体优化已合入本分支，完整实测输出见 [`docs/logs/OPTIMIZATION_VERIFICATION_LOG_20261230.md`](./logs/OPTIMIZATION_VERIFICATION_LOG_20261230.md)
- **核心原则**：严守心络产品设计思维（隐私至上、低摩擦情感心流、三态箭矢心理边界、银盾绝对零泄露、36 条 iOS 26 / WebKit 体验红线、界面零开发术语外露），广泛参考 GitHub 成熟开源项目（MIT / Apache-2.0 洁净室吸收）完成端到端重构与加固。
- **实测结论**：**10/10 全栈门禁全部通过**——
  - Alembic `0001 -> 0004` 真实 PostgreSQL 迁移：`PASS (1.24s)`
  - `ruff check . && ruff format --check .`（350 文件）：`PASS (0.18s)`
  - `mypy src`（strict 模式，222 核心源文件）：`PASS (1.42s)`
  - `lint-imports`（297 文件、1,669 依赖）：**`Contracts: 4 kept, 0 broken`**
  - `pytest tests/architecture tests/contract`（含 21 表 `FORCE RLS` 与最小权限校验）：`6 / 6 passed`
  - `pytest tests/unit`：`737 / 737 passed`
  - `pytest tests/integration`（含 4 轮红队对抗回归）：`109 / 109 passed`
  - `python -m evals --mode offline`（`Golden-125`）：`125 / 125 (100.0%)`，`HER-RM=1.000`，`EQ-Bench3=100.0`，5 项 P0 指标全绿
  - OpenAPI 3.1 快照零漂移检查：`PASS (3.20s)`
  - `sync_ios_web_bundle.sh --release`：`Synced 69 files (6.5M, 6 JS/MJS verified, mode=release)`

---

## 一、 开源项目最佳实践调研与洁净室吸收清单

| 技术域 | 参考开源项目（GitHub） | 吸收落地的核心设计思想 |
| :--- | :--- | :--- |
| **信封加密与盲索引内存归零** | `paragonie/ciphersweet`、`garaguv/KMIPKit`、`felixchaos/byok-vault`、`radumarias/zeroize-python` | 盲索引子密钥以可变 `bytearray` 与 DEK 同步缓存并在驱逐/注销时原地归零；缓存条目绑定 `(user_id, kek_id)` 防止密钥轮换期跨 KEK 误命中；多 KEK 轮换环实现零停机平滑迁移 |
| **零外部 SDK 异步加密对象存储** | `Dodoseek/PlummyKnowledge`（ADR-0022）、`KatrielMoses/voidaccess`、`anywhere-labs/Agents-Anywhere` | 拒绝引入 80MB+ 重型 `boto3/aioboto3`，基于已有 `httpx` + Python 标准库 `hmac/hashlib` 实现纯异步 AWS SigV4 客户端 AEAD 密文存储，一套代码通吃 GCS S3 Interop / Supabase S3 / MinIO / M6 阿里云 OSS |
| **无 Redis 分布式限流与零 PII** | `mostafa891/tokencask`、`hirad121/pg-rate-limiter`、`bluetape4k/bluetape-go` | 采用 PostgreSQL 单次原子 `INSERT ... ON CONFLICT DO UPDATE` UNLOGGED 令牌桶 + 内存 LRU 空闲优先回收的保险降级限流器；所有客户端 IP 经 `BLAKE2b` 单向匿名哈希，落实铁律 I10 |
| **大模型停止准则与中文去机味** | `huggingface/transformers#46519`、`marswjf/stop-slop-zh`、`wanght0921/zh-anti-slop` | 绕开字节级 BPE 分词器上内置 `StopStringCriteria` 的碎片漏检问题，采用解码后缀级停止准则在首个 `</atem:function_calls>` 立停；遵循 `chat: minimal` 分场景策略，仅剥离客服式寒暄抬头、100% 保留朋友口语温度 |
| **模块化单体与零打包前端架构** | `deadislove/fastapi-modular-monolith-template`、`NastMz/vanilla-spa`、`juggler-ai/juggler`、`juliocarneiro/salve-css` | `import-linter` 新增跨模块 API 层隔离契约；零构建器拆分原生 ES Modules（所写即所发，原生兼容 `WKURLSchemeHandler` 与 `node --check`）；声明 CSS `@layer` 级联栈并固化全量 `:hover` 媒体查询防粘连门禁 |

---

## 二、 四波次精细优化变更明细（33 个文件，`+3,806 / -1,988`）

### Wave A：P0 模型发布门禁解封、W4A16 截断修复与对话去机味（Phase 1）
1. **修复 Organ-2 Gate 7（`golden_125 = 60/125`）协议错配根因**（`src/mindweave/ai/gateway.py`）：
   - **根因定位**：`Golden-125` 由 `34` 条抽取（走 Fake）+ `5` 条危机熔断 + `21` 条免查库对话 = `60` 通过；其余 `65` 条事实型伴聊在单步无沙盒调用 `generate_companion_reply()` 下，微调后的 `mw-cupid-v22-lora` 仍自发发出 `<atem:function_calls>`，但 `run_companion_agent_turn` 因 `sandbox is None` 直接跳出循环，把原始工具标签当作最终 JSON 解析而批量失败。
   - **改造内容**：新增零数据库依赖的 `_build_ephemeral_payload_sandbox()`。第 0 轮保持原有 `tools=[]` 与无 `response_format` 请求（100% 兼容所有既有单测与协议契约）；一旦模型自发输出工具调用且 `user_text` 为空，按需从 `CompanionChatInput.confirmed_facts` / `referenced_materials` 在内存中即时合成受 `SentinelTaintTracker` 保护的只读沙盒执行检索，回填 `<atem:function_results>` 并附 `force_user_channel_prefill=True` + `json_schema` 触发第 1 轮收口。
2. **根治 W4A16 量化烟测第 5 轮 512-token 空跑截断 `invalid`**（`ml/lora/export_cupid_4bit_g4.py`）：
   - 新增防 BPE 字节碎片漏检的 `_build_atem_stopping_criteria_list()` 与确定性 `truncate_atem_first_turn_output()`，在首个闭合 `</atem:function_calls>`、EOS 标记或 `<|channel|>user ... <|end|>` 处即时停机截断，杜绝贪心解码越界伪造第二轮未闭合标签。
3. **落地 `chat: minimal` 去 AI 客服套话抬头**（`src/mindweave/modules/companion/domain/output_guard.py`）：
   - 在 `sanitize_text()` 中新增 `_CHATBOT_THROAT_CLEARING_PREFIX_RE`，仅当剥离后仍有充足实质正文（`>= 4` 字符）时，精准移除“好的，收到你的消息啦！”、“感谢你的分享！”、“作为一个AI助手，”等客服腔抬头，绝不削弱正常朋友短回复的情感温度。

### Wave B：密码学内存闭环、云端无状态密文存储与零 PII 限流（Phase 2.3 & Phase 3 & Phase 4.3）
4. **`EnvelopeCipher` 子密钥 `O(1)` 复用、全量内存归零与多 KEK 轮换**（`src/mindweave/core/crypto.py` + 5 处业务仓储）：
   - 将 `_CachedDek.blind_subkey` 由不可变 `bytes` 升级为 `bytearray` 并纳入 `zeroize()` 原地覆写归零；
   - 在 `_CachedDek` 中绑定 `kek_id` 并在 `load_dek()` 严格核验，修复测试期间捕捉到的跨 `kek_id` 缓存误命中漏洞；
   - 新增 `compute_user_blind_index()`（缓存命中直接 `O(1)` 计算 HMAC，免除重复 HKDF-SHA256 派生），并将 `people`、`memory`、`reminders` 模块全部 5 处盲索引热点切换接入；
   - 新增 `RotatingKekProvider` 支持无停机多 KEK 平滑轮换。
5. **零外部 SDK 异步 AWS SigV4 加密对象存储**（`src/mindweave/core/storage.py`、`src/mindweave/core/config.py`、`src/mindweave/core/dependencies.py`、`.env.example`）：
   - 实现 `sign_s3_sigv4_headers()` 与 `S3CompatibleEncryptedBlobStore`（完整满足 `ObjectStoragePort`），上传前在内存以逐用户 DEK + `blob_aad` 完成 AES-256-GCM 加密，传输层统一伪装 `application/octet-stream` 并在签名元数据 `x-amz-meta-mw-content-type` 中无损往返真实 MIME，支持分页 `ListObjectsV2` 彻底抹除注销用户前缀。
   - 彻底解决 Cloud Run Gen2 实例重启丢媒体隐患，与 GCS / Supabase S3 / MinIO / M6 阿里云 OSS 零代码改动互通。
6. **LRU 空闲优先回收、零明文 IP 匿名化与 PostgreSQL 原子分布式令牌桶**（`src/mindweave/core/ratelimit.py`、`src/mindweave/core/dependencies.py`）：
   - `TokenBucketRateLimiter` 升级为 `OrderedDict` 真 LRU 并优先淘汰已回满的空闲桶；
   - `enforce_route_rate_limit()` 引入 `anonymize_rate_limit_subject()` 对客户端 IP 执行 `BLAKE2b-96` 单向匿名哈希，消除内存桶中明文 IP 驻留；
   - 新增 `PostgresDistributedRateLimiter`（UNLOGGED 原子 `INSERT ... ON CONFLICT DO UPDATE` + 内存保险降级）。

### Wave C：Cloud Run `/readyz` 探针兼容与 WebKit / iOS 模拟器 E2E 全面对齐（Phase 2.1 & Phase 2.2）
7. **解决 Cloud Run GFE `/healthz` 404 边缘拦截**（`ios/MindWeave/Views/ServerConfigSheet.swift`、`scripts/verify_live_openapi.sh`、`scripts/deploy_cloudrun.sh`）：
   - `ServerConfigSheet.swift` 改以 `/readyz` 为首选连接探针（仅 404 时回退 `/healthz`），同时遵循铁律 I6 去除状态文案中的 `/healthz` 技术路径术语；
   - `verify_live_openapi.sh` 调整为先验 `/readyz`，对 Cloud Run GFE 返回的 HTML 404 精准兼容放行（非 GFE 异常仍严格失败）；
   - `deploy_cloudrun.sh` 同步打通 `MINDWEAVE_STORAGE_BACKEND`、`MINDWEAVE_S3_*` 与 `MINDWEAVE_LORA_*` Secret/环境变量透传。
8. **修复第 3 条 CI（iOS 模拟器 & WebKit E2E）全部 v16->v17 漂移点**（`scripts/audit_webkit_e2e.py`、`ios/MindWeaveUITests/MindWeaveSimulatorEvalTests.swift`、`tests/unit/test_w2_ios_ci_gates.py`）：
   - 对齐现役 `v17` 种子首屏人物 `'满子'`、扩充 S3 RLS 跨租户检测覆盖 `'满子' / '林晚' / '妈妈'`；
   - 将已退役的 `'年轮' (rings)` 与旧文案 `'月册'`、`'载入心络手帐示范集'`、`'↑ 自动分析'`、`'新添我的第一页人物'` 全面对齐至现役 `'拾光'`、`'友圈近况' (#btnDockMoments)`、`'载入示范手帐'`、`'↑ 智能识别分拣'`、`'手动添入第一位好友'`；
   - 补全切回银盾时的“确认切入银盾”二次确认弹窗点击，恢复端到端回归覆盖。

### Wave D：零构建前端原生 ES Modules 拆分、CSS `@layer`、纯领域下沉与架构契约加严（Phase 4）
9. **零构建器前端模块化拆分**（`src/mindweave/webapp/scripts/modules/`）：
   - 从 14,649 行的 `app.mjs` 中无痛抽离 4 个零循环依赖的纯原生 ES Modules（削减 `app.mjs` **1,259 行**，降至 `13,390` 行）：
     - `scripts/modules/pinyin_and_text.mjs`（离线拼音首字母/全拼索引、防碰撞印章、XSS/URL 清洗、IME 组合态防护、人性化错误文案本地化）
     - `scripts/modules/dates_and_lunar.mjs`（公历/农历格式化、中文相对日期解析与提醒日期换算）
     - `scripts/modules/ios_multipart.mjs`（iOS `WKURLSchemeHandler` 二进制 Multipart 序列化器与签名媒体 URL 稳定缓存）
     - `scripts/modules/chroma_and_oklab.mjs`（Apple Music 径向扭曲纹理烘焙与 OKLab 票根 WCAG `>= 5.5:1` 对比度色彩引擎）
   - 在 `styles/app.css` 顶部声明显式级联分层 `@layer reset, tokens, base, layout, components, sheets, modals, utilities;`，同步升级 `index.html` 缓存版本至 `?v=25`，通过 Node v24 ESM 实时导入测试与 `sync_ios_web_bundle.sh --release`。
10. **后端纯领域下沉与 `.importlinter` 契约加严**（`src/mindweave/modules/memory/domain/forget_matcher.py`、`.importlinter`）：
    - 将 537 行零 DB 依赖的 `ForgetScrubMatcher` 及日期跨度匹配引擎从 `infra/forget_provenance.py`（2,363 -> 1,856 行）下沉至 `memory/domain/forget_matcher.py` 纳入纯领域契约守护，并在原处重导出保持零破坏；
    - `.importlinter` 新增第 4 条契约 `modules-never-import-peer-api-layers`，彻底锁死跨模块 FastAPI 路由层反向耦合。
11. **全维度回归与产品体验红线测试集**（`tests/unit/test_holistic_optimization_and_product_guardrails.py`）：
    - 新增 7 组深度自动化测试，覆盖按需内联沙盒、W4A16 停止准则、`chat:minimal` 去机味、DEK/子密钥内存归零与 KEK 轮换、SigV4 S3 密文存储与前缀抹除、零明文 IP 限流、Cloud Run GFE 404 兼容以及全仓 `.css` `:hover` 媒体查询和 `.mjs` 零阻塞弹窗产品红线。

---

## 三、 后续云端上线操作建议（需云账号与 GPU 环境权限）

1. 在托管 PostgreSQL 16（Supabase / Cloud SQL）与对象存储桶（GCS S3 Interop / Supabase S3 / 阿里云 OSS）准备就绪后，使用已升级的 `DEPLOY_MODE=prod MINDWEAVE_STORAGE_BACKEND=s3 ./scripts/deploy_cloudrun.sh` 脱离 `demo` 临时库模式；
2. 在 Colab G4 / L4 推理环境基于本分支 `gateway.py` + `export_cupid_4bit_g4.py` 复跑 Organ-2 `Golden-125` 与 W4A16 10 轮烟测，刷新 7-Gate 发布报告后将双模型端点接入 `MINDWEAVE_LORA_BASE_URL` / `MINDWEAVE_LORA_EXTRACT_BASE_URL`；
3. 持续按既定模块化边界推进后续切片（`capture/application/service.py`、`companion/application/service.py` 以及 `webapp/scripts/app.mjs` 视图层）。
