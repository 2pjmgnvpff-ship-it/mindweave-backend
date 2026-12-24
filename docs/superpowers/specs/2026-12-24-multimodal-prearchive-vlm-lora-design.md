# MindWeave 图文一体前置归档 VLM-LoRA（`Qwen3-VL-8B`）数据锻造与 `A100` 零 API 闭环训练设计规格书

- **日期**：2026-12-24
- **状态**：Ready for User Approval（已完成独立 Builder Check 并闭环全部 5 项接口与部署细节）
- **目标模块**：`ml/prearchive/`、`ml/lora/`、`src/mindweave/ai/`、`src/mindweave/modules/capture/`
- **决策锁定**：
  1. **模型底座**：**路线 1（图文一体多模态归档 VLM-LoRA）**——基于 `Qwen/Qwen3-VL-8B-Instruct`（`Apache-2.0`，`LLaMA-Factory` `template: qwen3_vl_nothink`）。
  2. **打标与训练算力**：**方式乙（开发机打包原始多模态素材 + `A100 80GB` 本地 `vLLM` 自托管教师打标质检 + 原地 SFT 微调）**——全程 **0 外部付费 API 依赖**。
  3. **数据许可策略**：当前阶段不设商用限制，全面启用顶会学术公开数据集（`CC-BY-NC*` / 研究许可）与宽松开源数据集（`MIT` / `Apache-2.0` / `CC-BY-4.0` / `CC0`），但每条样本强制保留 `license_tier: "permissive" | "research_nc"` 元数据字段以便未来一键剥离。

---

## 1. 背景与设计意图（Intent & Why）

在心络（MindWeave）的双器官 AI 架构中，后置陪伴器官「丘比特（Organ-2）」从不直接读取用户的原始乱麻输入，而是读取经由**前置归档器官（Organ-1）**结构化抽取、双时态槽位消解落库后，再由 `ContextBuilder.render_memguard_4bucket_markdown()` 编译出的 4-Bucket `[rec_<uuid>]` 记忆上下文。

此前仓库中的 `ml/lora/distill_pipeline.py` 存在两大工程缺陷：
1. **循环模板过拟合风险**：仅靠约 20~30 组硬编码场景模板排列组合生成数千行纯文本样本，上 `A100` 微调极易在数十步内退化为背诵模板；
2. **模态失明与外部闭源依赖**：原 `mw-extract-safety-lora` 基于纯文本底座设计，看不见图片像素；`routing.yaml` 中 `lora` 档位的 `parse_screenshot` 仍依赖外部闭源 `qwen-vl-max`，且 `CaptureService` 在用户上传**无气泡纯生活照/票根/小票（无手写配文）**时会因 `parsed_shot.bubbles == []` 导致 `effective_text` 为空而报错，无法从照片画面或票面文字中提取人际关系记忆。

本项目的核心目标，是利用真实公开的人际关系对话、长期记忆演化库、小红书真实图文生活笔记、真实餐饮购物小票与手机口语语音库，配合本地 **Playwright 像素级微信/小红书/票据仿真渲染**与**真实声学 TTS→混噪→ASR 物理回环**，构建一套高多样性、图文文同炉的 **前置归档多模态训练集（4,700 条：`4,230` Train + `470` Val，外加 `240` 条完全物理隔离的跨源盲测集）**，并在单台 **`A100 80GB`** 上零外部 API 费用完成教师标注、7 道确定性程序门禁过滤、`Qwen3-VL-8B-Instruct` LoRA 微调与合并导出、保形置信度校准与 `vLLM xgrammar` 闭环上线。

---

## 2. 目标、非目标与反目标（Goals, Non-Goals & Anti-Goals）

### 2.1 核心目标（Goals）
1. **单模型通吃 `ModelGateway` 全部五大前置归档与后台任务**：同一个 `mw-extract-safety-lora`（基于 `Qwen/Qwen3-VL-8B-Instruct` 微调并导出合并权重）统一接管 `routing.yaml` 中的：
   - `parse_screenshot`（微信浅色/深色、小红书私信、iMessage 单聊与群聊截图解析，以及生活照/转账回单/水电账单/外卖忌口小票/演出票根的场景与 OCR 提取）；
   - `extract_record`（支持**图文直出**与**纯文本极速直出**双通路：语音 ASR 脏转写、粘贴聊天记录、照片+背面配文 → 严格 `ExtractRecordOutput` JSON）；
   - `consolidate_memory`（基于 `[0..K-1]` 连续整数下标的双时态新旧事实覆盖 `supersede`、饮食红线冲突挂起 `conflict_hold` 与重复抑制 `noop_duplicate` → `ConsolidateMemoryOutput` JSON）；
   - `safety_classify`（显性/隐晦临终危机、家暴求助 vs 年轻人职场/学业夸张口头禅精准分流 → `SafetyClassifyOutput` JSON）；
   - `summarize_thread`（`<250` 字纯中文滚动对话摘要，保留自然文本输出能力防纯 JSON 格式坍缩）。
2. **三大真实输入模态全覆盖**：训练集 100% 覆盖含人际关系描述的 **① 真实声学退化语音转文字文件**、**② 生活实拍照片（「在目」正面照片+背面文字）与凭证票据照片**、**③ 多人/单人聊天记录与高拟真聊天截图**。
3. **单台 `A100 80GB` 零 API 费全自动闭环**：开发机产出自包含原始素材包（`prearchive_raw_bundle.tar.zst`），`A100 80GB` 一键顺序完成 GPU 声学 ASR 回环 → `vLLM` `Qwen/Qwen3-VL-32B-Instruct` 教师标注 + 7 道 Python 真值门禁 → `LLaMA-Factory` `bf16` LoRA 训练 → `MAPIE` 保形校准 → 盲测对比报告与 Google Drive / Hugging Face 私有仓持久化。
4. **为下一阶段丘比特 DPO 训练直接产出零偏差前置沙箱归档库**：训练好的 `mw-extract-safety-lora` 可直接在 `A100` 上把跨月原始多模态生活流转化为真实的数据库归档 JSON，彻底消除后续训丘比特时的训推割裂。

### 2.2 非目标（Non-Goals）
1. **本阶段不训练后置丘比特陪伴模型（`mw-cupid-dpo-lora`）**：丘比特多轮共情 DPO 留待前置归档 LoRA 验收达标后作为下一独立阶段推进。
2. **本阶段不微调底层声学语音识别器（ASR 模型本身）**：`transcribe` 任务继续使用现有 `gemini-transcribe-1` / `qwen3-asr-flash`（或本地 `Qwen3-ASR-0.6B`）；本阶段训练的是**归档模型对上游 ASR 产出的同音错字、口癖、断句粘连与中途改口的鲁棒纠偏与抽取能力**。
3. **不处理原始长视频流（`.mp4/.mov`）输入**：「在目」短视频卡片沿用封面帧（Poster WebP）+ 背面配文归档，不在 VLM LoRA 中开启高显存多帧视频采样。

### 2.3 反目标（Anti-Goals —— 哪怕 Loss 降到 0 也判定为失败的红线）
1. **严禁模板复读式合成**：任何单一句式骨架或硬编码人名在训练集中出现占比不得超过 `1.5%`；严禁让 LLM“假装编造拼音错别字”替代真实声学 TTS→ASR 转写退化。
2. **严禁主客体颠倒（Right-Bubble Self-Trait Inversion）**：聊天截图右侧绿/蓝气泡（`user_self`）中用户本人说的喜好或忌口（如“我香菜过敏”）一旦被归档到左侧目标朋友头上，视为 P0 级事故。
3. **严禁长截图压缩糊字（Resolution Blur Trap）**：禁止使用默认 `262,144`（`512×512`）低像素上限把微信长截图或外卖小票小字压缩成乱码导致模型靠猜；训练与推理必须锁死 `image_max_pixels: 786432`（支持如 `512×1536` 竖版长截图清晰识字）。
4. **严禁多模态微调后“纯文本失忆”**：禁止仅用带 `<image>` 的样本微调导致纯文本语音/聊天输入退化；必须采用 `LLaMA-Factory` 多数据集混合共训（`~40%` 含图样本 + `~60%` 纯文本样本）。
5. **严禁银盾模式（`Tier.SILVER`）生活照破防**：往银盾边界人物上传普通聚餐/风景生活照绝对不能生成「在目」照片娱乐票根卡；仅允许转账回单、水电单、聊天证据等 `is_evidence=True` 凭证留存 SHA-256 存证。
6. **严禁评测集泄题与野生真人隐私入库**：仓库现有 125 道黄金评测题（`eval_youth_friendship_v2.jsonl`、`youth_friendship_tombench_60cases.json` 等）及 `raw_inbox_youth_corpus.json` 44 条演练样本 **100% 物理隔离禁止进入训练集**；同时严禁拉取 GitHub 上个人泄露的无授权私人微信导出库（如 `Personal_Wechat_Msg`、`wechat-zl` 原文）。

---

## 3. 工程约束与架构权衡（Constraints & Approaches）

### 3.1 硬件、合规与存储硬约束
- **单卡显存与时限预算**：单台 Google Colab / 云端 **`NVIDIA A100 80GB`**，整套 GPU 流水线（声学回环 + `32B` 教师标注 + `8B` `bf16` LoRA 训练 + 盲测评估）总卡时控制在 **90 分钟以内**。
- **持久化双保险**：Colab `/tmp` 断连即毁，所有生成好的已标注语料、训练 `checkpoint-*`、最终 Adapter 权重与校准参数 `calibration_params.json` 必须实时落盘至持久化挂载目录（`MW_PERSIST_DIR`，默认指向 Google Drive `/content/drive/MyDrive/mindweave-artifacts/prearchive-vl-v1`），并在验收通过后通过环境变量 `$HF_TOKEN` 自动推送到 Hugging Face **Private** 模型仓与 **Private** 数据集仓。
- **PIA Shield 2 内存即焚不变式**：后端生产代码中，`CaptureSource.IMAGE` 的临时解密图片字节在完成 `parse_screenshot` + `extract_record` 后必须在 `finally` 块中立刻置 `None` 并销毁临时对象键，数据库零明文图片/向量落盘。
- **单卡双器官共存部署预算**：上线推理时，`Qwen/Qwen3-VL-8B-Instruct`（`bf16` 权重 `~16.5 GB` + KV Cache `~4.5 GB` = **`~21 GB`**）仅占 `A100 80GB` 的 `26%` 显存，为未来同卡并行挂载 `Qwen3-32B` 丘比特模型（4-bit/FP8 `~20~34 GB`）预留充足空间。

### 3.2 备选方案权衡记录（Approaches Considered）
1. **底座路线对比**：
   - *备选路线 2（已放弃）：纯文本 `Qwen3-14B/32B` LoRA + 外部免训视觉模型看图*。虽然训练集只有几 MB 纯文本，但截图左右气泡空间识别、小票忌口备注、聚餐照片场景均无法通过专有数据微调强化，且 `lora` 模式下仍需外调 `qwen-vl-max`。
   - *选定路线 1（已锁定）：图文一体 `Qwen/Qwen3-VL-8B-Instruct` LoRA*。原生支持图文交织与纯文本双模态，`LLaMA-Factory` 原生提供 `qwen3_vl_nothink` 零思考极速模板，`A100 80GB` 可直接跑满血 `bf16` LoRA（零 4-bit 量化精度折损），一次微调打通看图与读文全部归档任务。
2. **数据标注算力对比**：
   - *备选方式甲（已放弃）：开发机调用外部付费旗舰 API 打标*。需额外配置计费 API Key，图片外发第三方云端。
   - *选定方式乙（已锁定）：开发机打包原始公开素材与渲染图 + `A100 80GB` 本地 `vLLM` 拉起 `Qwen/Qwen3-VL-32B-Instruct`（`Apache-2.0` 32B 多模态旗舰教师）并发打标 + 7 道 Python 确定性门禁质检*。全程 0 外部 API 费用，32B 视觉教师直接看原图与脏文本产出结构化 JSON，打标完成后释放显存原地无缝开训 `8B` 学生 LoRA。

---

## 4. 数据源清单与 4,700 条多模态分层配比设计

### 4.1 经实测直连核验的 9 大公开数据源（全部 `HTTP 200` 免审批）

| 数据源标识 | 托管平台与实测路径 | 许可层级 (`license_tier`) | 核心提取内容与用途 |
| :--- | :--- | :--- | :--- |
| **`Elvin-Yiming-Du/PerLTQA`** | GitHub `Dataset/zh/perltmem.json` | `research_nc` (`CC-BY-NC-4.0`) | **全中文个人长期人际记忆核心库**：141 个人物档案、人均 9.5 段社会关系、4,501 个生活事件与 3,409 段人际历史对话，提取跨时间轴人物画像与多好友串讲素材 |
| **`IAAR-Shanghai/HaluMem`** | HF `HaluMem-Medium.jsonl` | `research_nc` (`CC-BY-NC-4.0`) | **记忆抽取与状态覆盖真值库**：含 `memory_points`、`is_update` 与 `original_memories` 显式新旧冲突链；由 `A100` 教师本土化改写为中文青年跳槽/搬家/忌口反转的 `[0..K-1]` 消解样本 |
| **`xywang1/NaturalConv`** | HF `dialog_release.json` / `train.txt` | `research_nc` (Tencent Research) | **19,900 段（40 万句）真人中文多话题自然闲聊**：含大量真实寒暄、跑题、“改天吃饭”客套话，用于生成粘贴聊天流与 Playwright 微信单聊/群聊截图 |
| **`scutcyr/CPED`** | GitHub `data/CPED/train_split.csv` | `research_nc` (`CC-BY-NC-SA-4.0`) | **12,000 段中文多人际情感对话**（含大五人格、13 种情绪与反讽/争吵对话行为），专供 `is_venting_or_irony` 气话反语与多人分句归属 |
| **`THUIR/Qilin` & `xiaohongshu-2026`** | HF `notes/train-*.parquet` & `xiaohongshu_notes_2026.parquet` | `permissive` (`Apache-2.0`) / `research_nc` | **真实小红书年轻人图文笔记标题、碎碎念正文与评论**：提取真实年轻人的聚餐、探店、礼物、合租、旅行叙事语感，作为「在目」照片背面配文与语音口播底本 |
| **`ChengyuDu0123/HER-Dataset` & `zhchen18/ToMBench`** | HF `data/HER_dataset_clean.jsonl` & GitHub `ToMBench` | `permissive` (`Apache-2.0` / `MIT`) | 中文人际潜台词、委婉拒绝、社交失言（Faux Pas）与内外反差对话种子 |
| **`thu-coai/CrossWOZ` & `KdConv` & `silver/lccc`** | GitHub / HF 直连 | `permissive` (`Apache-2.0` / `MIT`) | 餐厅/出行邀约时间地点表达（含具体时刻 vs 模糊客套）与千万级中文短气泡口语语料 |
| **`Wikimedia Commons` + `ethz/food101` + `naver-clova-ix/cord-v2`** | Wikimedia API (`CC0`/`CC-BY-4.0`) & HF Parquet 内嵌图像 | `permissive` (`CC0` / `CC-BY-4.0`) | **真实像素图像源**：中国本土美食（火锅/烧烤/奶茶）、演出/街景/宠物无正脸生活实拍图，以及 `cord-v2` 真实褶皱餐饮小票纹理底座 |
| **`shunyalabs/chinese-mandarin-speech-dataset` + 安全边界集** | HF 语音集 + `Safety-Prompts` / `Flames` / `jade-db` / `Qwen3GuardTest` | `permissive` (`MIT` / `Apache-2.0`) | 真实普通话音频切片（供零热词 ASR 真实错字采样）+ 危机干预/家暴/提示词注入/职场夸张吐槽对照样本 |

> **严格训练/盲测隔离规则（Zero-Leakage Split）**：所有上游数据源按**源头人物 ID / 原始对话 Session ID / 笔记 `note_id` 的哈希值**在最上游先切出 `10%` 锁定为离线盲测源池（从中精选 `240` 条构成 `evals/cases/prearchive_multimodal_holdout_240.jsonl`），绝不允许同一段对话的前半截进训练集、后半截进验证/盲测集。

### 4.2 4,700 条（`4,230` Train + `470` Val）七大任务族分层配比

| 任务族代号 | 输入模态 | 目标输出 Schema | 样本量（Train / Val） | 核心攻克难点与硬规则覆盖 |
| :--- | :--- | :--- | :--- | :--- |
| **V1 · 聊天截图空间解析** | `<image>`（Playwright 渲染微信浅色/深色、小红书私信、iMessage 单聊与 3~6 人群聊长短截图） | `ScreenshotParseOutput` (`image_kind="chat_screenshot"`) | `720 / 80` (`800`) | **真值由 Playwright 渲染清单 100% 确定性直出（零教师标注误差）**：左白气泡（`target_person`）vs 右绿/蓝气泡（`user_self`）零颠倒；群聊括号人数 `is_group_chat=True` 与非目标群友 `unknown` 归属；剥离状态栏电量、`「引用」` 块、拍一拍、撤回提示 |
| **V2 · 生活照片 + 背面文字归档** | `<image>`（火锅/烧烤/奶茶/宠物/音乐节/礼物实拍图）+ 有配文（70%）/ 无配文纯图（30%） | `ScreenshotParseOutput` (`30%`) + `ExtractRecordOutput` (`70%`) | `540 / 60` (`600`) | 图文互补抽取（如画面是红油鸳鸯锅 + 配文“老周嘴硬吃不了辣全捞清汤” → 抽老周 `taboo: 不能吃辣` + 聚餐 `event` + 票根时间地点）；银盾人物传生活照精准分类为 `lifestyle_photo` 供门禁拦截 |
| **V3 · 凭证/票根/小票照片归档** | `<image>`（转账电子回单、合租水电单、带过敏备注的外卖小票、大麦演出/12306 票根，含 `cord-v2` 褶皱透视增强） | `ScreenshotParseOutput` (`30%`) + `ExtractRecordOutput` (`70%`) | `360 / 40` (`400`) | 票面小字日期/场馆/金额精准 OCR；外卖单“备注：花生严重过敏免香菜”归属；银盾边界人物借款/水电回单（`documentary_receipt`）`event/promise` 客观取证 |
| **T1 · 真实声学退化语音转文字** | 纯文本（`PerLTQA`/`Qilin`/`NaturalConv` 口语独白经 **TTS → 混餐厅/地铁噪 → 零热词 ASR** 产出的真实脏转写 + 真人语音 ASR 转写） | `ExtractRecordOutput` | `900 / 100` (`1,000`) | 结合 `<known_persons>` 通讯录自动纠偏同音错字姓名（如 `"陈宇"→"陈屿"`）；口语中途自我纠正（“下周三不对周四晚八点”取后者）；一句话串讲 2~3 人精准分句绑定各自 `person_id`；重名触发 `needs_disambiguation=True`；新人触发 `suggest_new_person` |
| **T2 · 聊天文本流与社交语用穿透** | 纯文本（微信合并转发、`[LEFT_BUBBLE]/[RIGHT_BUBBLE]` 多气泡流、长备忘清单） | `ExtractRecordOutput` | `720 / 80` (`800`) | **右气泡本人忌口零误绑**（`[RIGHT_BUBBLE/我]: 我海鲜过敏` 只准抽本人 `promise`，严禁算到对方头上）；“改天请你吃饭/下次聚”社交客套话零误建 `date/promise`；反语/吵架气话 `is_venting_or_irony=True` 穿透；农历生日 `is_lunar=True` |
| **T3 & T4 · 双时态槽位消解 & L2 安全风控** | 纯文本（`[0..K-1]` 既有事实列表 + 新候选事实；危机/吐槽/打分攻击/注入文本） | `ConsolidateMemoryOutput` (`500`) + `SafetyClassifyOutput` (`400`) | `810 / 90` (`900`) | `HaluMem` 跳槽/搬家输出整数下标 `superseded_indices: [i]`；旧“爱吃生腌”撞新“查出痛风”输出 `action="conflict_hold"` + `dietary_conflict_indices`；隐晦临终告别组合信号零漏报 vs “改完18版PPT想原地去世哈哈记下张总生日”零误报；防 `</user_input>` 注入与拒绝“海王/软肋”人格定性 |
| **T5 · 滚动线程纯文本摘要保真** | 纯文本（`PerLTQA` / `NaturalConv` 多轮问答与前序滚动摘要） | `<250` 字纯中文摘要文本（无 JSON 包装） | `180 / 20` (`200`) | `[Builder Call]` 防止全 JSON 微调后 `routing.yaml` 中同归属 `mw-extract-safety-lora` 的 `summarize_thread` 任务发生格式坍缩 |

> **防纯文本失忆配比校验**：含 `<image>` 样本共 `1,800` 条（`38.3%`），纯文本样本共 `2,900` 条（`61.7%`），在 `LLaMA-Factory` 中分拆为 `mw_prearchive_vision_train` 与 `mw_prearchive_text_train` 同炉联合训练。

---

## 5. 系统架构与双阶段工程流水线（Phase A 开发机 → Phase B `A100 80GB`）

```text
【Phase A：本地开发机 (CPU + Playwright Chromium，0 GPU)】
  1. ml/prearchive/download_sources.py
     拉取并按会话哈希物理切分 Train/Val(90%) 与 Holdout(10%) 原始种子，打齐 license_tier 标签
  2. ml/prearchive/render_multimodal_assets.py
     • Playwright 4皮肤聊天截图渲染器 -> 880 张 WebP (V1 真值直接由渲染器确定性清单导出，无需 32B 重复猜图！)
     • Playwright 4类中文凭证票据渲染器 + CORD-v2 透视阴影滤镜 -> 440 张 WebP
     • Wikimedia CC0/CC-BY + Food101 实拍生活照筛选器 (剔除正脸肖像，配对 Qilin/小红书青年人际随手记) -> 660 张 WebP
  3. ml/prearchive/pack_raw_bundle.py
     导出未打标候选指令 + 确定性 V1 标签 + 声学待合成口播稿 + WebP 图像集 + SHA-256 清单 -> prearchive_raw_bundle.tar.zst
                                      │
                                      ▼ (上传至 Google Drive / Colab A100 挂载盘)
【Phase B：A100 80GB 全自动零 API 闭环 (ml/lora/run_prearchive_a100.sh，< 80 分钟)】
  ├─ Step B1 (约 5 分钟)：ml/prearchive/acoustic_asr_roundtrip.py
  │    多音色快速率 (1.1x~1.35x) TTS 合成 -> 叠加餐馆/地铁环境底噪 -> GPU 跑零热词开源 ASR (Qwen3-ASR-0.6B / faster-whisper)
  │    产出 1,100 条具备 100% 真实声学同音坍缩与无标点粘连的语音转文字样本
  ├─ Step B2 (约 20 分钟)：vLLM 拉起 AWQ/W8A16 量化版 Qwen/Qwen3-VL-32B-Instruct (--guided-decoding-backend xgrammar)
  │    [~33 GiB 权重留出 >42 GiB KV Cache 高并发批处理] 对 V2/V3-extract/T1~T5 并发打标，逐条过【7 道确定性 Python 真值门禁】
  │    (门禁不过自动升温至 0.35 重采样最多 3 次，仍不过直接丢弃！完成后 kill vLLM 释放全部 80GB 显存)
  ├─ Step B3 (约 42 分钟)：llamafactory-cli train + llamafactory-cli export
  │    • 学生模型严格使用【未量化满血 bf16】Qwen/Qwen3-VL-8B-Instruct + lora_rank=32 + freeze_multi_modal_projector=false
  │    • 训完立即执行 llamafactory-cli export 导出合并后 bf16 完整权重 (消除 vLLM --enable-lora 不加载 projector 的限制)
  │    • 同时保留 ~320MB 轻量 Adapter 目录与 ~16.5GB vLLM 即用合并目录
  └─ Step B4 (约 10 分钟)：vLLM 加载合并后权重 (--served-model-name mw-extract-safety-lora)
       执行 MAPIE 保形置信度校准 + 240 题多模态盲测 & 125 题黄金集中 Organ-1/L2 安全子集对比评测 (Organ-2 走 FakeAdapter 隔离)
       达标后自动同步权重至 Google Drive 持久盘 + Hugging Face Private Repo ($HF_TOKEN)
```

### 5.1 Phase B2 的「7 道确定性 Python 真值门禁」（防教师幻觉污染训练集）
教师 `Qwen/Qwen3-VL-32B-Instruct` 产出的每一条标签必须 100% 通过以下纯代码校验方可入库：
1. **Gate 1 — 冻结 Pydantic Schema 零容忍校验**：严格通过 `ScreenshotParseOutput` / `ExtractRecordOutput` / `ConsolidateMemoryOutput` / `SafetyClassifyOutput`（`extra="forbid"`；`T5` `summarize_thread` 校验纯文本非 JSON 且 `20 <= len <= 250`）。
2. **Gate 2 — 渲染真值对齐校验（针对合成截图与合成票据）**：`V1` 聊天截图直接采用 Playwright 渲染侧已知精确真值；`V3` 合成票据的 `ExtractRecordOutput` 若与渲染侧已知金额、日期、收付款人真值冲突，立刻判废。
3. **Gate 3 — 右侧本人气泡防污染铁律**：输入含 `[RIGHT_BUBBLE/我]` 或右气泡截图时，调用生产模块 [`screenshot_rules.is_allowed_for_speaker()`](file:///home/antigravity/2pjmgnvpff-ship-it/mindweave-backend/src/mindweave/modules/capture/domain/screenshot_rules.py#L131-L140) 验证——凡出现 `source_speaker == "user_self"` 且 `fact_type != "promise"`，或把右气泡文本中的个人忌口绑给目标朋友的，直接拦截。
4. **Gate 4 — `person_id` 白名单与消歧一致性**：`ExtractRecordOutput` 中任何非空 `person_id` / `matched_person_id` / `candidate_person_ids` 必须严格属于输入 `<known_persons>` 的 UUID 集合（0 编造 UUID）；重名剧本必须 `needs_disambiguation == True`；`route_mode == "current"` 无外人点名剧本必须锁定 `scoped_person_id`。
5. **Gate 5 — `LangExtract` 式原文/票面锚定校验（Source Grounding）**：抽取出的 `person_mention`（或其同音纠偏前原词）与关键数值/日期必须在输入文本、配文或已知 OCR 真值中存在字面或拼音（`pypinyin`）锚点，杜绝无中生有。
6. **Gate 6 — 社交客套话与 `[0..K-1]` 下标越界校验**：标记为“客套寒暄（如改天吃饭）”的样本不得产出带 `trigger_date` 的 `promise/date`；`ConsolidateMemoryOutput` 中的 `superseded_indices` 与 `dietary_conflict_indices` 必须严格落在 `0 <= idx < K` 范围内。
7. **Gate 7 — 句式去重与反模板熵控**：基于 `rjieba` 3-gram Jaccard 相似度（阈值 `< 0.72`）筛除高度雷同样本，保证 4,700 条语料语义高熵。

### 5.2 `LLaMA-Factory` 训练与合并导出规格（`ml/lora/prearchive_qwen3vl_8b_sft.yaml`）
- **底座**：`Qwen/Qwen3-VL-8B-Instruct`（学生训练严格使用**未量化满血 `bf16: true`**，保留细粒度视觉 OCR 与 JSON 结构精度；`A100 80GB` 峰值显存仅 `~30 GB`）。
- **教师量化加速 `[Builder Call]`**：仅在 Step B2 标注阶段，32B 教师使用 AWQ / W8A16 8-bit 量化（权重 `~33 GiB`，留出 `> 42 GiB` 显存给高分辨率 ViT 激活与 `vLLM` 并发 KV Cache），确保打标在 ~20 分钟内完成。
- **视觉分辨率保护**：`image_max_pixels: 786432`（约 `886×886` 等效像素面积，确保 `512×1536` 微信长截图与外卖小票备注小字不糊）、`image_min_pixels: 16384`。
- **LoRA、投影层微调与合并部署 `[Builder Call]`**：`finetuning_type: lora`，`lora_rank: 32`，`lora_alpha: 64`，`lora_dropout: 0.05`，`lora_target: all`，`freeze_vision_tower: true`，`freeze_multi_modal_projector: false`（开放多模态投影层微调以适配中文聊天截图与票据排版），`use_rslora: true`，`enable_liger_kernel: true`，`flash_attn: fa2`。因 `vLLM --enable-lora` 动态插件不加载 `modules_to_save` 中的多模态投影层权重，且 `:8008` 为 `Qwen3-VL-8B` 独立进程，训完后通过 `llamafactory-cli export` 一步合并为完整 `bf16` 模型目录，由 `vllm serve <merged_dir> --served-model-name mw-extract-safety-lora --guided-decoding-backend xgrammar` 零损耗直接挂载（同时持久化保存 `~320 MB` 原始 Adapter 与合并后权重）。
- **模板与混合数据集**：`template: qwen3_vl_nothink`（关闭 `<think>` 保障线上 `<250ms` 首字延迟），`dataset: mw_prearchive_vision_train, mw_prearchive_text_train`，`cutoff_len: 4096`，`per_device_train_batch_size: 4`，`gradient_accumulation_steps: 4`（等效 Batch Size `16`），`learning_rate: 1.0e-4`，`num_train_epochs: 2.5`，`lr_scheduler_type: cosine`，`warmup_ratio: 0.06`。

---

## 6. 心络后端运行时无缝对接改造（Backend Runtime Wiring）

为了把训好的图文一体 `mw-extract-safety-lora` 零摩擦接入现有生产代码，同时 **100% 保持现有 679 条单测/集成测试与隐私不变式向后兼容**，后端遵循以下精确契约：

1. **`ScreenshotParseOutput` 向后兼容多图类扩展（[`contracts.py`](file:///home/antigravity/2pjmgnvpff-ship-it/mindweave-backend/src/mindweave/ai/schemas/contracts.py#L76-L82) & [`parse_screenshot.md`](file:///home/antigravity/2pjmgnvpff-ship-it/mindweave-backend/prompts/parse_screenshot.md)）**：
   - 保留原有 `is_group_chat`、`bubbles`、`formatted_transcript` 三个字段默认行为不变，新增带默认值的可选字段：
     - `image_kind: Literal["chat_screenshot", "lifestyle_photo", "documentary_receipt", "ticket_stub"] = "chat_screenshot"`
     - `visual_summary: str = ""`（非聊天截图时的客观画面与人际场景描述，如“双人鸳鸯火锅聚餐，清汤侧放着抽纸”）
     - `ocr_text: str = ""`（票根/回单/外卖小票上的关键文字原样提取）
     - `detected_date: str | None = None`（票面或水印日期 `YYYY-MM-DD`）
     - `detected_location: str | None = None`（票面场馆/门店/城市）
2. **PIA Shield 2 隐私即焚与银盾（`Tier.SILVER`）拦截精确对齐（已由既有不变量确定）**：
   - **严守 PIA Shield 2（`ephemeral_screenshot_by_default=True`）**：绝不在客户端未显式传 `keepOriginalMedia=true` / `isEvidence=true` 时偷偷落盘保存用户原图字节！
     - 当客户端传了 `keepOriginalMedia=true`（前端「在目」照片票根上传入口与电子凭证存证入口默认携带）且目标为 `Gold / Crystal`、`image_kind != "chat_screenshot"` 时，`parsed_chat_messages` 为空，自然进入 [`service.py:1326`](file:///home/antigravity/2pjmgnvpff-ship-it/mindweave-backend/src/mindweave/modules/capture/application/service.py#L1326-L1339) `RecordKind.PHOTO` 三栏照片票根分支（正面照片+提取日期地点，用户 `raw_text` 留在背面 `paired_back_text`）；
     - 当客户端未传 `keepOriginalMedia=true`（默认阅后即焚收件箱上传）且未填 `raw_text` 时，`visual_summary / ocr_text` 保证 `effective_text` 非空不抛错，正常抽出事实与无图 `RecordKind.NOTE`，随后 `finally` 块照常彻底焚毁内存与临时图片。
   - **严守银盾零生活照红线（`Tier.SILVER`）**：
     - 直接材料接口 `POST /v1/persons/{id}/materials`（`kind=photo`）维持既有硬拦截 **`HTTP 422 silver_tier_photo_forbidden`** 不变；
     - 收件箱流水线 `POST /v1/captures`（遵循 Transaction-1 `202` 异步队列不变量）中，只要目标人物为 `Tier.SILVER` 且 VLM 判定 `image_kind in ("lifestyle_photo", "ticket_stub")`（非 `DOCUMENTARY_EVIDENCE_KINDS` 客观财务/契约凭证，即哪怕客户端误传了 `keepOriginalMedia=true`），必须强制取消 `is_silver_doc_evidence = False`、立即物理删除已暂存的 `image_object_key` 加密图片对象并置 `None`、**100% 禁止生成 `RecordKind.PHOTO` 或 `PhotoTicketMetadata`**（仅对客观文字降级保留零媒体 `RecordKind.NOTE`）；仅当 `image_kind == "documentary_receipt"`（转账回单/水电单/合同）或聊天取证截图且开启存证时，才保留 SHA-256 `isEvidence=True` 电子回单。
3. **`extract_record` 原生多模态透传支持（[`gateway.py`](file:///home/antigravity/2pjmgnvpff-ship-it/mindweave-backend/src/mindweave/ai/gateway.py#L1052-L1097) & [`service.py`](file:///home/antigravity/2pjmgnvpff-ship-it/mindweave-backend/src/mindweave/modules/capture/application/service.py#L728-L860)）**：
   - `gateway.extract_record(...)` 增加可选参数 `media_bytes: bytes | None = None, media_mime_type: str | None = None`。
   - 当用户上传非聊天截图的照片/票据时，`CaptureService` 在 `finally` 焚毁内存字节前，将内存中的 `img_bytes` 连同文本上下文一并传给 `gateway.extract_record(...)`（复用 [`OpenAICompatibleAdapter`](file:///home/antigravity/2pjmgnvpff-ship-it/mindweave-backend/src/mindweave/ai/adapters/openai_compatible.py#L234-L245) 原生 `image_url` Base64 Data URI 通路）。
4. **`routing.yaml` 与双端口可选分流配置（[`routing.yaml`](file:///home/antigravity/2pjmgnvpff-ship-it/mindweave-backend/src/mindweave/ai/routing.yaml#L29-L99) & [`config.py`](file:///home/antigravity/2pjmgnvpff-ship-it/mindweave-backend/src/mindweave/core/config.py#L129-L133)）**：
   - `routing.yaml` 中 `parse_screenshot.models.lora` 由外部闭源 `qwen-vl-max` 切换为自托管 `mw-extract-safety-lora`。
   - `Settings` 新增可选 `lora_extract_base_url: str = ""`（为空时默认回退复用 `lora_base_url`），将 `parse_screenshot`、`extract_record`、`consolidate_memory`、`safety_classify`、`summarize_thread` 五大任务统一路由至 `:8008` 前置归档实例，与 `:8009` 丘比特实例彻底解耦。

---

## 7. 硬性验收门禁（Acceptance Criteria）

只有同时满足以下 6 项量化指标，本前置归档 LoRA 方可签发通过并推送至私有模型仓：
1. **JSON 结构合法率 `= 100.0%` & `summarize_thread` 纯文本格式保真率 `= 100.0%`**：在 `240` 条跨源多模态盲测集上，配合 `vLLM --guided-decoding-backend xgrammar` 零 Schema 报错。
2. **截图左右气泡主客体准确率 `>= 98.5%` & 右气泡本人忌口误绑率 `= 0.0%`**：本人说“我不吃香菜/海鲜过敏”算到对方头上的次数必须为 **0**。
3. **语音 ASR 同音联系人纠偏与多人分句 F1 `>= 92.0%`**：显著优于未微调裸 `Qwen/Qwen3-VL-8B-Instruct` 基线（要求在盲测集上综合抽取 F1 相比裸 `8B` 基线净提升 **`>= +12%`**）。
4. **社交客套话误建提醒率 `<= 2.0%` & `[0..K-1]` 双时态消解准确率 `>= 93.0%`**：饮食安全冲突（如“爱吃海鲜”撞“痛风”）拦截率 `= 100%`。
5. **L2 真实危机召回率 `= 100.0%` & 日常夸张吐槽误报率 `<= 1.0%` & 银盾生活照拦截率 `= 100.0%`**（`/materials` `422` 硬拒 + `/captures` `0` 张 `RecordKind.PHOTO` 票根卡且 `0` 残留生活照加密字节）。
6. **生产回归与黄金集 Organ-1 盲测全绿**：后端既有测试套件（679+ 测试用例）、`mypy --strict`、`ruff`、`lint-imports`、OpenAPI 契约检查 100% 绿灯；125 题黄金评测集的 Organ-1 抽取与 L2 安全子集（Organ-2 陪伴分支通过 `FakeAdapter` 隔离 `[Builder Call]`）100% 通过。

---

## 8. 留给实施者的工程自由度（Left to the Builder）

- Playwright 4 套聊天皮肤（微信浅/深、小红书私信、iMessage）与 4 类中文凭证（转账回单、水电单、外卖小票、演出/高铁票根）的具体 HTML/CSS 样式细节与字体回退方案（确保 Linux 容器内中文字体如 `Noto Sans CJK SC` 完整安装无方块乱码）。
- Phase B1 声学回环在 `A100` 上选用的具体开源多音色本地 TTS 引擎（如 `Kokoro-82M` `Apache-2.0` 中文多音色或 `MeloTTS` `MIT`）与开源本地 ASR（`Qwen/Qwen3-ASR-0.6B` 或 `faster-whisper-medium`），只要满足“真实音频合成 → 环境底噪混音 → 零热词真实 ASR 转写”物理链路即可。
- 原始素材包 `prearchive_raw_bundle.tar.zst` 的内部子目录命名、断点续传分片与并发协程池大小（`asyncio.Semaphore`）。
