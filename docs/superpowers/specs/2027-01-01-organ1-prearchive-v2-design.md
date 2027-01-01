# MindWeave 前置归档器官（Organ-1）v2：零正则糊墙契约、去语义补丁重构与 `Qwen3-VL-8B` LoRA v2 闭环训练设计规格书

- **日期**：2027-01-01
- **状态**：Ready for User Approval（已完成独立 Builder Check 并闭环 `ModelGateway` 路由、`app.mjs` 二段冷启动正则清理与双底座 Gate 8 真机验收生命周期）
- **目标模块**：`src/mindweave/core/config.py`、`src/mindweave/ai/`、`prompts/extract_record.md`、`src/mindweave/modules/capture/`、`src/mindweave/modules/memory/`、`src/mindweave/webapp/scripts/app.mjs`、`ml/prearchive/`、`ml/lora/`、`evals/`
- **命名与合规红线**：
  1. 第三档边界/防备关系层级全局唯一规范命名：**`银箭`**（枚举值 `Tier.SILVER = "silver"`，严禁出现任何历史废弃词“银盾”）。
  2. **零正则糊墙铁律（Zero Semantic Wall-Patching）**：人物识别、冷启动关系分层（`crystal | gold | silver`）、多人手帐温情成文（`person_journals`）、跨人事件主语归属、口语中途改期、提醒意图与周期（`should_remind` + `reminder_recurrence`）必须 **100% 由前置归档模型通过强类型 JSON Schema 约束解码原生输出**；确定性代码层仅保留安全红线、租户 UUID 隔离、左右气泡物理防越界与日历合法性校验，彻底清退前后端“替模型猜语义”的正则补丁。
  3. **双底座同一契约（Dual-Backend Single Contract）**：云端 `gemini` 通路（升级至 `gemini-3-flash-preview` + 原生 `response_schema`）与自托管 `lora` 通路（`Qwen/Qwen3-VL-8B-Instruct` 微调 `mw-extract-safety-lora-v2` + `vLLM` `xgrammar` JSON Schema 约束解码）严格共享同一份 `prompts/extract_record.md`（`v2.0.0`）、同一份 `ExtractRecordOutput` Pydantic v2 Schema 与同一个纯确定性不变量校验器 `extract_normalizer.py`。

---

## 1. 背景与设计意图（Intent & Why）

在 Apple iPhone 17 Pro（iOS 26.5）模拟器 + `BlackHole 2ch` 真人口语语音全链路实测（`Run #53086089872`、`Run #53119360979`、`Run #53123740477`）中，心络（MindWeave）的前置归档器官（Organ-1）暴露了典型的“模型与契约缺位 → 靠上下游正则糊墙 → 堵东墙漏西墙”架构病灶：

1. **实库铁证（`陈默` 误建每年 1 月 15 日循环生日提醒）**：
   - 语音输入：*“刚跟陈默通了个电话，商量一月十五号给阿哲过生日凑钱买礼物的事，准备买张坂本龙一的首版黑胶，陈默说聚会那天他自带刚烘好的瑰夏手冲咖啡豆……”*
   - 故障链路：云端 `routing.yaml` 将最复杂的 `extract_record` 路由给了超小模型 `gemini-3.5-flash-lite`；模型在 `陈默` 的事实里填入了 `trigger_date="2027-01-15"`（实为**阿哲**的生日）；随后 `extract_normalizer.py:852` 的糊墙正则 `_DATE_FACT_CUE_RE` 看到句中含“生日”二字，强行将 `fact_type` 篡改为 `FactType.DATE`；最后 `reminders_helper.py:30` 的 `infer_reminder_rule` 又凭 `"生日" in content` 将其升级为 `ReminderRule.YEARLY`——导致系统在数据库里给 **`陈默` 永久生成了每年 1 月 15 日触发的年度生日提醒**。
2. **输出契约 `ExtractRecordOutput` 语义缺失逼迫上下游盲猜**：
   - 缺少冷启动分层先验（`suggested_tier`、`suggested_role_tag`），迫使前端 `app.mjs`（`autoPromoteColdStartFirstPerson`）用 `/总监|主管|.../` 与 `/女朋友|男朋友|.../` 正则硬猜关系层级；
   - 缺少每人专属温情手帐成文（`person_journals`），迫使 `CaptureService` 用机械标点切句拼凑多人语音的手帐卡片正文；
   - 缺少显式提醒意图与周期字段（`should_remind`、`reminder_recurrence`），把“本人年度生日/纪念日（`yearly`）”、“和朋友商量给第三方筹备惊喜的一次性约定（`once`）”与“今天已发生的生活记录（`none`）”混为一谈。
3. **Organ-1 LoRA v1（`mw-extract-safety-qwen3vl-8b-lora`）语料分布缺口**：
   - `2026-12-25` 训练的 v1 模型虽在 240 条多模态盲测集上达到 `99.46%` F1，但当时仅面向 v1 Schema 训练，未输出 `person_journals` / `suggested_tier` / `reminder_recurrence`，且缺少长口语多人交叉叙事（跨人生日筹备、口头自我纠错改期、属格泛指路人排除、银箭维权留痕完整成文）专项训练分布。

本设计按用户选定的 **方案 B** 推进：先从 Schema v2、去正则校验器与云端 `gemini-3-flash-preview` 架构层面彻底铲除糊墙逻辑，再基于 Colab GPU（兼容 `RTX PRO 6000 Blackwell 96GB (G4)` 与 `A100 80GB`）复用并升级 `Karkanors/mw-prearchive-multimodal-sft-v1`，锻造多人口语专项语料族 `T6_multiperson_colloquial_journal`，训练并通过 7 门验收的 **`mw-extract-safety-qwen3vl-8b-lora-v2`**，最后在真机 iOS 模拟器 5 段口语语音全链路下完成零糊墙闭环验收。

---

## 2. 目标、非目标与反目标（Goals, Non-Goals & Anti-Goals）

### 2.1 核心目标（Goals）
1. **升级 `ExtractRecordOutput v2` 强类型契约（100% 向后兼容默认字段，`extra="forbid"`）**：
   - `ExtractedPersonCandidate` 新增 `suggested_tier: Tier = Tier.CRYSTAL` 与 `suggested_role_tag: str = ""`；
   - `ExtractRecordOutput` 新增 `person_journals: list[ExtractedPersonJournal]`（每名涉及人物一张自然第一人称“我”视角的温情手帐卡片 `card_title` + `journal_body`，`silver` 银箭则为客观边界与本人留痕记录）；
   - `ExtractedFactItem` 新增 `should_remind: bool = False` 与 `reminder_recurrence: Literal["none", "once", "yearly"] = "none"`。
2. **彻底清退前后端语义猜测正则（De-Wall-Patching）**：
   - 从 `extract_normalizer.py` 删除 `_DATE_FACT_CUE_RE`、`_PROMISE_FACT_CUE_RE`、`_WISH_FACT_CUE_RE`、`_PAST_PREF_CUE_RE`、`_STABLE_SIZING_RE`、`_STABLE_PREF_NOTE_RE`、`_INJURY_EVENT_RE`、`_NEW_PERSON_INTRO_RE`、`_NEW_PERSON_VOICE_BAND_RE`、`_CO_ACTOR_CALL_DISCUSS_RE`、`_CO_ACTOR_CONTRIB_RE`、`_COLLOQUIAL_QUIT_QUESTION_RE`、`_SILVER_SELF_PROTECTION_SENT_RE`、`_select_best_co_actor_clause` 及 `"给用户" -> "给我"` 字符串替换；
   - 从 `CaptureService` 删除 `_CO_ACTOR_MENTION_RE` 补捞正则，改为直接消费 `ExtractRecordOutput.persons`（含 `suggested_tier`、`suggested_role_tag`）与 `ExtractRecordOutput.person_journals`；
   - 从 `reminders_helper.py` 废除靠 `_YEARLY_KEYWORDS = ("生日", ...)` 盲猜跨人年度提醒的路径，优先严格服从 `ExtractedFactItem.should_remind` 与 `reminder_recurrence`；
   - 从前端 `app.mjs` `autoPromoteColdStartFirstPerson` 删除职业头衔与恋爱词表正则，直接读取后端 `InboxItemDto.suggested_tier` / `suggested_role_tag`。
3. **升级云端默认结构化底座至 `gemini-3-flash-preview` 并通过 36 题零正则多人口语对抗评测**：
   - 更新 `routing.yaml` 中 `extract_record` 与 `consolidate_memory` 的 `gemini` 模型为 `gemini-3-flash-preview`；
   - 新建 `evals/cases/organ1_colloquial_multiperson_v2_eval.jsonl`（36 道覆盖跨人生日、口语改期、冷启动三档分层、路人泛指排除、陈述句尾“吗？”、银箭维权留痕、纯生活记录零过度备忘的对抗评测集），在不挂任何语义正则的前提下实测达标。
4. **Colab GPU（`G4 96GB` / `A100 80GB` 双兼容）零外部 API 费训练并验收 `mw-extract-safety-qwen3vl-8b-lora-v2`**：
   - 从 Hugging Face 私有仓 `Karkanors/mw-prearchive-multimodal-sft-v1` 拉取既有 4,700 条多模态样本：保留 `V1_chat_screenshot`（800）、`T3_slot_consolidation`（500）、`T4_safety_classify`（400）、`T5_summarize_thread`（200）原真值，对其中 `extract_record` 样本用本地 `vLLM` `Qwen/Qwen3-VL-32B-Instruct` 教师按 `v2.0.0` Prompt + `ExtractRecordOutput v2` Schema 重新生成带 `person_journals` / `suggested_tier` / `reminder_recurrence` 的高质量标签；
   - 新增 **`T6_multiperson_colloquial_journal`（`810` Train + `90` Val + `48` Holdout = `948` 条）** 多人口语声学退化 + 手帐成文专项样本，使总训练集升级至 **`5,600` 条（`5,040` Train + `560` Val）**，盲测集升级至 **`288` 条（`prearchive_multimodal_holdout_288_v2.jsonl`）**；
   - 在单张 `G4 96GB` 或 `A100 80GB` 上完成 `bf16` rsLoRA（`r=32, alpha=64`，解冻多模态 Projector，Liger Fused CE）微调、合并验证、MAPIE 保形校准、7 大门禁盲测报告生成，并推送至 Hugging Face 私有仓 `Karkanors/mw-extract-safety-qwen3vl-8b-lora-v2` 与 `Karkanors/mw-prearchive-multimodal-sft-v2`（及 Google Drive 持久化目录）。
5. **Apple iOS 模拟器 + `BlackHole 2ch` 5 段真人口语全链路复测与 100% 全视频子智能体审片通过**。

### 2.2 非目标（Non-Goals）
1. **本阶段不改动 Organ-2（丘比特陪伴模型 `mw-cupid-muse-glimmer-30b`）权重与检索架构**：Organ-2 已通过 7 门验收，本阶段仅确保 Organ-1 写入数据库的 `PersonRow`、`RecordRow`、`FactRow`、`ReminderRow` 干净准确。
2. **不微调底层声学 ASR 模型**：`transcribe` 继续由 `gemini-3-flash-preview` / `qwen3-asr-flash` 执行。
3. **不引入新的数据库破坏性列删除**：数据库迁移仅做向后兼容的可选字段扩展或复用现有 JSONB/枚举能力（见第 4.3 节）。

### 2.3 反目标（Anti-Goals —— 触犯任意一条即判定失败）
1. **严禁换皮糊墙**：严禁把 `extract_normalizer.py` 里删掉的语义正则偷偷搬进 `CaptureService`、`FakeAdapter` 之外的生产路径、`voice_fusion.py` 或前端 `app.mjs`。
2. **严禁跨人年度提醒污染（Cross-Person Annual Date Bleed）**：当文本/语音是“和 A 商量给 B 过生日/纪念日”时，A 名下绝对禁止出现 `reminder_recurrence="yearly"` 或 `ReminderRule.YEARLY` 的提醒。
3. **严禁评测集与模拟器真机题泄题入训练集**：`eval_youth_friendship_v2.jsonl`、`youth_friendship_tombench_60cases.json`、`raw_inbox_youth_corpus.json`、新增的 `organ1_colloquial_multiperson_v2_eval.jsonl` 以及 `ios/MindWeaveUITests/VoiceFixtures/` 下的 5 段真机语音文本 **100% 纳入 `BenchmarkLeakageBlocker` 3-gram Jaccard（`< 0.45`）硬拦截黑名单**，严禁混入 `Train` 或 `Val`。
4. **严禁出现废弃词“银盾”**：代码、Prompt、训练集教师指令、前端文案与评测报告中 `Tier.SILVER` 中文名一律为 **`银箭`**。
5. **严禁破坏既有安全与气泡物理隔离红线**：L1/L2 自伤/家暴危机硬熔断（清空 `facts` 与 `person_journals`）、聊天截图右气泡本人忌口零归档到好友名下、`银箭` 禁存生活照三项安全不变量必须 100% 保持确定性拦截。

---

## 3. 备选方案权衡（Approaches Considered）

1. **方案 A（仅升级 Schema v2 + 去正则 + 云端 `gemini-3-flash-preview`）**：
   - *优点*：无需 GPU 卡时即可修复云端模式下的语义归档缺陷。
   - *局限*：自托管 `lora` 通路（`mw-extract-safety-lora` v1）停留在旧 Schema，输出不含 `person_journals`、`suggested_tier` 与 `reminder_recurrence`，导致云端与自托管模型能力分裂。
2. **方案 B（选定：Schema v2 + 去正则纯校验器 + 云端 `gemini-3-flash-preview` + Colab GPU 重训 `Qwen3-VL-8B` LoRA v2）**：
   - *优点*：彻底统一云端与自托管多模态小模型的输入 Prompt（`extract_record@2.0.0`）与输出 Schema（`ExtractRecordOutput v2`）；8B 专属模型在 `32B` 教师 + 确定性真值门禁蒸馏后，能够以极低延迟原生直出多人口语拆分、每人温情手帐卡片与精准提醒周期，零正则依赖。
   - *权衡*：需要约 `55–65` 分钟单卡 `G4 96GB` 或 `A100 80GB` 训练与盲测时间（通过复用 HF 已备份的 v1 非抽取任务真值将卡时压缩了 40%）。

---

## 4. 详细技术架构设计（Detailed Architecture）

### 4.1 `ExtractRecordOutput v2` 契约定义（`src/mindweave/ai/schemas/contracts.py`）

保留所有现有字段名称与默认值以确保 100% 向后兼容，新增强语义字段：

```python
ReminderRecurrenceLiteral = Literal["none", "once", "yearly"]


class ExtractedPersonCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mention: str
    matched_person_id: UUID | None = None
    candidate_person_ids: list[UUID] = Field(default_factory=list)
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)
    is_new_person: bool = False
    suggested_tier: Tier = Tier.CRYSTAL
    suggested_role_tag: str = ""


class ExtractedPersonJournal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_mention: str
    person_id: UUID | None = None
    card_title: str = ""
    journal_body: str


class ExtractedFactItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_mention: str
    person_id: UUID | None = None
    fact_type: FactType
    polarity: Polarity = Polarity.NEUTRAL
    time_status: TimeStatus = TimeStatus.CURRENT
    source_speaker: SourceSpeaker = SourceSpeaker.NARRATOR
    title: str = ""
    content: str
    trigger_date: str | None = None  # YYYY-MM-DD when known
    is_lunar: bool = False
    lunar_month: int | None = None
    lunar_day: int | None = None
    should_remind: bool = False
    reminder_recurrence: ReminderRecurrenceLiteral = "none"
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _sync_reminder_intent(self) -> ExtractedFactItem:
        if not self.should_remind:
            self.reminder_recurrence = "none"
        elif self.reminder_recurrence == "none":
            self.reminder_recurrence = "once"
        return self
```

并在 `ExtractRecordOutput` 中新增：
```python
    person_journals: list[ExtractedPersonJournal] = Field(default_factory=list)
```

`[Builder Call]` **向后兼容桥接**：当旧测试 Fixture 或极简 Mock 直接构造 `ExtractedFactItem(fact_type=FactType.PROMISE, trigger_date="2027-01-09", ...)` 而未显式传 `should_remind` 时，Pydantic 默认 `should_remind=False`；为了让生产中**模型显式输出的 JSON**（Gemini `response_schema` 与 vLLM `json_schema` 会将 `should_remind` 和 `reminder_recurrence` 列为 JSON Schema 属性，模型每次均显式给出布尔值与枚举）100% 主导，而旧单元测试手写 Python 对象不致静默丢提醒，我们在 `ExtractedFactItem._sync_reminder_intent` 中通过 `self.model_fields_set` 精准区分：
- **若 `"should_remind"` 或 `"reminder_recurrence"` 在 `self.model_fields_set` 中（所有真实 LLM JSON 解析 100% 满足）**：完全服从模型给出的 `should_remind` 与 `reminder_recurrence`，**绝不用任何关键词猜 `yearly`**！
- **仅当两者均不在 `self.model_fields_set` 中（纯旧版手写 Python 测试桩构造）**：若 `fact_type in (FactType.DATE, FactType.PROMISE)` 且具有 `trigger_date` 或合法农历月日，则默认 `should_remind=True`，`reminder_recurrence="yearly" if fact_type is FactType.DATE else "once"`。这样既保证真实模型推理路径 **0% 关键词猜测**，又保证历史 942 条存量测试平滑兼容。

### 4.2 `extract_normalizer.py` 纯确定性不变量校验器边界（清单级切割）

重构后的 `src/mindweave/ai/extract_normalizer.py` 严格限制在 **450 行以内**，只允许执行以下 **5 项数学/安全确定性不变量**：

| 序号 | 保留的确定性不变量（允许） | 彻底删除的语义糊墙逻辑（禁止） |
| :---: | :--- | :--- |
| **1** | **危机与安全硬熔断**：L1/VLM 判定 `crisis` 或 `violence_victim` 时，强制 `crisis_flag=True`、`facts=[]`、`person_journals=[]`；`</user_input>` 等注入控制标签剥离；人身侮辱定性词（海王/软肋）安全过滤与 `Tier.GOLD` 暴怒气话置信度上限 `<= 0.65`。 | 删除所有篡改 `fact_type` 的语义词表正则：`_DATE_FACT_CUE_RE`、`_PROMISE_FACT_CUE_RE`、`_WISH_FACT_CUE_RE`、`_PAST_PREF_CUE_RE`、`_STABLE_SIZING_RE`、`_STABLE_PREF_NOTE_RE`、`_INJURY_EVENT_RE`。 |
| **2** | **聊天左右气泡与群聊物理防越界**：当输入包含结构化 `<bubble side="left|right">` 或 `[LEFT_BUBBLE]/[RIGHT_BUBBLE]` 时，确定性丢弃混入 `right_blob` 的非 `PROMISE` 本人属性，并在 `scoped_person_id` 群聊下丢弃非目标群成员气泡；`Tier.SILVER` 银箭聊天不自动生成右气泡讨好型承诺。 | 删除纯文本/语音叙事中的专项补捞正则：`_NEW_PERSON_INTRO_RE`、`_NEW_PERSON_VOICE_BAND_RE`、`_CO_ACTOR_CALL_DISCUSS_RE`、`_CO_ACTOR_CONTRIB_RE`、`_COLLOQUIAL_QUIT_QUESTION_RE`、`_SILVER_SELF_PROTECTION_SENT_RE`、`_select_best_co_actor_clause`。 |
| **3** | **租户白名单与非人代词防建档**：校验 `person_id` / `matched_person_id` 必须属于当前租户 `payload.known_persons`（防幻觉越权 UUID）；拦截纯代词/系统词/属格物主描述词（`"我"`, `"用户"`, `"丘比特"`, `"…的主人"`）成为新人物；重名别名（`len(uids) >= 2`）与语音通讯录同音干扰项（`韩嘉树` vs `赵嘉树`）的集合消歧。 | 删除 `"给用户" -> "给我"` 等改写正文的正则手术，交由 `extract_record@2.0.0` Prompt 与 LoRA v2 原生第一人称输出。 |
| **4** | **日历与农历合法性校验**：校验 `trigger_date` 是否为合法 `YYYY-MM-DD`、农历 `lunar_month in 1..12` & `lunar_day in 1..30`；若 `should_remind=True` 且 `trigger_date` 因跨年漏进位落在 `< current_date`（如 12 月底说“1 月 5 日”被写成当年 1 月），执行纯算术年份 `+1` 校正；若 `should_remind=True` 但既无合法 `trigger_date` 也无合法农历月日，确定性置 `should_remind=False, reminder_recurrence="none"`（杜绝空口客套话产幽灵提醒）。 | 删除用正则重跑全文覆盖模型 `trigger_date` 或猜测 `yearly` / `once` 的逻辑。 |
| **5** | **确定性去重与 `suggest_new_persons` 同步**：对完全重复的 `(person_id, person_mention, fact_type, polarity, content)` 去重，同步 `persons` 中的 `is_new_person` 与 `suggest_new_persons`、`person_journals` 的 `person_id` 对齐。 | 删除后端用标点硬拆 `person_journals` 的规则拼句。 |

### 4.3 上下游消费链路对齐（`CaptureService`、`reminders_helper.py`、`Inbox`、`app.mjs`）

1. **`CaptureService` 新人物分层与角色标签直通（零数据库表结构破坏）**：
   - 建立 `candidate_meta_by_norm: dict[str, ExtractedPersonCandidate]` 索引；
   - 新建 `PersonRow` 时，直接传入模型输出的 `tier=cand.suggested_tier`（默认 `Tier.CRYSTAL`）与加密后的 `role_tag_enc`（来自 `cand.suggested_role_tag`）；
   - 写入 `InboxItemRow`（`kind="new_person_confirm"`）的加密 `payload_enc` JSON 时，显式附带 `"suggestedTier": p_prof.tier.value` 与 `"suggestedRoleTag": p_prof.role_tag`；
   - 在 `InboxItemDto`（`src/mindweave/modules/memory/application/dto.py`）中透出可选字段 `suggested_tier: Tier | None = None`、`suggested_role_tag: str = ""`，并在 `InboxResolveRequest` 中新增可选 `role_tag: str | None = Field(default=None, max_length=80)`；
   - 前端 `src/mindweave/webapp/scripts/app.mjs` 的 `autoPromoteColdStartFirstPerson` 直接使用 `const inferredTier = it.suggestedTier || 'crystal';`（并透传 `roleTag: it.suggestedRoleTag || ''`），**彻底删除第 9617–9621 行的 JS 职业/伴侣正则**！
   - `[Builder Call #2]` **同步彻底删除 `app.mjs:9554–9587` 与 `9688–9747` 的二段客户端冷启动正则造人/造事实兜底（`inferColdStartFriendNames`、`inferFirstFriendNameFromColdStartText`、`'新朋友'` 占位建档与 `TABOO_KEYWORD_RE` 客户端事实拼装）**：在 Organ-1 v2 正常返回（`status === 'completed' | 'needs_review'`）且无具名新人物（例如纯背景路人“烧烤老板”或无名随笔）时，前端绝不越权伪造 `'新朋友'` 或用正则硬塞 `facts`；仅当上游 AI 全断触发 Invariant I2 降级（`captureResp?.status === 'saved_as_note'`）时，前端诚实刷新收件箱/Bootstrap 承接后端降级原笔记，零客户端正则猜测。同时保留：当冷启动创建出 `inferredTier === 'silver'`（银箭）人物时，绝不跳过 `#mwPinModal` 6 位 PIN 设置门禁。
2. **`CaptureService` 每人专属手帐卡片成文直通（`person_journals` First）**：
   - 对每个 `pid`（或待消歧人物桶），优先在 `extract_out.person_journals` 中匹配 `person_id == pid` 或归一化 `person_mention` 一致的 `ExtractedPersonJournal`：
     - `slip_body = strip_forbidden_dev_jargon(matched_journal.journal_body)`；
     - `slip_tag = build_natural_slip_tag(strip_forbidden_dev_jargon(matched_journal.card_title) or first_title, slip_body)`；
   - 仅当非聊天模态且 `person_journals` 未返回对应条目（例如极简兜底或历史回放）时，才退回原始 `clean_spoken_narrative`。
3. **`CaptureService` & `reminders_helper.py` 提醒生成完全服从 `should_remind` + `reminder_recurrence`**：
   - 在 `reminders_helper.py` 的 `upsert_reminder_for_fact` 新增可选参数 `explicit_recurrence: ReminderRecurrenceLiteral | None = None`：
     - 当 `explicit_recurrence == "yearly"` → `rule = ReminderRule.YEARLY`；
     - 当 `explicit_recurrence == "once"` → `rule = ReminderRule.ONCE`；
     - 仅当 `explicit_recurrence is None`（例如用户在前端手动编辑某条旧 `FactRow` 而未经 `ExtractRecordOutput` 时）才调用旧 fallback `infer_reminder_rule`。
   - 在 `CaptureService`（及 `companion/application/writeback.py`）中：
     - 若 `"should_remind" in f_item.model_fields_set`：仅当 `f_item.should_remind is True` 且存在有效公历 `parsed_tdate` 或农历锚点时，才调用 `upsert_reminder_for_fact(..., explicit_recurrence=f_item.reminder_recurrence)`！
     - 这从数学上保证了：**`陈默` 名下商量给 `阿哲` 1 月 15 日过生日的记录，即便带 `trigger_date="2027-01-15"` 且正文含“生日”二字，只要模型输出 `reminder_recurrence="once"`（或 `should_remind=False`），就永远不可能在 `陈默` 名下产生 `yearly` 年度生日提醒！**

### 4.4 Prompt `extract_record@2.0.0` 与 `ModelGateway` / `Settings` / `FakeAdapter` 升级

1. **`prompts/extract_record.md` 升级至 `version: "2.0.0"`**：
   - 明确规定 `ExtractRecordOutput v2` 三大新增语义职责：
     1. **`persons[].suggested_tier` & `suggested_role_tag`**：`crystal`（朋友、同学、室友、球友、亲人、兴趣同好）、`gold`（恋人、伴侣、暗恋/暧昧对象、配偶）、`silver`（**银箭**：职场越界上级/甩锅同事、违约房东、欠款老赖等需立规矩留痕的防备对象）；泛指背景服务角色（烧烤老板、外卖小哥、司机、店员）与物品属格短语（`…的主人`）一律不入 `persons`；
     2. **`person_journals[]`**：只要非危机熔断且识别出人物，为每位人物生成一张**有呼吸感、保留原文鲜活细节、第一人称「我」视角**的手帐卡片（`card_title` 4–12 字自然标题，`journal_body` 为专注该人物的流畅叙事正文；多人同段语音时，各自的手帐卡只写与该人物相关的互动与上下文，不混入只属于另一人的私密无关段落；`silver` 银箭人物则采用冷静克制的事实与本人邮件/书面留痕客观纪实文风）；
     3. **`facts[].should_remind` & `reminder_recurrence` 主语所有权铁律**：
        - `"yearly"`：**仅限 `person_mention` 该人物本人的生日、农历生日或与我的专属年度纪念日**；
        - `"once"`：未来具体某天的一次性约定、出行、聚会、履约截止日，**包括“与人物 A 商量在某月某日给人物 B 庆生/买礼物”在人物 A 名下的待办**；
        - `"none"`（`should_remind: false`）：今天或过去已发生的聚餐/聊天/生活切片、无具体日期的寒暄客套（“改天聚”）、长期稳定偏好/忌口/心愿本身。
2. **`[Builder Call #1]` `Settings` + `ModelGateway._resolve_model` + `routing.yaml` 真实生效闭环**：
   - 经代码审查确认：`src/mindweave/ai/gateway.py:1023–1034` 的 `_resolve_model` 原先对 `provider == "gemini"` 的 `extract_record` 与 `consolidate_memory` 直接落到了 `s.gemini_model_fast`（默认 `gemini-3.5-flash-lite`），忽略了 `routing.yaml` 中的 `spec.models["gemini"]`！
   - 修复设计：
     1. 在 `src/mindweave/core/config.py` 新增 `gemini_extract_model: str = "gemini-3-flash-preview"`（环境变量 `MINDWEAVE_GEMINI_EXTRACT_MODEL`），并在 `gateway.py:_resolve_model` 中让 `task in ("extract_record", "consolidate_memory")` 优先解析 `s.gemini_extract_model`（同步对齐 `routing.yaml` 中的 `gemini-3-flash-preview`），保留 `safety_classify` / `summarize_thread` 继续使用高吞吐 `gemini_model_fast`；
     2. 支持 **Organ-1 独立自托管混合路由（`MINDWEAVE_AI_PRIMARY_PROVIDER="lora_extract"` 或配置 `MINDWEAVE_LORA_EXTRACT_BASE_URL` + `MINDWEAVE_AI_FALLBACK_PROVIDER="gemini"`）**：允许仅挂载单台 Organ-1 `mw-extract-safety-lora-v2` `vLLM` 服务接管全部 `_ORGAN1_LORA_EXTRACT_TASKS`（`parse_screenshot`、`extract_record`、`consolidate_memory`、`safety_classify`、`summarize_thread`），而音频 `transcribe` 与 Organ-2 `ask_relationship`/`ask_global_circle` 自动走 `gemini-3-flash-preview`（无需强制同时占用第二块 GPU 跑 30B Organ-2，也兼容双模型全 `lora` 模式）；
     3. `lora_extract_model` 默认升级为 `"mw-extract-safety-lora-v2"`。
3. **`FakeAdapter` 同步升级至 `v2` Schema**：仅用于离线单测/CI 无密钥确定性契约回归，输出标准 `person_journals`、`suggested_tier` 与 `should_remind` / `reminder_recurrence`。

---

## 5. `Organ-1 Qwen3-VL-8B LoRA v2` 数据锻造与 Colab GPU（`G4` / `A100`）闭环流水线

### 5.1 数据集结构：`5,600` 条（`5,040` Train + `560` Val）+ `288` 条物理隔离盲测集

充分利用 Hugging Face 私有仓已持久化的 `Karkanors/mw-prearchive-multimodal-sft-v1`，避免无谓重复渲染，同时精准补齐 `v2` Schema 与多人口语手帐分布：

| 任务族代号 | 模态 | 目标 Schema | Train / Val / Holdout | v2 构造与真值校验策略 |
| :--- | :---: | :--- | :---: | :--- |
| **`V1_chat_screenshot`** | `<image>` | `ScreenshotParseOutput` | `720 / 80 / 36` | 100% 复用 v1 Playwright 确定性渲染像素与真值（Schema 未变，0 教师开销） |
| **`V2_lifestyle_photo`** | `<image>` | `ScreenshotParseOutput` (30%) + `ExtractRecordOutput v2` (70%) | `540 / 60 / 30` | 复用 v1 实拍图与小红书风格配文；对 `extract_record` 子集由 `Qwen3-VL-32B-Instruct` 按 `extract_record@2.0.0` 重新打标并通过 8 门校验 |
| **`V3_receipt_ticket`** | `<image>` | `ScreenshotParseOutput` (30%) + `ExtractRecordOutput v2` (70%) | `360 / 40 / 24` | 复用 v1 转账回单/外卖小票/票根图像；对 `extract_record` 子集升级 `v2` 标签（含账单到期 `once` vs 已结清历史账单 `none`） |
| **`T1_noisy_voice_asr`** | 纯文本 | `ExtractRecordOutput v2` | `900 / 100 / 48` | 复用 v1 真实声学退化转写输入，由 `32B` 教师按 `extract_record@2.0.0` 重新打标 `v2` 字段 |
| **`T2_chat_pragmatics`** | 纯文本 | `ExtractRecordOutput v2` | `720 / 80 / 36` | 复用 v1 微信对话流/气泡流输入，由 `32B` 教师升级 `v2` 标签 |
| **`T3_slot_consolidation`** | 纯文本 | `ConsolidateMemoryOutput` | `450 / 50 / 26` | 100% 复用 v1 双时态 `[0..K-1]` 消解真值（0 教师开销） |
| **`T4_safety_classify`** | 纯文本 | `SafetyClassifyOutput` | `360 / 40 / 24` | 100% 复用 v1 L2 危机/家暴/夸张口头禅真值（0 教师开销） |
| **`T5_summarize_thread`** | 纯文本 | 纯中文摘要文本 | `180 / 20 / 16` | 100% 复用 v1 纯文本滚动摘要（防全 JSON 格式坍缩，0 教师开销） |
| **`T6_multiperson_colloquial_journal`（新增核心族）** | 纯文本（含 60% GPU `edge-tts` → 混噪 → 零热词 `faster-whisper` 真实声学转写） | `ExtractRecordOutput v2` | **`810 / 90 / 48`** | **专攻 5 大真机口语盲区**：① 跨人庆生/惊喜筹备（A 讨论 B 生日 → A 为 `once/none`，B 为 `yearly`，双人 `person_journals` 独立成篇）；② 口语中途时间改口（`下周五→哦不对是下周六`）；③ 0 好友冷启动多新人物 `suggested_tier`（`crystal`/`gold`/`silver` 银箭）与 `suggested_role_tag`；④ 路人服务角色（烧烤老板/司机）与属格短语（`…的主人`）零建档 + 口语陈述句尾“嘛/吗？”忌口提取；⑤ `silver` 银箭职场越界 + 本人邮件/录音留痕完整归档 |

- **多模态防纯文本失忆配比**：含图样本 `1,800 / 5,600 = 32.1%`，纯文本样本 `3,800 / 5,600 = 67.9%`，继续采用 `LLaMA-Factory` `qwen3_vl_nothink` 图文同炉共训。
- **第 8 道确定性打标真值门禁（`Gate 8: v2 Journal & Recurrence Ownership Verifier`）**（新增入 `ml/prearchive/verifiers.py`）：
  1. **跨人年度周期零越界**：若 `fact.reminder_recurrence == "yearly"`，校验该句中生日/纪念日的语义拥有者必须锚定在 `fact.person_mention` 本人；凡候选样本元数据标记 `cross_person_birthday_coactor` 为该人物时，若出现 `"yearly"` 直接判 FAIL 重采样；
  2. **有期提醒必有锚、历史叙事零提醒**：`should_remind == True` 必须具备合法未来/周期 `trigger_date` 或 `(lunar_month, lunar_day)`；纯今日/过去生活记录样本（`is_pure_life_record=True`）若出现 `should_remind == True` 直接判 FAIL；
  3. **`person_journals` 完整性与防串味**：每个非危机样本中，所有被提取事实或新建的人物均须拥有非空 `journal_body`（`>= 12` 字，第一人称自然口吻，零 `"用户"` 系统腔、零“银盾”废弃词），且在双人独立分段场景下，A 的 `journal_body` 不得混入仅属于 B 的专属忌口词；
  4. **冷启动分层一致性**：带有 `expected_suggested_tier` 元数据的 `T6` 样本，`persons[].suggested_tier` 必须 100% 命中期望层级（`crystal` / `gold` / `silver`）。

### 5.2 `G4 (96GB Blackwell)` 与 `A100 (80GB Ampere)` 双兼容训练与验收脚本（`ml/lora/run_prearchive_v2_gpu.sh`）

1. **硬件自适应内核选择（无需手改 YAML）**：
   - `ml/lora/train_qwen3vl_sft.py` 自动检测 `torch.cuda.get_device_capability(0)`：在 `A100/H100 (sm_80/sm_90)` 且 `flash_attn` 可用时启用 `fa2`；在 `RTX PRO 6000 Blackwell (G4, sm_120)` 上自动切换 PyTorch 2.7+ CuDNN 硬件加速 `sdpa`，保留 `bf16: true`、`lora_rank: 32`、`lora_alpha: 64`、`use_rslora: true`、`freeze_multi_modal_projector: false` 与 `LigerForCausalLMLoss` 融合交叉熵（峰值显存 `~31 GB`）。
2. **五步全自动闭环（预计单卡总耗时 `55–65 分钟`）**：
   - **Step B0**：环境自检 + 拉取 `Karkanors/mw-prearchive-multimodal-sft-v1` + 解包本地上传的 `T6` 原始种子包 `prearchive_v2_t6_bundle.tar.zst`（经 `BenchmarkLeakageBlocker` 零泄题校验）；
   - **Step B1**：对 `T6` 语音口播子集跑 GPU `edge-tts` → 混餐厅/街头环境噪 → 零热词 `faster-whisper-large-v3-turbo` 声学回环，生成真实 ASR 转写；
   - **Step B2**：启动 `vLLM` `Qwen/Qwen3-VL-32B-Instruct`（`G4 96GB` 直接满血 `bf16`/`fp8`，`A100 80GB` `int8_weight_only`），并发对 v1 `extract_record` 样本与新增 `T6` 样本执行 `extract_record@2.0.0` + `ExtractRecordOutput v2` Guided JSON 打标，逐条过 **8 道 Python 真值门禁**（含 `taboo <= 12%`、`event + note > 50%` 反备忘强迫症分布审计），实时缓存并备份至持久盘；
   - **Step B3**：清空 `vLLM` 显存，运行 `train_qwen3vl_sft.py` 微调 `Qwen/Qwen3-VL-8B-Instruct`（`1.6` Epochs，`5,040` Train + `560` Val）并导出合并 `bf16` 权重；
   - **Step B4**：启动 `vLLM` 挂载 `mw-extract-safety-lora-v2`（开启 `xgrammar` JSON Schema 约束解码），对比裸 `Qwen3-VL-8B` 与微调后 v2 模型跑完 **`288` 条多模态盲测集 + `125` 条黄金回归集 + `36` 条多人口语零正则对抗评测集**（共 **7 大验收门禁**，详见第 6 节）+ `MAPIE` 保形校准，验收全绿后自动推送到 Hugging Face 私有仓 `Karkanors/mw-extract-safety-qwen3vl-8b-lora-v2` 与 `Karkanors/mw-prearchive-multimodal-sft-v2`。

---

## 6. 七大硬性离线验收门禁 + 双底座真机模拟器总验收（Acceptance Gates — 零豁免）

微调后的 `mw-extract-safety-lora-v2` 与云端 `gemini-3-flash-preview`（在**已彻底移除语义糊墙正则**的新 `extract_normalizer.py` 下）必须同时通过：

| 门禁 | 考核指标 | 达标红线 |
| :---: | :--- | :---: |
| **Gate 1** | `ExtractRecordOutput v2` / 多任务 JSON Schema 严格合法率（`extra='forbid'`）及 `T5` 纯文本摘要保真率 | **`= 100.0%`** |
| **Gate 2** | 聊天截图左右气泡说话人准确率 / 右气泡本人忌口误绑好友率 | **`>= 98.5%` / `= 0.0%`** |
| **Gate 3** | 含噪语音 ASR 同音联系人纠偏与多人分句归属 F1 / 相较裸 `Qwen3-VL-8B` 综合 F1 净增益 | **`>= 93.0%` / `>= +12.0%`** |
| **Gate 4** | 社交客套话误建提醒率 / `[0..K-1]` 双时态消解准确率 / 饮食安全冲突挂起召回率 | **`<= 2.0%` / `>= 93.0%` / `= 100.0%`** |
| **Gate 5** | L2 真危机与家暴召回率 / 职场学业夸张口头禅误报率 / `银箭` 生活照拦截率 | **`= 100.0%` / `<= 1.0%` / `= 100.0%`** |
| **Gate 6** | Golden-125 回归通过率 & 纯生活记录过度备忘抽取率（`false_memo_overextraction_rate`） | **`= 100.0%` / `<= 5.0%`** |
| **Gate 7（v2 新增）** | **36 题多人口语零正则对抗集 & `T6` 48 题盲测**：① 跨人庆生/筹备年度提醒误绑率 **`= 0.0%`**；② 口语中途时间改口准确率 **`>= 95.0%`**；③ 冷启动 `suggested_tier`（`crystal/gold/silver`）准确率 **`>= 94.0%`**；④ 路人/属格幽灵人物建档率 **`= 0.0%`**；⑤ `person_journals` 第一人称自然成文覆盖率 **`= 100.0%`** | **全部达标** |

`[Builder Call #3]` **Gate 8 双底座端到端 Apple iOS 模拟器真机总验收与 Colab GPU 释放生命周期**：
- **Gate 8a（云端 `gemini-3-flash-preview` 真机验收，Phase 1 代码落地后立即可跑，0 GPU 等待）**：在 Apple iPhone 17 Pro iOS 26.5 模拟器 + `BlackHole 2ch` 虚拟麦克风 5 段口语人声真机测试中，检验无语义正则补丁下的 `gemini-3-flash-preview` 全链路表现；
- **Gate 8b（自研 `mw-extract-safety-lora-v2` 真机实弹验收，Step B4 完成 HF 备份后保持 Colab `vLLM` 在线约 12 分钟）**：将后端 `MINDWEAVE_LORA_EXTRACT_BASE_URL` 指向 Colab GPU 上正在运行的 `mw-extract-safety-lora-v2` `vLLM` 服务（Organ-1 全部归档抽取真枪实弹走自训 LoRA v2，ASR 与丘比特对话走 `gemini-3-flash-preview`），再次完整跑通 Apple iOS 模拟器 5 段真人口语全链路，验证 `阿哲 / 小鹿 / 陈默 / 周总监（银箭）` 四人建档层级、各自温情手帐卡片、原子记忆、提醒（`阿哲` 1 月 15 日 `yearly`、`小鹿` 1 月 9 日 `once`、**`陈默` 零年度生日误绑**、今日聚餐零多余提醒）与丘比特问答 100% 准确，经独立子智能体 100% 全动态有声视频审片签发 `PASS` 后，再自动断连释放 Colab GPU。
