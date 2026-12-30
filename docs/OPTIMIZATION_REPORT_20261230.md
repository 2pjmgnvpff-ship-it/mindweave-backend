# MindWeave (心络) 全栈地毯式精细优化报告（2026-12-30）

- **优化分支**：`feat/holistic-product-arch-optimization-20261230`（基于 `main@c1b0c9d` / `v1.2.0-organ2-20261229`）
- **核心原则**：严守心络产品设计思维（隐私至上、低摩擦情感心流、三态箭矢心理边界、银盾绝对零泄露、36 条 iOS 26 / WebKit 体验红线、界面零开发术语外露），广泛参考 GitHub 成熟开源项目（MIT / Apache-2.0 洁净室吸收）完成端到端重构与加固。
- **实测结论**：**10/10 全栈门禁全部通过**（`852/852` 单元/架构/契约/集成及 4 轮红队测试在真实 PostgreSQL 21 表 `FORCE RLS` 下全绿，`Golden-125` 离线评测 `125/125`，`MyPy Strict` 222 文件零错误，`Ruff` 350 文件全绿，`lint-imports` 4/4 六边形契约全绿，`iOS Release WebBundle` 69 文件 / 6.5 MB 原子同步校验通过）。完整实测输出见 [`docs/logs/OPTIMIZATION_VERIFICATION_LOG_20261230.md`](./logs/OPTIMIZATION_VERIFICATION_LOG_20261230.md)。

---

## 一、 开源项目最佳实践调研与洁净室吸收清单

| 技术域 | 参考开源项目（GitHub） | 吸收落地的核心设计思想 |
| :--- | :--- | :--- |
| **信封加密与盲索引内存归零** | `paragonie/ciphersweet`、`garaguv/KMIPKit`、`felixchaos/byok-vault`、`radumarias/zeroize-python` | 盲索引子密钥以可变 `bytearray` 与 DEK 同步缓存并在驱逐/注销时原地归零；缓存按 `(user_id, kek_id)` 严格校验防止密钥轮换期跨 KEK 误命中；多 KEK 轮换环实现零停机平滑迁移 |
| **零外部 SDK 异步加密对象存储** | `Dodoseek/PlummyKnowledge`（ADR-0022）、`KatrielMoses/voidaccess`、`anywhere-labs/Agents-Anywhere` | 拒绝引入 80MB+ 重型 `boto3/aioboto3`，基于已有 `httpx` + Python 标准库 `hmac/hashlib` 实现纯异步 AWS SigV4 客户端 AEAD 密文存储，一套适配 GCS S3 Interop / Supabase S3 / MinIO / M6 阿里云 OSS |
| **无 Redis 分布式限流与零 PII** | `mostafa891/tokencask`、`hirad121/pg-rate-limiter`、`bluetape4k/bluetape-go` | 采用 PostgreSQL 单次原子 `INSERT ... ON CONFLICT DO UPDATE` UNLOGGED 令牌桶 + 内存 LRU 空闲优先回收的保险降级限流器；所有客户端 IP 经 `BLAKE2b` 单向匿名哈希，落实铁律 I10 |
| **大模型停止准则与中文去机味** | `huggingface/transformers#46519`、`marswjf/stop-slop-zh`、`wanght0921/zh-anti-slop` | 绕开字节级 BPE 分词器上内置 `StopStringCriteria` 的碎片漏检问题，采用解码后缀级停止准则在首个 `</atem:function_calls>` 立停；遵循 `chat: minimal` 分场景策略，仅剥离客服式寒暄抬头、100% 保留朋友口语温度 |
| **模块化单体与零打包前端架构** | `deadislove/fastapi-modular-monolith-template`、`NastMz/vanilla-spa`、`juggler-ai/juggler`、`juliocarneiro/salve-css` | `import-linter` 新增跨模块 API 隔离契约；零构建器拆分原生 ES Modules（所写即所发，原生兼容 `WKURLSchemeHandler` 与 `node --check`）；声明 CSS `@layer` 级联栈并固化全量 `:hover` 媒体查询防粘连门禁 |

---

## 二、 四波次精细优化变更明细

### Wave A：P0 模型发布门禁解封、W4A16 截断修复与对话去机味（Phase 1）
1. **修复 Organ-2 Gate 7（`golden_125 = 60/125`）协议错配根因**（`src/mindweave/ai/gateway.py`）：
   - **根因定位**：`Golden-125` 中 `34` 条抽取（走 Fake）+ `5` 条危机熔断 + `21` 条免查库对话 = `60` 通过；其余 `65` 条事实型伴聊在单步无沙盒调用 `generate_companion_reply()` 下，微调后的 `mw-cupid-v22-lora` 仍自发发出 `<atem:function_calls>`，但 `run_companion_agent_turn` 因 `sandbox is None` 直接跳出循环导致解析崩盘。
   - **改造内容**：新增零数据库依赖的 `_build_ephemeral_payload_sandbox()`。第 0 轮保持原有 `tools=[]` 与无 `response_format` 请求（100% 兼容所有既有单测与协议契约）；一旦模型自发输出工具调用且 `user_text` 为空，按需从 `CompanionChatInput.confirmed_facts` / `referenced_materials` 在内存中即时合成受 `SentinelTaintTracker` 保护的只读沙盒执行检索，回填 `<atem:function_results>` 并附 `force_user_channel_prefill=True` + `json_schema` 触发第 1 轮收口。
2. **根治 W4A16 量化烟测第 5 轮 512-token 空跑截断 `invalid`**（`ml/lora/export_cupid_4bit_g4.py`）：
   - 新增防 BPE 字节碎片漏检的 `_build_atem_stopping_criteria_list()` 与确定性 `truncate_atem_first_turn_output()`，在首个闭合 `</atem:function_calls>`、EOS 标记或 `<|channel|>user ... <|end|>` 处即时停机截断，杜绝贪心解码越界伪造第二轮未闭合标签。
3. **落地 `chat: minimal` 去 AI 客服套话抬头**（`src/mindweave/modules/companion/domain/output_guard.py`）：
   - 在 `sanitize_text()` 中新增 `_CHATBOT_THROAT_CLEARING_PREFIX_RE`，仅当剥离后仍有充足实质正文（`>= 4` 字符）时，精准移除 `