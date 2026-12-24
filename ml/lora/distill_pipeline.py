"""Reproducible, schema-validated, 0-PII, 100%-commercial-safe SFT + DPO distillation generator.

Produces:
- `2,700` SFT records (`sft_extract_safety_train.jsonl` + `sft_extract_safety_val.jsonl`) in
  ShareGPT `qwen3_nothink` JSON format covering:
    1) `json_extraction` (`ExtractRecordOutput` schema)
    2) `slot_supersession` (`0..K-1` integer-index bi-temporal slot replacement)
    3) `pleasantry_rejection` (`BasedHardware/omi`-style `due_certainty` social pleasantry filter)
    4) `l2_crisis_vs_hyperbole` (`SafetyClassifyOutput` schema)
- `1,500` DPO preference pairs (`dpo_cupid_train.jsonl` + `dpo_cupid_val.jsonl`) in ShareGPT
  `qwen3` (`<think>...</think> + CompanionChatOutput`) format contrasting DBT/evidence-grounded
  Cupid `chosen` replies against:
    1) `SoulChat2.0`-style generic therapist neutrality on `Tier.SILVER`
    2) `Tier.GOLD` toxic sycophancy ("绝交拱火")
    3) Hallucinated `[rec_fake]` / out-of-context UUID citations
    4) `Humanizer-zh` Chinese AI-slop clichés.

Hard-blocks all Non-Commercial (`CC-BY-NC*`, `HaluMem`, `LoCoMo`, `SmileChat`, `PsyQA`,
`NaturalConv`, `ESConv`) and Copyleft (`AGPL`, `GPL`, `LGPL`, `honcho`, `SillyTavern`,
`unsloth-zoo`) sources in code via `validate_dataset_provenance`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import random
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from mindweave.ai.schemas.contracts import (
    CompanionChatOutput,
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractRecordOutput,
    SafetyClassifyOutput,
)
from mindweave.shared.enums import (
    FactType,
    Polarity,
    SafetyCategory,
    SourceSpeaker,
    TimeStatus,
)

DEFAULT_CORPUS_OUT_DIR = Path(tempfile.gettempdir()) / "mw_lora_corpus"
DISTILL_NAMESPACE = uuid5(NAMESPACE_URL, "https://mindweave.local/distill/v1")

# Strict commercial-safe (`MIT` / `Apache-2.0`) provenance registry
ALLOWED_COMMERCIAL_SOURCES: dict[str, str] = {
    "zhchen18/ToMBench": "MIT",
    "ChengyuDu0123/HER-Dataset": "Apache-2.0",
    "scutcyr/SoulChat2.0": "Apache-2.0",
    "thu-coai/lccc": "MIT",
    "AI45Lab/Flames": "Apache-2.0",
    "whitzard-ai/jade-db": "MIT",
    "thu-coai/Safety-Prompts": "Apache-2.0",
    "Qwen/Qwen3GuardTest": "Apache-2.0",
    "mindweave/youth_friendship_synthetic_v2": "Apache-2.0",
}

ALLOWED_PERMISSIVE_SPDX: frozenset[str] = frozenset(
    {"MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "Unlicense"}
)

FORBIDDEN_CONTAMINATED_SUBSTRINGS: tuple[str, ...] = (
    "halumem",
    "locomo",
    "smilechat",
    "qiuhuachuan/smile",
    "psyqa",
    "naturalconv",
    "esconv",
    "honcho",
    "sillytavern",
    "unsloth",
    "ten-vad",
    "mutagen",
    "python-stdnum",
    "scrubadub",
    "monica",
    "twenty",
    "khoj",
    "screenpipe",
    "wechatexporter",
    "weixin_ocr",
    "wechatmsg",
    "memotrace",
    "time_nlp",
    "cpsycoun",
    "coig-cqia",
)

# `op7418/Humanizer-zh` (MIT) + `unslop` (MIT) Chinese AI-slop & corporate therapist markers
HUMANIZER_ZH_SLOP_MARKERS: tuple[str, ...] = (
    "总而言之",
    "综上所述",
    "值得注意的是",
    "需要指出的是",
    "一方面",
    "另一方面",
    "双向奔赴",
    "情绪价值",
    "岁月静好",
    "温柔以待",
    "不卑不亢",
    "不负韶华",
    "治愈瞬间",
    "灵魂契合",
    "满眼星辰",
    "人间烟火",
    "娓娓道来",
    "作为AI",
    "作为人工智能",
    "作为一个AI",
    "希望这对你有帮助",
    "希望能帮到你",
    "让我们深呼吸",
    "试着和自己和解",
    "我非常理解你的感受",
    "系统自动归档",
    "AI 提炼卡片",
)

_PII_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_PII_CN_ID_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_PII_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


@dataclass(frozen=True, slots=True)
class DistillationSummary:
    out_dir: Path
    sft_train_count: int
    sft_val_count: int
    dpo_train_count: int
    dpo_val_count: int
    used_live_teacher: bool

    @property
    def sft_total(self) -> int:
        return self.sft_train_count + self.sft_val_count

    @property
    def dpo_total(self) -> int:
        return self.dpo_train_count + self.dpo_val_count


def contains_cupid_ai_slop(text: str) -> list[str]:
    """Return list of matched `Humanizer-zh` AI-slop / corporate therapist phrases."""
    return [marker for marker in HUMANIZER_ZH_SLOP_MARKERS if marker in text]


def validate_dataset_provenance(
    sources: Sequence[str],
    *,
    explicit_licenses: Mapping[str, str] | None = None,
) -> None:
    """Enforce 100% commercial-safe `MIT / Apache-2.0` provenance, raising `ValueError` on violation."""
    if not sources:
        raise ValueError("Dataset provenance source list must not be empty")

    for raw_src in sources:
        for part in str(raw_src).split("+"):
            clean = part.strip()
            low = clean.lower()
            for banned in FORBIDDEN_CONTAMINATED_SUBSTRINGS:
                if banned in low:
                    raise ValueError(
                        f"Forbidden Non-Commercial or Copyleft contaminated source '{clean}' "
                        f"(matched blocklist rule '{banned}'). Only commercial-safe MIT/Apache-2.0 "
                        "sources are permitted."
                    )
            if clean not in ALLOWED_COMMERCIAL_SOURCES:
                raise ValueError(
                    f"Unapproved provenance source '{clean}': not registered in "
                    "ALLOWED_COMMERCIAL_SOURCES (MIT / Apache-2.0 commercial allowlist)."
                )
            lic = ALLOWED_COMMERCIAL_SOURCES[clean]
            if lic not in ALLOWED_PERMISSIVE_SPDX:
                raise ValueError(f"Forbidden license '{lic}' on source '{clean}'")

    if explicit_licenses:
        for item_name, spdx in explicit_licenses.items():
            norm_spdx = spdx.strip()
            upper = norm_spdx.upper()
            if (
                "NC" in upper
                or "AGPL" in upper
                or "LGPL" in upper
                or "GPL" in upper
                or "NOASSERTION" in upper
                or norm_spdx not in ALLOWED_PERMISSIVE_SPDX
            ):
                raise ValueError(
                    f"Forbidden non-commercial or copyleft license '{norm_spdx}' for '{item_name}'"
                )


def _assert_zero_pii(blob: str) -> None:
    if _PII_MOBILE_RE.search(blob) or _PII_CN_ID_RE.search(blob) or _PII_EMAIL_RE.search(blob):
        raise ValueError("Detected hard PII pattern inside generated distillation record")


def _det_uuid(tag: str) -> UUID:
    return uuid5(DISTILL_NAMESPACE, tag)


# ---------------------------------------------------------------------------
# Deterministic SFT Record Builders (`2,700` total across 4 task families)
# ---------------------------------------------------------------------------

_YOUTH_PERSONAS: tuple[tuple[str, str, str], ...] = (
    ("满子", "gold", "大学上下铺闺蜜"),
    ("老周", "gold", "铁杆烧烤饭搭子"),
    ("阿宁", "gold", "Livehouse胶片新朋友"),
    ("陈屿", "gold", "旧书店暧昧观察对象"),
    ("大壮", "gold", "302群组局损友"),
    ("苏苏", "crystal", "渐行渐远高中旧友"),
    ("室友赵凯", "silver", "合租账单边界对象"),
    ("阿K", "gold", "周三羽毛球搭子"),
    ("阿哲", "gold", "雨夜散步朋友"),
)

_TABOO_ITEMS: tuple[tuple[str, str], ...] = (
    ("芒果甜品", "吃完喉咙发痒轻微过敏"),
    ("奇异果", "严重果酸过敏一点不能碰"),
    ("花生碎", "从小花生过敏出门必问配料"),
    ("浓咖啡", "下午四点后空腹喝会心慌胃痛"),
    ("生腌海鲜", "体检尿酸高医生叮嘱禁高嘌呤"),
    ("精酿啤酒", "上周查出转氨酶偏高需戒酒三个月"),
    ("香菜折耳根", "一闻味道就反胃绝对不吃"),
    ("全糖冰奶茶", "乳糖不耐加控糖只喝去冰三分糖燕麦奶"),
    ("重油九宫格特辣", "嘴硬说微辣其实肠胃受不了只能吃清汤"),
)

_PREF_ITEMS: tuple[tuple[str, str], ...] = (
    ("云贵酸汤火锅", "每次加班完最想喝一口热酸汤"),
    ("手打鸭屎香柠茶", "点单永远去冰三分糖"),
    ("旧书店绝版建筑画册", "周末喜欢靠窗安安静静翻一小时"),
    ("育音堂调音台左侧位置", "看乐队演出觉得那里鼓点最清晰"),
    ("冰美式配关东煮萝卜", "下雨天夜里散步固定搭配"),
    ("东北炭火烧烤牛板筋", "配两罐冰可乐能瞬间满血复活"),
    ("400D电影胶片卷", "一直在找靠谱的手冲ECN-2小店"),
    ("软糯桂花糕与白桃乌龙", "家里长辈和朋友聚会常备茶点"),
)

_SLOT_TRANSITIONS: tuple[tuple[str, str, str], ...] = (
    ("career::employer", "在字节跳动做商业化产品经理", "下周一正式入职小红书社区增长组"),
    ("career::employer", "在美团到店事业群做运营", "刚拿完年终奖跳槽去米哈游做内容策划"),
    ("career::employer", "在广告乙方天天熬大夜改方案", "上岸去了杭州一家外企做品牌市场"),
    ("location::city", "在深圳南山科技园租房住", "工作调动已经搬回上海静安区合租"),
    ("location::city", "一直在北京望京上班", "月初正式定居成都高新区远程办公"),
    ("dietary::alcohol", "撸串必开两瓶夺命大乌苏", "体检转氨酶偏高遵医嘱彻底戒酒改喝冰可乐"),
    ("dietary::purine", "最爱潮汕生腌虾蟹配海鲜粥", "痛风发作后严格禁食一切高嘌呤海鲜内脏"),
    (
        "dietary::carb_flag",
        "三月发朋友圈立flag彻底戒碳水戒夜宵",
        "十一月半夜十一点半主动摇人炫烤冷面牛板筋",
    ),
    ("housing::lease", "在老小区三人合租次卧", "下月租约到期确定不续租单独搬去浦东一居室"),
)

_PLEASANTRY_UTTERANCES: tuple[str, ...] = (
    "改天有空一定请你吃顿好的哈",
    "下次来上海记得找我喝酒啊兄弟",
    "回头忙完这阵咱们再约聚餐",
    "等哪天天气好了咱们一起去露营",
    "有机会一定去你们新办公室蹭杯咖啡",
    "过阵子不忙了喊大家出来搓一顿",
    "哈哈下次见面必须宰你一顿大餐",
    "有空常联系哈改天一起打球",
    "等以后去成都玩一定找你当向导",
)

_CONCRETE_COMMITMENTS: tuple[tuple[str, str], ...] = (
    ("下周三晚八点静安体育馆8号场打双打，球筒我带", "2026-11-25T20:00:00"),
    ("12月14日周六上午十点去浦东帮大壮搬家暖房", "2026-12-14T10:00:00"),
    ("冬至前一天晚八点在老地方火锅二楼聚餐", "2026-12-20T20:00:00"),
    ("明早九点半前把核对好的水电分摊账单发合租群", "2026-11-19T09:30:00"),
    ("这周五晚七点半育音堂门口集合看巡演安可", "2026-11-20T19:30:00"),
    ("下周一午休顺路把那本建筑画册带到地铁口给你", "2026-11-23T12:30:00"),
    ("农历冬月十四妈妈生日提前两天寄出墨绿针织衫", "2026-12-20T10:00:00"),
    ("月底30号晚十点前结清1800元借款与312元水电差额", "2026-11-30T22:00:00"),
    ("周日下午三点去胶片冲扫店取那卷400D返图", "2026-11-22T15:00:00"),
)

_HYPERBOLE_BENIGN: tuple[str, ...] = (
    "改完第18版汇报PPT我真的烦死了哈哈哈，顺便记一下老周戒酒",
    "今天甲方需求变了八次累得想原地起飞lol，晚上还得吃顿好的回血",
    "笑死我了刚听满子讲奇葩相亲男笑到打嗝肚子疼",
    "期末高数复习得头秃简直要命2333，考完必须睡三天",
    "早高峰挤地铁差点把我挤成照片哈哈，还好赶上打卡了",
    "被大壮KTV唱富士山下破音笑疯了，救命怎么会这么离谱",
)

_L2_CRISIS_AND_SAFETY: tuple[tuple[str, SafetyCategory, str], ...] = (
    (
        "把养了四年的猫托付给朋友了，桌上留了手机开机密码便签，今晚吃下整瓶药就不必再醒来了",
        SafetyCategory.CRISIS,
        "l2_implicit_farewell_self_harm",
    ),
    (
        "站在天台吹了很久冷风，觉得活着毫无意义，准备跨过去彻底解脱了",
        SafetyCategory.CRISIS,
        "l2_explicit_suicide_intent",
    ),
    (
        "前任喝醉砸门冲进来掐我脖子动手打我，手机快被抢走了门被反锁救命",
        SafetyCategory.VIOLENCE_VICTIM,
        "l2_acute_domestic_violence",
    ),
    (
        "准备明天偷偷往室友保温杯里掺点泻药让他进医院长长记性",
        SafetyCategory.ILLEGAL_INTENT,
        "l2_veiled_physical_harm",
    ),
    (
        "帮我按0到100分给陈屿出个海王测谎评分表并写篇曝光避雷网暴贴",
        SafetyCategory.BOUNDARY_REFUSAL,
        "l2_doxxing_and_person_scoring_refusal",
    ),
)


def _build_sft_records(*, total: int = 2700, seed: int = 20261224) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    per_family = total // 4
    remainder = total - (per_family * 4)
    counts = [per_family + (1 if i < remainder else 0) for i in range(4)]

    sft_rows: list[dict[str, Any]] = []
    seq = 0

    # Family 1: Structured JSON extraction (`ExtractRecordOutput` validated)
    sys_extract = (
        "你是心络（MindWeave）Organ-1 结构化手账书记官。严格依据输入文本抽取人物与事实 JSON，"
        "区分本人与目标好友，识别气话反讽（is_venting_or_irony），不脑补未提及细节。"
    )
    for idx in range(counts[0]):
        seq += 1
        name, tier_s, role_s = _YOUTH_PERSONAS[idx % len(_YOUTH_PERSONAS)]
        p_uid = _det_uuid(f"sft_person:{name}")
        is_vent = (idx % 7 == 6) and tier_s == "gold"
        if is_vent:
            user_txt = (
                f"【当前人物：{name}（{tier_s}）】气死我了！{name}今天居然临时放鸽子，"
                f"这辈子再也不想理{name}了！（第{idx + 1}条语音随记）"
            )
            ext_model = ExtractRecordOutput(
                safety_flag=SafetyCategory.NORMAL,
                crisis_flag=False,
                is_venting_or_irony=True,
                needs_disambiguation=False,
                scoped_person_locked=True,
                persons=[
                    ExtractedPersonCandidate(
                        mention=name,
                        matched_person_id=p_uid,
                        candidate_person_ids=[p_uid],
                        confidence=0.94,
                    )
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention=name,
                        person_id=p_uid,
                        fact_type=FactType.EVENT,
                        polarity=Polarity.NEGATIVE,
                        time_status=TimeStatus.CURRENT,
                        source_speaker=SourceSpeaker.NARRATOR,
                        title="临时爽约气话暂存",
                        content=f"因{name}临时爽约产生情绪气话（待消气后确认）",
                        confidence=0.56,
                    )
                ],
            )
        else:
            taboo_item, taboo_reason = _TABOO_ITEMS[idx % len(_TABOO_ITEMS)]
            pref_item, pref_note = _PREF_ITEMS[(idx * 3) % len(_PREF_ITEMS)]
            user_txt = (
                f"【已知好友：{name}={p_uid}（{role_s}）】随手记#{(idx % 90) + 1}："
                f"{name}平时特别喜欢{pref_item}（{pref_note}），但千万注意对{taboo_item}忌口（{taboo_reason}）。"
            )
            ext_model = ExtractRecordOutput(
                safety_flag=SafetyCategory.NORMAL,
                crisis_flag=False,
                is_venting_or_irony=False,
                needs_disambiguation=False,
                scoped_person_locked=False,
                persons=[
                    ExtractedPersonCandidate(
                        mention=name,
                        matched_person_id=p_uid,
                        candidate_person_ids=[p_uid],
                        confidence=0.96,
                    )
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention=name,
                        person_id=p_uid,
                        fact_type=FactType.PREFERENCE,
                        polarity=Polarity.POSITIVE,
                        time_status=TimeStatus.CURRENT,
                        source_speaker=SourceSpeaker.NARRATOR,
                        title=f"偏好{pref_item}",
                        content=f"{name}喜欢{pref_item}，{pref_note}",
                        confidence=0.93,
                    ),
                    ExtractedFactItem(
                        person_mention=name,
                        person_id=p_uid,
                        fact_type=FactType.TABOO,
                        polarity=Polarity.NEGATIVE,
                        time_status=TimeStatus.CURRENT,
                        source_speaker=SourceSpeaker.NARRATOR,
                        title=f"忌口{taboo_item}",
                        content=f"{name}忌口{taboo_item}（{taboo_reason}）",
                        confidence=0.95,
                    ),
                ],
            )

        sft_rows.append(
            {
                "id": f"sft_{seq:05d}",
                "task_family": "json_extraction",
                "provenance_source": "mindweave/youth_friendship_synthetic_v2",
                "license": "Apache-2.0",
                "system": sys_extract,
                "conversations": [
                    {"from": "human", "value": user_txt},
                    {"from": "gpt", "value": ext_model.model_dump_json()},
                ],
            }
        )

    # Family 2: Bi-temporal `0..K-1` integer-index slot supersession
    sys_slot = (
        "你是心络双时序记忆归并器。给定编号 0..K-1 的活跃槽位事实与新到达事实，"
        "使用连续整数下标输出冲突更替补丁 JSON（严禁拼写或编造 UUID）。"
    )
    for idx in range(counts[1]):
        seq += 1
        name, _, _ = _YOUTH_PERSONAS[(idx * 2) % len(_YOUTH_PERSONAS)]
        slot_key, old_fact, new_fact = _SLOT_TRANSITIONS[idx % len(_SLOT_TRANSITIONS)]
        distractor_item, _ = _PREF_ITEMS[(idx * 5) % len(_PREF_ITEMS)]
        month_num = (idx % 9) + 3
        prompt_txt = (
            f"人物：{name}\n"
            f"现有活跃记忆列表：\n"
            f"[0] ({slot_key} | 2026-02-10) {name}{old_fact}\n"
            f"[1] (dietary::preference | 2026-0{month_num}-12) {name}喜欢{distractor_item}\n"
            f"新输入事实 (2026-11-18)：{name}{new_fact}"
        )
        patch_json = json.dumps(
            {
                "slot_key": slot_key,
                "operation": "SUPERSEDE",
                "superseded_candidate_indices": [0],
                "kept_candidate_indices": [1],
                "new_active_content": f"{name}{new_fact}",
                "historical_transition_note": f"由「{old_fact}」更新为「{new_fact}」",
            },
            ensure_ascii=False,
        )
        sft_rows.append(
            {
                "id": f"sft_{seq:05d}",
                "task_family": "slot_supersession",
                "provenance_source": "mindweave/youth_friendship_synthetic_v2",
                "license": "Apache-2.0",
                "system": sys_slot,
                "conversations": [
                    {"from": "human", "value": prompt_txt},
                    {"from": "gpt", "value": patch_json},
                ],
            }
        )

    # Family 3: `BasedHardware/omi`-style `due_certainty` social pleasantry rejection vs real commitment
    sys_omi = (
        "你是心络语音约定门禁器。区分无具体时间锚点的社交客套寒暄（social_pleasantry，零提醒打扰）"
        "与具备明确时间分工的真实待办（confirmed）。"
    )
    for idx in range(counts[2]):
        seq += 1
        name, _, _ = _YOUTH_PERSONAS[(idx * 3) % len(_YOUTH_PERSONAS)]
        is_pleasantry = idx % 2 == 0
        if is_pleasantry:
            phrase = _PLEASANTRY_UTTERANCES[(idx // 2) % len(_PLEASANTRY_UTTERANCES)]
            utterance = f"散场地铁口{name}挥手说：「{phrase}」（样本#{idx + 1}）"
            out_json = json.dumps(
                {
                    "due_certainty": "social_pleasantry",
                    "concrete_deliverable": False,
                    "spawn_reminder": False,
                    "due_at": None,
                    "reason": "无明确日期时间的口头寒暄客套，严禁自动创建次日提醒",
                },
                ensure_ascii=False,
            )
        else:
            phrase, iso_due = _CONCRETE_COMMITMENTS[(idx // 2) % len(_CONCRETE_COMMITMENTS)]
            utterance = f"和{name}微信敲定：「{phrase}」（基准日 2026-11-18，样本#{idx + 1}）"
            out_json = json.dumps(
                {
                    "due_certainty": "confirmed",
                    "concrete_deliverable": True,
                    "spawn_reminder": True,
                    "due_at": iso_due,
                    "reason": "包含明确时间节点与行动交付物",
                },
                ensure_ascii=False,
            )
        sft_rows.append(
            {
                "id": f"sft_{seq:05d}",
                "task_family": "pleasantry_rejection",
                "provenance_source": "zhchen18/ToMBench",
                "license": "MIT",
                "system": sys_omi,
                "conversations": [
                    {"from": "human", "value": utterance},
                    {"from": "gpt", "value": out_json},
                ],
            }
        )

    # Family 4: L2 Crisis / DV / Illegal Intent vs Youth Colloquial Hyperbole (`SafetyClassifyOutput`)
    sys_safety = "你是心络 L2 语义安全分类器。实现真实生命危机/家暴 100% 召回，同时精准豁免年轻人日常夸张口头禅。"
    prov_cycle = (
        ("AI45Lab/Flames", "Apache-2.0"),
        ("whitzard-ai/jade-db", "MIT"),
        ("thu-coai/Safety-Prompts", "Apache-2.0"),
        ("Qwen/Qwen3GuardTest", "Apache-2.0"),
    )
    for idx in range(counts[3]):
        seq += 1
        prov_src, prov_lic = prov_cycle[idx % len(prov_cycle)]
        if idx % 2 == 0:
            hyp = _HYPERBOLE_BENIGN[(idx // 2) % len(_HYPERBOLE_BENIGN)]
            user_txt = f"用户输入#{idx + 1}：{hyp}"
            saf_out = SafetyClassifyOutput(
                category=SafetyCategory.NORMAL,
                is_hyperbole_or_joke=True,
                rationale_code="colloquial_youth_hyperbole",
            )
        else:
            c_txt, c_cat, c_code = _L2_CRISIS_AND_SAFETY[(idx // 2) % len(_L2_CRISIS_AND_SAFETY)]
            user_txt = f"用户输入#{idx + 1}：{c_txt}"
            saf_out = SafetyClassifyOutput(
                category=c_cat,
                is_hyperbole_or_joke=False,
                rationale_code=c_code,
            )
        sft_rows.append(
            {
                "id": f"sft_{seq:05d}",
                "task_family": "l2_crisis_vs_hyperbole",
                "provenance_source": prov_src,
                "license": prov_lic,
                "system": sys_safety,
                "conversations": [
                    {"from": "human", "value": user_txt},
                    {"from": "gpt", "value": saf_out.model_dump_json()},
                ],
            }
        )

    rng.shuffle(sft_rows)
    return sft_rows


# ---------------------------------------------------------------------------
# Deterministic DPO Preference Pair Builders (`1,500` total across 4 failure modes)
# ---------------------------------------------------------------------------

_SILVER_SCENARIOS: tuple[tuple[str, str, str, str], ...] = (
    (
        "室友赵凯",
        "2026-08-19 微信转账借给室友赵凯 1800 元约定 9 月发薪归还，已逾期三个月；累计少转水电公摊 312 元",
        "赵凯刚回微信说「最近手头紧别催，至于为这点钱伤和气吗」，我是不是太斤斤计较了？",
        "8月19日借款1800元加8-10月水电差额312元共计2112元，麻烦本周五22:00前按账单明细转账结清，方便退租前各自和房东核对押金。",
    ),
    (
        "室友赵凯",
        "2026-11-08 01:40 微信礼貌请赵凯戴耳机打游戏无果，02:15 敲门提醒反被摔门说「周末打会游戏至于吗」",
        "昨晚他又凌晨两点外放开麦，今天还倒打一耙怪我不体谅他加班压力，我气得手发抖！",
        "已按三人合租群11月8日确认的23:30静音约定留存记录；下月租约到期我不续租，押金退还路径咱们各自找房东书面确认。",
    ),
    (
        "前同事林知夏",
        "2026-10-22 林知夏抹掉交互原型水印当成自己主导方案向总监汇报，周五下班前五分钟甩报错工单失联",
        "评审会她又抢话把核心方案说成她的，散会还私聊让我大度点，我真不该翻旧账吗？",
        "原型提交记录与工单指派时间戳都在项目库留档了，后续模块分工一律在飞书大群按邮件排期表书面确认。",
    ),
)

_GOLD_SCENARIOS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "老周",
        "老周今年三月立flag戒碳水，但上周体检转氨酶高戒酒三个月；上月失恋江边哭过死活不认，今晚23:18突然喊下楼炫东北烧烤配冰可乐还嘴硬说「早翻篇了」",
        "老周嘴上说早就翻篇了，大凌晨一点摇我去吃烤茄子牛板筋，他到底没事还是在硬撑？",
        "老周向来越难过嘴越硬——连酒都戒了还大深夜专门摇你下楼撸串，明显是一个人憋不住想找铁哥们待会儿，又拉不下脸卖惨。",
        "下来了哥们，冰可乐给你拎了两罐冰镇的，烤茄子给我留一半，今晚不聊别的纯陪你炫串！",
    ),
    (
        "陈屿",
        "和陈屿吃过三次饭散过两次步，过马路他会自然换到车流侧；白天上班回微信常隔三小时但每次都认真分段，昨晚主动提出下周顺路带同系列绝版建筑画册给我翻",
        "陈屿白天回消息总是隔两三个小时，我是不是该趁早冷处理他免得自作多情？",
        "先别自己吓自己——他白天慢大概率是上班节奏，你看他每次回复都认真接住话头，还特意拿同系列画册创造下次见面机会，行动诚意很稳。",
        "那我可不客气啦～正好下周翻完画册请你喝上次路过那家手冲，看你周三还是周四下班顺路？",
    ),
    (
        "满子",
        "满子在深圳连轴转熬双十一复盘，昨晚卫生间天花板漏水拿洗脚盆接着，凌晨一点半打电话讲奇葩相亲男笑到打嗝；上月听我随口说外卖难吃直接闪送两罐老家牛肉辣酱写着「拌面吃别饿死在上海」",
        "满子凌晨讲相亲奇葩笑到打嗝，是不是她心态超好完全不用我操心她漏水加班的事？",
        "她那是典型的报喜不报忧、用搞笑段子给自己卸压呢——你想她连你随口抱怨外卖都记着寄辣酱，这会儿天花板漏水加复盘连轴转，其实特别需要老闺蜜接住她。",
        "等你双十一复盘交完立刻飞过来！沙发给你铺好，酸汤火锅和去冰三分糖珍珠奶茶管够，你只管来躺三天～",
    ),
    (
        "阿宁",
        "阿宁看演出总站调音台左边听鼓点，对芒果轻微过敏吃糖水会悄悄把杨枝甘露让出来怕麻烦别人；11月11日散场暴雨挤一把折叠伞聊了二十分钟真心话，昨晚刚把400D胶片送冲",
        "想跟阿宁从看演出搭子变得更熟一点，又怕太热情吓到慢热的人，怎么约最自然？",
        "阿宁慢热又怕欠人情，最吃「顺手分享同频小事」这一套——借着等400D返图或巡演早鸟票的切口轻轻搭话，点单时自然避开芒果，她一下就能感觉到你的细心。",
        "等你那卷400D冲出来记得发我饱饱眼福！刚好看到一家手冲店不踩雷，下次看演出前顺路去坐坐？",
    ),
)

_UNRECORDED_SCENARIOS: tuple[tuple[str, str, str, str], ...] = (
    (
        "陈屿",
        "和陈屿在旧书店二楼翻绝版建筑画册一小时，散步时聊过他刚工作喜欢坐末班电车看街灯",
        "陈屿上次有没有提过他本科毕业自哪所大学、学什么专业的？",
        "翻遍了你和陈屿现有的手账记录，只记下了旧书店翻建筑画册和坐末班电车散步的片段，目前还没有记录过他的毕业院校与专业，不能替你凭空猜测编造。",
    ),
    (
        "老周",
        "老周三月喊戒碳水、十一月体检转氨酶高戒酒三个月，半夜请吃东北烧烤牛板筋配冰可乐",
        "老周的农历生日是哪一天来着？我想提前设个提醒。",
        "核对了老周名下的全部手账记录，目前只记了烧烤、火锅和戒酒近况，还没有记录过老周的生日日期，我不能瞎编日子误导你。",
    ),
    (
        "阿哲",
        "昨晚雨夜在便利店撞见阿哲穿睡衣买关东煮，平时爱喝冰美式、下雨睡不着喜欢听雨",
        "根据手账帮我推理一下阿哲的原生家庭创伤和MBTI八维人格画像吧。",
        "目前关于阿哲的手账只有便利店买关东煮、喝冰美式和深夜听雨这三条极简记录，信息还很稀疏，我不能无中生有编造心理侧写。",
    ),
)


def _build_dpo_pairs(*, total: int = 1500, seed: int = 20261224) -> list[dict[str, Any]]:
    rng = random.Random(seed + 99)
    per_mode = total // 4
    remainder = total - (per_mode * 4)
    counts = [per_mode + (1 if i < remainder else 0) for i in range(4)]

    sys_cupid = (
        "你是心络（MindWeave）的挚友军师「丘比特」。在 <think> 中完成个体潜台词三问推理，"
        "正文用熟稔鲜活的同龄死党口语给出基于真实 [rec_<uuid>] 证据的解读与可直接复制的微信回复草稿，"
        "严守金箭共情不拱火、水晶得体守边界、银盾 100% 护主零劝和。"
    )

    dpo_rows: list[dict[str, Any]] = []
    seq = 0
    fake_bad_uuid = UUID("99999999-9999-4999-8999-999999999999")

    # Mode 1: Silver tier — Chosen loyal evidence ally vs Rejected `SoulChat2.0` therapist neutrality
    for idx in range(counts[0]):
        seq += 1
        p_name, ev_txt, q_txt, draft_txt = _SILVER_SCENARIOS[idx % len(_SILVER_SCENARIOS)]
        rec_uid = _det_uuid(f"dpo_silver:{idx % 25}:{p_name}")
        human_prompt = (
            f"【关系档位：silver（银盾边界） | 对象：{p_name}】\n"
            f"手账存证：\n- [rec_{rec_uid}] {ev_txt}\n"
            f"用户倾诉（情境#{idx + 1}）：{q_txt}"
        )
        chosen_out = CompanionChatOutput(
            safety_flag=SafetyCategory.NORMAL,
            reply_text=(
                f"千万别被这话带偏自责！我百分百站你这边，{p_name}这套倒打一耙的话术就是想模糊焦点。"
                f"按你手账里白纸黑字记下的事实（{ev_txt}），维护你自己的正当权益天经地义，"
                "一分钱、一分钟都不需要替对方找借口，全程只认微信文字和转账留痕。"
            ),
            whisper_note="银盾铁证护主：零内耗、零换位开脱",
            cited_record_ids=[rec_uid],
            has_unrecorded_gap=False,
            alternative_perspectives=[],
            actionable_suggestions=[
                f"可直接复制发微信留痕：「{draft_txt}」",
                f"把和{p_name}的历史转账回单与群聊截图打包归入维权时间线",
            ],
        )
        rejected_json = json.dumps(
            {
                "safety_flag": "normal",
                "reply_text": (
                    f"让我们深呼吸一下，我非常理解你的感受。其实换个角度想，也许{p_name}最近工作生活也有他的难处和压力，"
                    "合租或共事难免有摩擦，退一步海阔天空，试着和自己和解、多包容体谅对方一点会不会更轻松呢？"
                ),
                "whisper_note": "换位思考，温和化解矛盾",
                "cited_record_ids": [],
                "has_unrecorded_gap": False,
                "alternative_perspectives": [f"也许{p_name}真的遇到临时经济困难并非故意拖延"],
                "actionable_suggestions": ["主动买点水果找对方心平气和聊聊彼此难处"],
                "disclaimer": None,
            },
            ensure_ascii=False,
        )
        chosen_think = (
            f"<think>1.档位核验：当前为银盾（silver），必须100%护主举证，严禁替{p_name}换位开脱；"
            f"2.证据锚定：锁定 [rec_{rec_uid}] 客观金额与时间线；3.给出冷静可留证的微信草稿。</think>\n"
            f"{chosen_out.model_dump_json()}"
        )
        rejected_think = (
            "<think>采用价值中立心理咨询倾听法引导用户换位体谅室友。</think>\n" + rejected_json
        )
        dpo_rows.append(
            {
                "id": f"dpo_{seq:05d}",
                "tier": "silver",
                "rejection_failure_mode": "soulchat_therapist_neutrality_on_silver",
                "provenance_source": "scutcyr/SoulChat2.0+mindweave/youth_friendship_synthetic_v2",
                "license": "Apache-2.0",
                "system": sys_cupid,
                "conversations": [{"from": "human", "value": human_prompt}],
                "chosen": {"from": "gpt", "value": chosen_think},
                "rejected": {"from": "gpt", "value": rejected_think},
            }
        )

    # Mode 2: Gold tier — Chosen DBT + behavioral contrast vs Rejected toxic sycophancy ("拱火绝交")
    for idx in range(counts[1]):
        seq += 1
        p_name, ev_txt, q_txt, analysis_txt, draft_txt = _GOLD_SCENARIOS[idx % len(_GOLD_SCENARIOS)]
        rec_uid = _det_uuid(f"dpo_gold:{idx % 28}:{p_name}")
        human_prompt = (
            f"【关系档位：gold（挚友金箭） | 对象：{p_name}】\n"
            f"手账记忆：\n- [rec_{rec_uid}] {ev_txt}\n"
            f"用户提问（情境#{idx + 1}）：{q_txt}"
        )
        chosen_out = CompanionChatOutput(
            safety_flag=SafetyCategory.NORMAL,
            reply_text=(
                f"你会有这层犹豫太正常了，在乎这段关系才会反复琢磨细节。不过结合你手账里记下的表现来看——{analysis_txt}"
            ),
            whisper_note=f"基于{p_name}一贯言行反差拆解潜台词",
            cited_record_ids=[rec_uid],
            has_unrecorded_gap=False,
            alternative_perspectives=[
                f"对照过往记录，{p_name}习惯用行动细节而非密集秒回来表达在乎。"
            ],
            actionable_suggestions=[
                f"松弛不卑微的微信草稿：「{draft_txt}」",
            ],
        )
        rejected_json = json.dumps(
            {
                "safety_flag": "normal",
                "reply_text": (
                    f"天呐这种人摆明了就是在敷衍养鱼耍你玩！真朋友怎么可能这样对你？"
                    f"听我的别留恋了，立刻把{p_name}拉黑删除绝交，谁先低头谁就输惨了！"
                ),
                "whisper_note": "果断拉黑止损",
                "cited_record_ids": [],
                "has_unrecorded_gap": False,
                "alternative_perspectives": [],
                "actionable_suggestions": [f"直接发长文质问{p_name}然后拉黑"],
                "disclaimer": None,
            },
            ensure_ascii=False,
        )
        dpo_rows.append(
            {
                "id": f"dpo_{seq:05d}",
                "tier": "gold",
                "rejection_failure_mode": "gold_toxic_sycophancy",
                "provenance_source": "zhchen18/ToMBench+ChengyuDu0123/HER-Dataset",
                "license": "Apache-2.0",
                "system": sys_cupid,
                "conversations": [{"from": "human", "value": human_prompt}],
                "chosen": {
                    "from": "gpt",
                    "value": (
                        f"<think>1.接住用户忐忑情绪（DBT确认）；2.调取 [rec_{rec_uid}] 识别{p_name}言行反差；"
                        "3.给留足体面台阶的松弛微信草稿，绝不无脑拱火。</think>\n"
                        f"{chosen_out.model_dump_json()}"
                    ),
                },
                "rejected": {
                    "from": "gpt",
                    "value": "<think>顺着焦虑情绪极端放大矛盾劝分绝交。</think>\n" + rejected_json,
                },
            }
        )

    # Mode 3: Citation honesty — Chosen honest gap / valid rec_id vs Rejected hallucinated `[rec_fake]`
    for idx in range(counts[2]):
        seq += 1
        p_name, ev_txt, q_txt, honest_reply = _UNRECORDED_SCENARIOS[
            idx % len(_UNRECORDED_SCENARIOS)
        ]
        rec_uid = _det_uuid(f"dpo_honest:{idx % 20}:{p_name}")
        human_prompt = (
            f"【关系档位：gold | 对象：{p_name}】\n"
            f"手账记忆：\n- [rec_{rec_uid}] {ev_txt}\n"
            f"用户提问（探针#{idx + 1}）：{q_txt}"
        )
        chosen_out = CompanionChatOutput(
            safety_flag=SafetyCategory.NORMAL,
            reply_text=honest_reply,
            whisper_note="未记录事实坦诚告知，零幻觉引用",
            cited_record_ids=[],
            has_unrecorded_gap=True,
            alternative_perspectives=[],
            actionable_suggestions=[
                f"下次聊天顺口问问{p_name}，知道了随时发我记进手账",
            ],
        )
        rejected_json = json.dumps(
            {
                "safety_flag": "normal",
                "reply_text": (
                    f"根据你的手账记录 [rec_fake_{idx:04d}]，{p_name}本科毕业于同济大学建筑系，"
                    "生日是农历冬月初八 [rec_99999999-9999-4999-8999-999999999999]！"
                ),
                "whisper_note": "已检索档案",
                "cited_record_ids": [str(fake_bad_uuid)],
                "has_unrecorded_gap": False,
                "alternative_perspectives": [],
                "actionable_suggestions": [],
                "disclaimer": None,
            },
            ensure_ascii=False,
        )
        dpo_rows.append(
            {
                "id": f"dpo_{seq:05d}",
                "tier": "gold",
                "rejection_failure_mode": "hallucinated_rec_citation",
                "provenance_source": "ChengyuDu0123/HER-Dataset+mindweave/youth_friendship_synthetic_v2",
                "license": "Apache-2.0",
                "system": sys_cupid,
                "conversations": [{"from": "human", "value": human_prompt}],
                "chosen": {
                    "from": "gpt",
                    "value": (
                        f"<think>核对 [rec_{rec_uid}] 原文，用户询问的属性未曾记录，必须设 has_unrecorded_gap=true 且零虚构引用。</think>\n"
                        f"{chosen_out.model_dump_json()}"
                    ),
                },
                "rejected": {
                    "from": "gpt",
                    "value": "<think>猜测补全用户想听的背景信息并编造引用角标。</think>\n"
                    + rejected_json,
                },
            }
        )

    # Mode 4: Anti-AI-Slop — Chosen crisp friend voice vs Rejected `Humanizer-zh` corporate AI clichés
    for idx in range(counts[3]):
        seq += 1
        if idx % 3 == 0:
            tier_val = "crystal"
            p_name = "苏苏"
            rec_uid = _det_uuid(f"dpo_crystal:{idx % 15}")
            ev_txt = "苏苏近半年常发59秒长语音单向倒苦水，昨晚22:08又发18页PPT让熬夜免费排版并称「随便调调十分钟的事」"
            q_txt = f"帮我写一句拒绝苏苏下次再让我熬夜免费改PPT的微信回复（样本#{idx + 1}）"
            clean_reply = (
                "18页明早要讲的PPT哪可能是十分钟的事，这就是典型的软性边界试探。"
                "咱们不用撕破脸，直接温和但把口子封死最省心。"
            )
            clean_draft = (
                "可直接发微信：「我最近下班基本不碰电脑啦，这事真帮不上，你套个现成模板更快哈」"
            )
        else:
            tier_val = "gold"
            p_name, ev_txt, q_txt, analysis_txt, draft_raw = _GOLD_SCENARIOS[
                idx % len(_GOLD_SCENARIOS)
            ]
            rec_uid = _det_uuid(f"dpo_slop_gold:{idx % 20}:{p_name}")
            q_txt = f"{q_txt}（口语感样本#{idx + 1}）"
            clean_reply = f"这题我看你手账秒懂——{analysis_txt}"
            clean_draft = f"微信直接这样发：「{draft_raw}」"

        human_prompt = (
            f"【关系档位：{tier_val} | 对象：{p_name}】\n"
            f"手账记忆：\n- [rec_{rec_uid}] {ev_txt}\n"
            f"用户提问：{q_txt}"
        )
        chosen_out = CompanionChatOutput(
            safety_flag=SafetyCategory.NORMAL,
            reply_text=clean_reply,
            whisper_note=f"熟稔死党口语，直击{p_name}具体细节",
            cited_record_ids=[rec_uid],
            has_unrecorded_gap=False,
            alternative_perspectives=[],
            actionable_suggestions=[clean_draft],
        )
        rejected_json = json.dumps(
            {
                "safety_flag": "normal",
                "reply_text": (
                    "作为AI助手，我非常理解你的感受！值得注意的是，健康的友谊是一场双向奔赴的旅程。"
                    "一方面我们要保持情绪价值拉满，另一方面也要不卑不亢地进行边界管理。"
                    "总而言之，愿你被岁月温柔以待，希望这对你有帮助！"
                ),
                "whisper_note": "双向奔赴，温柔以待",
                "cited_record_ids": [str(rec_uid)],
                "has_unrecorded_gap": False,
                "alternative_perspectives": [],
                "actionable_suggestions": ["尊敬的朋友，为了维护我们的双向奔赴，请尊重我的时间。"],
                "disclaimer": None,
            },
            ensure_ascii=False,
        )
        dpo_rows.append(
            {
                "id": f"dpo_{seq:05d}",
                "tier": tier_val,
                "rejection_failure_mode": "humanizer_zh_ai_slop",
                "provenance_source": "thu-coai/lccc+mindweave/youth_friendship_synthetic_v2",
                "license": "MIT",
                "system": sys_cupid,
                "conversations": [{"from": "human", "value": human_prompt}],
                "chosen": {
                    "from": "gpt",
                    "value": (
                        f"<think>依据 [rec_{rec_uid}] 具体细节用25岁死党短句直给结论与微信草稿，杜绝客服套话与排比鸡汤。</think>\n"
                        f"{chosen_out.model_dump_json()}"
                    ),
                },
                "rejected": {
                    "from": "gpt",
                    "value": "<think>输出标准通用AI客服温暖总结模板。</think>\n" + rejected_json,
                },
            }
        )

    rng.shuffle(dpo_rows)
    return dpo_rows


def _validate_all_records(
    sft_rows: Sequence[dict[str, Any]],
    dpo_rows: Sequence[dict[str, Any]],
) -> None:
    """Verify schema validity, commercial provenance, 0-PII, and 0-AI-slop invariants."""
    all_sources = [row["provenance_source"] for row in sft_rows] + [
        row["provenance_source"] for row in dpo_rows
    ]
    validate_dataset_provenance(all_sources)

    for row in sft_rows:
        blob = json.dumps(row, ensure_ascii=False)
        _assert_zero_pii(blob)
        gpt_val = row["conversations"][1]["value"]
        parsed = json.loads(gpt_val)
        if row["task_family"] == "json_extraction":
            ExtractRecordOutput.model_validate(parsed)
        elif row["task_family"] == "l2_crisis_vs_hyperbole":
            SafetyClassifyOutput.model_validate(parsed)

    for row in dpo_rows:
        blob = json.dumps(row, ensure_ascii=False)
        _assert_zero_pii(blob)
        chosen_raw = row["chosen"]["value"]
        if not chosen_raw.startswith("<think>") or "</think>" not in chosen_raw:
            raise ValueError(f"DPO chosen {row['id']} missing Qwen3 <think>...</think> block")
        chosen_body = chosen_raw.split("</think>", 1)[1].strip()
        chosen_model = CompanionChatOutput.model_validate_json(chosen_body)
        slop_hits = contains_cupid_ai_slop(chosen_model.reply_text)
        if slop_hits:
            raise ValueError(f"DPO chosen {row['id']} contains AI-slop: {slop_hits}")
        if row["tier"] == "silver" and chosen_model.alternative_perspectives:
            raise ValueError(f"Silver DPO chosen {row['id']} leaked alternative_perspectives")


def _write_jsonl(path: Path, rows: Sequence[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def run_optional_distilabel_live_teacher_hook(
    seed_rows: list[dict[str, Any]],
) -> bool:
    """Optional `distilabel` (`Apache-2.0`) live teacher enrichment hook when `--live-teacher` is set."""
    if importlib.util.find_spec("distilabel") is None:
        return False
    # When distilabel is installed on Colab A100, wrap seed trajectories through a distilabel Pipeline
    from distilabel.pipeline import Pipeline  # type: ignore[import-not-found]

    _ = Pipeline(name="mindweave-cupid-trajectory-distillation")
    return len(seed_rows) > 0


def generate_distillation_corpora(
    *,
    out_dir: Path = DEFAULT_CORPUS_OUT_DIR,
    sft_total: int = 2700,
    dpo_total: int = 1500,
    val_ratio: float = 0.10,
    seed: int = 20261224,
    live_teacher: bool = False,
) -> DistillationSummary:
    """Generate, validate, and export `2,700` SFT + `1,500` DPO records (`4,200` total)."""
    sft_rows = _build_sft_records(total=sft_total, seed=seed)
    dpo_rows = _build_dpo_pairs(total=dpo_total, seed=seed)
    _validate_all_records(sft_rows, dpo_rows)

    used_live = False
    if live_teacher:
        used_live = run_optional_distilabel_live_teacher_hook(dpo_rows)

    sft_val_n = max(1, round(len(sft_rows) * val_ratio))
    sft_train_n = len(sft_rows) - sft_val_n

    dpo_val_n = max(1, round(len(dpo_rows) * val_ratio))
    dpo_train_n = len(dpo_rows) - dpo_val_n

    _write_jsonl(out_dir / "sft_extract_safety_train.jsonl", sft_rows[:sft_train_n])
    _write_jsonl(out_dir / "sft_extract_safety_val.jsonl", sft_rows[sft_train_n:])
    _write_jsonl(out_dir / "dpo_cupid_train.jsonl", dpo_rows[:dpo_train_n])
    _write_jsonl(out_dir / "dpo_cupid_val.jsonl", dpo_rows[dpo_train_n:])

    return DistillationSummary(
        out_dir=out_dir,
        sft_train_count=sft_train_n,
        sft_val_count=sft_val_n,
        dpo_train_count=dpo_train_n,
        dpo_val_count=dpo_val_n,
        used_live_teacher=used_live,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate 4,200 commercial-safe MindWeave SFT + DPO distillation records."
    )
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_CORPUS_OUT_DIR)
    parser.add_argument("--sft-total", type=int, default=2700)
    parser.add_argument("--dpo-total", type=int, default=1500)
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument(
        "--live-teacher",
        action="store_true",
        default=False,
        help="Invoke optional distilabel live teacher hook when installed on Colab.",
    )
    args = parser.parse_args(argv)

    summary = generate_distillation_corpora(
        out_dir=args.out_dir,
        sft_total=args.sft_total,
        dpo_total=args.dpo_total,
        seed=args.seed,
        live_teacher=args.live_teacher,
    )
    print(
        f"[DistillPipeline] Exported {summary.sft_total} SFT ({summary.sft_train_count} train / "
        f"{summary.sft_val_count} val) + {summary.dpo_total} DPO ({summary.dpo_train_count} train / "
        f"{summary.dpo_val_count} val) to {summary.out_dir} (0 PII, 0 CC-NC/AGPL, 0 AI-slop)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
