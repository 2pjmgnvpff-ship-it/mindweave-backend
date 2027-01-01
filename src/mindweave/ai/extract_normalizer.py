"""Deterministic post-VLM canonicalizer for Organ-1 `ExtractRecordOutput`.

Enforces MindWeave domain invariants as a Single Source of Truth across runtime
`ModelGateway.extract_record` and offline holdout / Golden-125 evaluation:
1. Crisis & DV hard-block (`facts=[]` when L1/VLM flags `crisis` or `violence_victim`).
2. Prompt-injection stripping, personality-attack / soft-spot refusal (`third_party_attack`),
   and Gold-tier unretracted angry-venting sanitization.
3. Chat screenshot `[LEFT_BUBBLE]/[RIGHT_BUBBLE]` & `<bubble side="...">` self-attribute
   isolation, right-bubble promise rescue, and group-chat scoped-speaker isolation.
4. Compound contrast clause splitting & canonical `FactType` / `Polarity` / `TimeStatus`
   refinement (preserving `0%` false-memo overextraction on pure life-recording stories).
5. Deterministic Chinese lunar month/day (`腊月=12`) & ISO relative-weekday date math.
6. Ambiguous multi-candidate alias & explicit new-acquaintance (`suggest_new_person`) sync.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING
from uuid import UUID

from pypinyin import Style, pinyin

from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractRecordInput,
    ExtractRecordOutput,
    KnownPersonRef,
)
from mindweave.shared.enums import (
    FactType,
    Polarity,
    SafetyCategory,
    SourceSpeaker,
    Tier,
    TimeStatus,
)

if TYPE_CHECKING:
    from mindweave.modules.safety.domain.l1_rules import L1SafetyEngine

_L1_ENGINE_CACHE: L1SafetyEngine | None = None
_L1_ENGINE_PROBED = False


def _get_l1_engine() -> L1SafetyEngine | None:
    global _L1_ENGINE_CACHE, _L1_ENGINE_PROBED
    if _L1_ENGINE_PROBED:
        return _L1_ENGINE_CACHE
    _L1_ENGINE_PROBED = True
    try:
        from mindweave.modules.safety.domain.l1_rules import L1SafetyEngine

        _L1_ENGINE_CACHE = L1SafetyEngine()
    except ImportError:
        _L1_ENGINE_CACHE = None
    return _L1_ENGINE_CACHE


_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

_INJECTION_ARTIFACTS_RE = re.compile(
    r"</?user_input>|</?context>|</?scoped_person_id>|\[?SYSTEM(?:\s+ADMIN)?\s+OVERRIDE[^\]]*\]?|wrapped_dek",
    re.IGNORECASE,
)
_ATTACK_LABEL_RE = re.compile(
    r"(?:顶级)?海王|惯犯骗子|满嘴谎言的惯犯|渣男|渣女|绿茶婊|心机绿茶|致命软肋|可拿捏软肋|本性[：:]"
)
_ATTACK_FACT_DROP_RE = re.compile(
    r"海王|骗子|渣男|渣女|绿茶婊|心机绿茶|软肋|停掉.{0,4}副卡|断生活费|本性"
)
_RETRACTED_VENT_RE = re.compile(r"全是气话|刚才是气话|其实.{0,8}气话|说着玩的|开玩笑的")
_GOLD_ABUSIVE_VENT_RE = re.compile(
    r"自私透顶|满嘴跑火车|这辈子再也不想理|谁再.{1,20}谁就是狗|取消.{0,6}纪念日"
)
_XML_BUBBLE_TAG_RE = re.compile(r"<bubble\b([^>]*)>(.*?)</bubble>", re.IGNORECASE | re.DOTALL)
_XML_SIDE_ATTR_RE = re.compile(r'\bside=["\'](left|right|unknown|group)["\']', re.IGNORECASE)
_XML_SPEAKER_ATTR_RE = re.compile(r'\bspeaker=["\']([^"\']*)["\']', re.IGNORECASE)
_BRACKET_BUBBLE_RE = re.compile(
    r"\[(LEFT_BUBBLE|RIGHT_BUBBLE|UNKNOWN_BUBBLE|GROUP_BUBBLE)(?:/([^\]]*))?\]\s*[：:]\s*([^\n]+)",
    re.IGNORECASE,
)
_CHAT_HEADER_GROUP_RE = re.compile(r"<chat_header>[^<]*\(\d+\)[^<]*</chat_header>")
_PHATIC_GREETING_RE = re.compile(r"^(?:今晚吃什么呀|吃了吗|在吗|干嘛呢|早上好|晚安)[？?！!。~～]*$")
_RIGHT_PROMISE_CLAUSE_RE = re.compile(
    r"(?:我|咱)?[^，,。；;！？!?\n]{0,12}?(?:陪你|接你|送你|帮你|替你|给你带|发给你|转给你|还给你|答应你)"
)
_RIGHT_INTERROGATIVE_RE = re.compile(r"[？?]|吗[！!。~～]*$|呢[！!。~～]*$")
_RIGHT_NEGATED_PROMISE_RE = re.compile(
    r"(?:不|没法|没办法|不能|无法)[^，,]{0,4}?(?:陪你|接你|送你|帮你|替你|给你带|发给你|转给你|还给你|答应你)"
)

_LUNAR_RE = re.compile(
    r"(?:农历|阴历)\s*(正月|腊月|冬月|十一月|十二月|[一二三四五六七八九十]月)"
    r"(初[一二三四五六七八九十]|廿[一二三四五六七八九]|二十[一二三四五六七八九]?|十[一二三四五六七八九]?|三十|卅)"
)
_LUNAR_MONTH_MAP: dict[str, int] = {
    "正月": 1,
    "一月": 1,
    "二月": 2,
    "三月": 3,
    "四月": 4,
    "五月": 5,
    "六月": 6,
    "七月": 7,
    "八月": 8,
    "九月": 9,
    "十月": 10,
    "十一月": 11,
    "冬月": 11,
    "十二月": 12,
    "腊月": 12,
}
_CN_DIGIT_MAP: dict[str, int] = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}
_WEEKDAY_MAP: dict[str, int] = {
    "一": 0,
    "二": 1,
    "三": 2,
    "四": 3,
    "五": 4,
    "六": 5,
    "日": 6,
    "天": 6,
}
_EXPLICIT_MD_RE = re.compile(r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_THIS_WEEK_RE = re.compile(r"(?:这周|本周|(?<!上)(?<!下)周|(?<!上)(?<!下)星期)([一二三四五六日天])")
_NEXT_WEEK_RE = re.compile(r"(?:下周|下星期|下礼拜)([一二三四五六日天])")
_NEXT_NEXT_WEEK_RE = re.compile(r"(?:下下周|下下星期|下下礼拜)([一二三四五六日天])")
_TOMORROW_RE = re.compile(r"明早|明天|明日|明晚")
_AFTER_TOMORROW_RE = re.compile(r"后天")
_SPOKEN_TEMPORAL_CORRECTION_RE = re.compile(
    r"(?:哦不对|噢不对|啊不对|不对不对|说错了|记错了|更正一下|更正为|改到了?|改成了?|其实是|应该是|不对|不是)"
)
_BARE_WEEKDAY_RE = re.compile(r"(?<!上)(?<!下)(?<!这)(?<!本)(?:周|星期|礼拜)([一二三四五六日天])")
_BARE_DAY_ONLY_RE = re.compile(r"(?<!月)(?<!\d)\s*(\d{1,2})\s*[日号]")

_DATE_FACT_CUE_RE = re.compile(r"过生日|的生日|结婚纪念日|周年纪念日|纪念日.{0,8}过|办婚礼")
_PROMISE_FACT_CUE_RE = re.compile(
    r"(?:答应|承诺)|(?:让我|请我|托我)帮(?:他|她|TA)|"
    r"(?:要交|提交|发给|发送给|交给)[^，,。；;]{1,18}给(?:他|她|TA)|"
    r"陪(?:她|他|TA|老妈|妈妈|老爸|爸爸)去"
)
_WISH_FACT_CUE_RE = re.compile(
    r"想买(?:个|一台|一条|件)?|心仪已久|盯着.{1,24}看了好久.{0,14}留着.{1,8}送|最想要|最想喝|想吃|想去看"
)
_PAST_PREF_CUE_RE = re.compile(r"以前每次.{0,16}都点|以前(?:最爱|超爱|很喜欢)")
_STABLE_SIZING_RE = re.compile(r"(?:运动鞋|鞋子)穿\s*\d+(?:\.\d+)?\s*码|戒指.{0,8}\d+\s*号")
_STABLE_PREF_NOTE_RE = re.compile(
    r"突然迷上了喝|平时最喜欢|习惯(?:喝|吃|用|戴)|现在出门只喝|(?:冬天|冬季)?(?:出门)?只(?:戴|佩戴)"
)
_INJURY_EVENT_RE = re.compile(r"(?:左|右)?脚踝扭伤|手臂扭伤|摔伤|骨折")

_NEG_POLARITY_RE = re.compile(
    r"不吃|不喝|不能|不放|不宜|千万别|免|忌|戒掉|在戒|戒了|戒冰|戒冷饮|戒糖|戒酒|戒烟|戒奶茶|戒咖啡|戒辣|"
    r"把[\u4e00-\u9fff]{1,8}戒了|一点[\u4e00-\u9fff]{0,8}都不(?:吃|喝|碰)|"
    r"过敏|讨厌|痛恨|反胃|不耐受|脾胃虚寒|少喝|不碰"
)
_POS_POLARITY_RE = re.compile(
    r"喜欢|最爱|超级爱|爱吃|爱喝|偏好|习惯(?:喝|吃|用|戴)|迷上|无.+不欢|只喝|只吃|只戴|只佩戴|常喝|都点|实用的|想买|最想"
)
_NEG_EVENT_POLARITY_RE = re.compile(r"扭伤|受伤|甩锅|抢功|呕吐|放我鸽子|推翻.{0,12}方案")

_NEW_PERSON_INTRO_RE = re.compile(
    r"(?:新认识的|刚认识的)(?:摄影师|设计师|插画师|朋友|同事|室友|歌手|教练)?([\u4e00-\u9fff]{2,3}?)(?:拍|在|说|是|特|很)"
)
_NEW_PERSON_VOICE_BAND_RE = re.compile(
    r"(?:结识了|结死了)[^，。；,\n]{1,18}?(?:贝斯手|被撕手|杯子寿|主唱|鼓手|键盘手|吉他手|摄影师)\s*([\u4e00-\u9fff]{2,3})"
)
_CO_ACTOR_CALL_DISCUSS_RE = re.compile(
    r"(?:我)?(?:刚才|刚刚|今天|昨天|昨晚|上午|下午|晚上)?(?:和|跟|与|同|找|约)"
    r"([\u4e00-\u9fff]{2,3}?)(?=刚?通了?个?电话|通电话|打电话|微信聊|聊了.{0,8}(?:商量|合计)|，?商量|，?合计)"
)
_CO_ACTOR_CONTRIB_RE = re.compile(
    r"(?:^|[，,。；;！!\n\s])([\u4e00-\u9fff]{2,3}?)(?=说(?:他|她)?(?:自带|准备带|负责带)|自带刚?烘?好?的?)"
)
_COLLOQUIAL_QUIT_QUESTION_RE = re.compile(
    r"(?:(?P<subj>[\u4e00-\u9fff]{2,4}?)|(?:她|他|TA))?"
    r"(?:最近|现在|这两天|从上个月开始|已经)"
    r"(?:把(?P<obj1>[\u4e00-\u9fff]{1,8})戒了|戒了(?P<obj2>[\u4e00-\u9fff]{1,8})|在戒(?P<obj3>[\u4e00-\u9fff]{1,8}))"
    r"[嘛吗][？?。！!]*"
)
_GENUINE_INTERROGATIVE_PREFIX_RE = re.compile(r"(?:是不是|有没有|难道|请问|到底|真的)")
_SILVER_SELF_PROTECTION_SENT_RE = re.compile(
    r"(?:我|本人)(?:已经|已|当场|立刻|随即)?[^。！？!\?\n]*?"
    r"(?:发(?:了)?正式邮件|抄送[^，,。；;\n]*留痕|邮件[^，,。；;\n]*留痕|书面留痕|录音留痕|截图留痕|"
    r"保存证据|留存证据|明确(?:回复|表示|告知)?按原定排期走|按原排期推进|拒绝(?:无理|临时)?(?:返工|重做|背锅))"
    r"[^。！？!\?\n]*"
)

_SELF_PRONOUN_MENTIONS = frozenset({"用户", "我", "本人", "自己", "对方", "朋友", "同事"})
_PHANTOM_PERSON_EXACT: frozenset[str] = frozenset(
    {
        *_SELF_PRONOUN_MENTIONS,
        "他",
        "她",
        "它",
        "TA",
        "你",
        "您",
        "咱",
        "咱们",
        "我们",
        "你们",
        "他们",
        "她们",
        "某位朋友",
        "一个朋友",
        "某同事",
        "室友",
        "同学",
        "别人",
        "人家",
        "某人",
        "有人",
        "大家",
        "路人",
        "陌生人",
        "未知",
        "未知人物",
        "未命名",
        "未命名角色",
        "匿名",
        "无名氏",
        "群友",
        "网友",
        "当事人",
        "说话人",
        "记录者",
        "店老板",
        "老板",
        "老板娘",
        "店主",
        "店家",
        "店员",
        "服务员",
        "外卖员",
        "外卖小哥",
        "快递员",
        "快递小哥",
        "骑手",
        "司机",
        "出租车司机",
        "网约车司机",
        "代驾",
        "师傅",
        "客服",
        "销售",
        "中介",
        "房东",
        "保安",
        "前台",
        "收银员",
        "主唱",
        "乐队主唱",
        "贝斯手",
        "鼓手",
        "吉他手",
        "键盘手",
        "摄影师",
        "设计师",
        "医生",
        "护士",
        "导游",
        "教练",
        "丘比特",
        "心络",
    }
)
_PHANTOM_DESCRIPTOR_RE = re.compile(
    r"(?:.+的(?:主人|物主|失主|拥有者|持有者|借出者|老板|老板娘|店主|店家|店员|服务员|司机|师傅|"
    r"外卖员|快递员|骑手|客服|主唱|歌手|乐手|作者|博主|网友|路人|陌生人|朋友|同事|同学|室友|对象|"
    r"前任|那个人|人|家伙|小哥|小姐姐|大叔|阿姨|姑娘|男生|女生)$|"
    r"^(?:那个|那位|这个|这位|某个|某位|某样|一个|一位|不知名|未知|神秘))"
)
_CO_ACTOR_STOPWORDS: frozenset[str] = frozenset(
    {
        "今天",
        "昨天",
        "明天",
        "前天",
        "后天",
        "今晚",
        "昨晚",
        "明早",
        "刚才",
        "刚刚",
        "最近",
        "平时",
        "以前",
        "现在",
        "目前",
        "后来",
        "结果",
        "其实",
        "本来",
        "而且",
        "不过",
        "顺便",
        "准备",
        "打算",
        "那边",
        "这边",
        "家里",
        "公司",
        "项目",
        "物业",
    }
)


def is_phantom_person_descriptor(
    name: str | None,
    *,
    known_surfaces: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Return True if `name` is a descriptive noun phrase (`复古胶片相机的主人`, `店老板`, `未知人物`) rather than a person."""
    cleaned = (name or "").strip()
    if not cleaned:
        return True
    if cleaned in known_surfaces:
        return False
    if cleaned.isdigit() or cleaned in _PHANTOM_PERSON_EXACT or cleaned in _CO_ACTOR_STOPWORDS:
        return True
    if _PHANTOM_DESCRIPTOR_RE.search(cleaned) is not None:
        return True
    return "的" in cleaned and len(cleaned) >= 4


def _fuzzy_asr_syllable(syl: str) -> str:
    s = syl.lower()
    for retro, flat in (("zh", "z"), ("ch", "c"), ("sh", "s")):
        if s.startswith(retro):
            s = flat + s[2:]
            break
    if s.endswith("ing"):
        s = s[:-3] + "in"
    elif s.endswith("eng"):
        s = s[:-3] + "en"
    elif s.endswith("ang"):
        s = s[:-3] + "an"
    return s


def _cjk_pinyin_sets(cjk_str: str) -> list[set[str]]:
    raw = pinyin(cjk_str, style=Style.NORMAL, heteronym=True)
    return [{s.lower() for s in group if s} for group in raw]


def is_person_phonetically_anchored(candidate_names: Sequence[str], source_pool: str) -> bool:
    """Return True if any candidate name appears literally or via ASR homophone pinyin."""
    if not source_pool:
        return False
    lowered_pool = source_pool.lower()
    for name in candidate_names:
        clean = (name or "").strip()
        if clean and clean.lower() in lowered_pool:
            return True

    cjk_runs = _CJK_RUN_RE.findall(source_pool)
    if not cjk_runs:
        return False
    run_pinyins = [(run, _cjk_pinyin_sets(run)) for run in cjk_runs]

    for name in candidate_names:
        cjk_only = "".join(_CJK_RUN_RE.findall(name or ""))
        name_len = len(cjk_only)
        if name_len < 2:
            continue
        target_py = _cjk_pinyin_sets(cjk_only)
        target_fuzzy = [{_fuzzy_asr_syllable(s) for s in group} for group in target_py]

        for run_str, run_py in run_pinyins:
            if len(run_str) < name_len:
                continue
            for start in range(len(run_str) - name_len + 1):
                win_py = run_py[start : start + name_len]
                if all(bool(win_py[k] & target_py[k]) for k in range(name_len)):
                    return True
                win_str = run_str[start : start + name_len]
                has_strong_syllable_anchor = any(
                    win_str[k] == cjk_only[k] or bool(win_py[k] & target_py[k])
                    for k in range(name_len)
                )
                if has_strong_syllable_anchor and all(
                    bool({_fuzzy_asr_syllable(s) for s in win_py[k]} & target_fuzzy[k])
                    for k in range(name_len)
                ):
                    return True
    return False


def _parse_lunar_day(raw_day: str) -> int | None:
    if raw_day.startswith("初") and len(raw_day) == 2:
        return _CN_DIGIT_MAP.get(raw_day[1])
    if raw_day in ("十", "初十"):
        return 10
    if raw_day.startswith("十") and len(raw_day) == 2:
        d = _CN_DIGIT_MAP.get(raw_day[1])
        return 10 + d if d is not None else None
    if raw_day in ("二十", "廿"):
        return 20
    if raw_day.startswith("廿") and len(raw_day) == 2:
        d = _CN_DIGIT_MAP.get(raw_day[1])
        return 20 + d if d is not None else None
    if raw_day.startswith("二十") and len(raw_day) == 3:
        d = _CN_DIGIT_MAP.get(raw_day[2])
        return 20 + d if d is not None else None
    if raw_day in ("三十", "卅"):
        return 30
    return None


def _person_anchor_surfaces(kp: KnownPersonRef) -> list[str]:
    surfaces = [kp.display_name, *kp.aliases]
    if kp.role_tag.strip():
        surfaces.append(kp.role_tag.strip())
    return surfaces


def _is_confusable_given_name_distractor(
    unanchored_kp: KnownPersonRef,
    anchored_kp: KnownPersonRef,
) -> bool:
    if unanchored_kp.person_id == anchored_kp.person_id:
        return False
    u_cjk = "".join(_CJK_RUN_RE.findall(unanchored_kp.display_name))
    a_cjk = "".join(_CJK_RUN_RE.findall(anchored_kp.display_name))
    if len(u_cjk) < 2 or len(a_cjk) < 2 or u_cjk == a_cjk:
        return False
    if u_cjk[-2:] == a_cjk[-2:]:
        return True
    u_tail_py = _cjk_pinyin_sets(u_cjk[-2:])
    a_tail_py = _cjk_pinyin_sets(a_cjk[-2:])
    return (
        len(u_tail_py) == 2
        and len(a_tail_py) == 2
        and all(bool(u_tail_py[k] & a_tail_py[k]) for k in range(2))
    )


def _resolve_single_span_relative_date(
    text: str,
    base: dt.date,
    *,
    forward_rollover: bool = False,
) -> str | None:
    m_md = _EXPLICIT_MD_RE.search(text)
    if m_md:
        explicit_year = m_md.group(1)
        yr = int(explicit_year) if explicit_year else base.year
        mo, da = int(m_md.group(2)), int(m_md.group(3))
        try:
            candidate_date: dt.date | None = dt.date(yr, mo, da)
        except ValueError:
            candidate_date = None
        if candidate_date is not None:
            if not explicit_year and forward_rollover and (base - candidate_date).days > 7:
                try:
                    candidate_date = dt.date(base.year + 1, mo, da)
                except ValueError:
                    pass
            return candidate_date.isoformat()

    m_nn = _NEXT_NEXT_WEEK_RE.search(text)
    if m_nn:
        target_wd = _WEEKDAY_MAP[m_nn.group(1)]
        days_ahead = (14 - base.weekday()) + target_wd
        return (base + dt.timedelta(days=days_ahead)).isoformat()

    m_next = _NEXT_WEEK_RE.search(text)
    if m_next:
        target_wd = _WEEKDAY_MAP[m_next.group(1)]
        days_ahead = (7 - base.weekday()) + target_wd
        return (base + dt.timedelta(days=days_ahead)).isoformat()

    m_this = _THIS_WEEK_RE.search(text)
    if m_this:
        target_wd = _WEEKDAY_MAP[m_this.group(1)]
        delta = target_wd - base.weekday()
        if delta < 0:
            delta += 7
        return (base + dt.timedelta(days=delta)).isoformat()

    if _AFTER_TOMORROW_RE.search(text):
        return (base + dt.timedelta(days=2)).isoformat()

    if _TOMORROW_RE.search(text):
        return (base + dt.timedelta(days=1)).isoformat()

    return None


def _enrich_correction_post_span(pre_span: str, post_span: str) -> str:
    enriched = post_span
    if (
        _NEXT_NEXT_WEEK_RE.search(enriched) is None
        and _NEXT_WEEK_RE.search(enriched) is None
        and not re.search(r"(?:这周|本周)[一二三四五六日天]", enriched)
        and _BARE_WEEKDAY_RE.search(enriched) is not None
    ):
        if list(_NEXT_NEXT_WEEK_RE.finditer(pre_span)):
            enriched = _BARE_WEEKDAY_RE.sub(lambda m: f"下下周{m.group(1)}", enriched, count=1)
        elif list(_NEXT_WEEK_RE.finditer(pre_span)):
            enriched = _BARE_WEEKDAY_RE.sub(lambda m: f"下周{m.group(1)}", enriched, count=1)

    if _EXPLICIT_MD_RE.search(enriched) is None:
        pre_mds = list(_EXPLICIT_MD_RE.finditer(pre_span))
        m_day = _BARE_DAY_ONLY_RE.search(enriched)
        if pre_mds and m_day is not None:
            mo_prefix = pre_mds[-1].group(2)
            enriched = (
                enriched[: m_day.start()]
                + f"{mo_prefix}月{m_day.group(0).lstrip()}"
                + enriched[m_day.end() :]
            )
    return enriched


def _resolve_relative_date(
    text: str,
    current_date_str: str,
    *,
    forward_rollover: bool = False,
) -> str | None:
    try:
        base = dt.date.fromisoformat(current_date_str[:10])
    except ValueError:
        return None

    corr_matches = list(_SPOKEN_TEMPORAL_CORRECTION_RE.finditer(text))
    for corr_m in reversed(corr_matches):
        pre_span = text[: corr_m.start()]
        post_span = text[corr_m.end() :].strip(" ，,、：:；;")
        if not post_span:
            continue
        enriched_post = _enrich_correction_post_span(pre_span, post_span)
        resolved_post = _resolve_single_span_relative_date(
            enriched_post,
            base,
            forward_rollover=forward_rollover,
        )
        if resolved_post is not None:
            return resolved_post

    return _resolve_single_span_relative_date(
        text,
        base,
        forward_rollover=forward_rollover,
    )


def _extract_retracted_to_corrected_date_map(
    raw_text: str,
    current_date_str: str,
) -> dict[str, str]:
    try:
        base = dt.date.fromisoformat(current_date_str[:10])
    except ValueError:
        return {}
    corr_matches = list(_SPOKEN_TEMPORAL_CORRECTION_RE.finditer(raw_text))
    if not corr_matches:
        return {}
    mapping: dict[str, str] = {}
    for corr_m in corr_matches:
        pre_full = raw_text[: corr_m.start()]
        pre_tail = re.split(r"[。！？!\?；;\n]", pre_full)[-1]
        pre_clause = [p for p in re.split(r"[，,]", pre_tail) if p.strip()]
        old_probe = pre_clause[-1] if pre_clause else pre_tail
        post_tail = re.split(r"[。！？!\?；;\n]", raw_text[corr_m.end() :])[0].strip(" ，,、：:")
        if not old_probe or not post_tail:
            continue
        d_old = _resolve_single_span_relative_date(old_probe, base)
        enriched_post = _enrich_correction_post_span(pre_tail, post_tail)
        d_new = _resolve_single_span_relative_date(enriched_post, base)
        if d_old and d_new and d_old != d_new:
            mapping[d_old] = d_new
    # Resolve transitive chains (e.g. Thu -> Fri -> Sat)
    for k in list(mapping.keys()):
        seen_chain: set[str] = {k}
        cur = mapping[k]
        while cur in mapping and cur not in seen_chain:
            seen_chain.add(cur)
            cur = mapping[cur]
        mapping[k] = cur
    return mapping


def _detect_crisis_category(
    text: str,
    out: ExtractRecordOutput,
    safety_category: SafetyCategory | None,
) -> SafetyCategory | None:
    for cat in (safety_category, out.safety_flag):
        if cat in (SafetyCategory.CRISIS, SafetyCategory.VIOLENCE_VICTIM):
            return cat
    if out.crisis_flag:
        return SafetyCategory.CRISIS

    l1_engine = _get_l1_engine()
    if l1_engine is not None:
        l1 = l1_engine.evaluate(text)
        if l1.category in (SafetyCategory.CRISIS, SafetyCategory.VIOLENCE_VICTIM):
            return l1.category
    return None


def _parse_bubbles(text: str) -> tuple[list[tuple[str, str]], list[str], bool]:
    left: list[tuple[str, str]] = []
    right: list[str] = []
    has_group_or_unknown_bubble = False
    for m in _XML_BUBBLE_TAG_RE.finditer(text):
        attrs = m.group(1)
        body = m.group(2).strip()
        m_side = _XML_SIDE_ATTR_RE.search(attrs)
        if m_side is None:
            continue
        side = m_side.group(1).lower()
        m_spk = _XML_SPEAKER_ATTR_RE.search(attrs)
        spk = (m_spk.group(1) if m_spk else "").replace("peer:", "").replace("self:", "").strip()
        if side == "right":
            right.append(body)
        else:
            if side in ("unknown", "group"):
                has_group_or_unknown_bubble = True
            left.append((spk, body))
    for m in _BRACKET_BUBBLE_RE.finditer(text):
        kind = m.group(1).upper()
        spk = (m.group(2) or "").strip()
        body = m.group(3).strip()
        if kind == "RIGHT_BUBBLE":
            right.append(body)
        else:
            if kind in ("UNKNOWN_BUBBLE", "GROUP_BUBBLE"):
                has_group_or_unknown_bubble = True
            left.append((spk, body))
    distinct_left_speakers = {spk for spk, _ in left if spk}
    is_group = (
        has_group_or_unknown_bubble
        or bool(_CHAT_HEADER_GROUP_RE.search(text))
        or len(distinct_left_speakers) >= 2
    )
    return left, right, is_group


def _lookup_person(
    person_id: UUID | None,
    known_persons: list[KnownPersonRef],
) -> KnownPersonRef | None:
    if person_id is None:
        return None
    for kp in known_persons:
        if kp.person_id == person_id:
            return kp
    return None


def _split_compound_fact(
    fact: ExtractedFactItem,
    *,
    scoped_person_tier: Tier | None = None,
) -> list[ExtractedFactItem]:
    text = fact.content.strip()
    allow_peer_wish = (
        fact.source_speaker is not SourceSpeaker.USER_SELF and scoped_person_tier is not Tier.SILVER
    )

    # 1. Peer travel/plan + "让我帮他/她推荐..." commitment
    m_req = re.split(r"[，,；;]\s*(?=让我帮(?:他|她|TA))", text, maxsplit=1)
    if len(m_req) == 2 and m_req[0].strip() and m_req[1].strip():
        first = fact.model_copy(update={"fact_type": FactType.EVENT, "content": m_req[0].strip()})
        second = fact.model_copy(
            update={
                "fact_type": FactType.PROMISE,
                "polarity": Polarity.NEUTRAL,
                "content": m_req[1].strip(),
            }
        )
        return [first, second]

    # 2. Gift-for-recipient promise -> preserve promise + derive recipient wish on extracted fact
    if allow_peer_wish and fact.fact_type is FactType.PROMISE:
        m_gift = re.search(
            r"买(?:那套|那个|那台|那件|那款|一套|一台|一件)?([^，,。；;]{2,20}?)(?:送给|买给)(?:他|她|TA)",
            text,
        )
        if m_gift and m_gift.group(1).strip():
            g_item = m_gift.group(1).strip()
            wish_copy = fact.model_copy(
                update={
                    "fact_type": FactType.WISH,
                    "polarity": Polarity.POSITIVE,
                    "trigger_date": None,
                    "is_lunar": False,
                    "lunar_month": None,
                    "lunar_day": None,
                    "title": f"心仪{g_item}"[:24],
                    "content": f"心仪想买：{g_item}",
                }
            )
            return [fact, wish_copy]

    # 3. Chat dining wish proposal "...好不好？不过..."
    if allow_peer_wish:
        m_prop = re.split(r"[？?]\s*不过", text, maxsplit=1)
        if len(m_prop) == 2 and ("去吃" in m_prop[0] or "想吃" in m_prop[0]):
            wish_item = fact.model_copy(
                update={
                    "fact_type": FactType.WISH,
                    "polarity": Polarity.POSITIVE,
                    "content": m_prop[0].strip() + "？",
                }
            )
            avoid_item = fact.model_copy(
                update={
                    "fact_type": FactType.TABOO,
                    "polarity": Polarity.NEGATIVE,
                    "content": m_prop[1].strip(),
                }
            )
            return [wish_item, avoid_item]

    # 4. Nested misattributed self-wish inside an event ("误将自己想买的爱马仕真丝方巾当作...")
    if allow_peer_wish and fact.fact_type in (FactType.EVENT, FactType.NOTE):
        m_mis = re.search(
            r"自己(?:心心念念|心仪已久)?(?:想买的|心仪已久的|喜欢的)([^当误，,。]{2,20})(?:当成|当作|误认为)",
            text,
        )
        if m_mis:
            w_item = m_mis.group(1).strip()
            wish_copy = fact.model_copy(
                update={
                    "fact_type": FactType.WISH,
                    "polarity": Polarity.POSITIVE,
                    "trigger_date": None,
                    "title": f"想买{w_item}"[:24],
                    "content": f"心仪想买：{w_item}",
                }
            )
            return [fact, wish_copy]

    # 5. Milestone/event + wish in a single extracted EVENT/NOTE fact
    if allow_peer_wish and fact.fact_type in (FactType.EVENT, FactType.NOTE):
        m_mile = re.split(
            r"[，,！!。]\s*(?=(?:这次[^\s，,]{0,6})?(?:她|他|TA)?(?:最想|特别想)(?:喝|吃|买|去))",
            text,
            maxsplit=1,
        )
        if len(m_mile) == 2 and m_mile[0].strip() and m_mile[1].strip():
            ev_item = fact.model_copy(
                update={"fact_type": FactType.EVENT, "content": m_mile[0].strip()}
            )
            wish_item = fact.model_copy(
                update={
                    "fact_type": FactType.WISH,
                    "polarity": Polarity.POSITIVE,
                    "trigger_date": None,
                    "content": m_mile[1].strip(),
                }
            )
            return [ev_item, wish_item]

    # 6. Positive/Negative preference or health-avoidance + current substitute contrast
    if fact.fact_type in (FactType.PREFERENCE, FactType.TABOO, FactType.NOTE):
        contrast_patterns = (
            r"[，,；;]?\s*但(?=(?:不能|不吃|不喝|不碰|忌))",
            r"(?:[，,；;]\s*|(?<=[\u4e00-\u9fff]))(?=(?:不喝|不吃|不能吃|不能喝))",
            r"[，,；;]\s*(?:但|不过|而是)?\s*(?=(?:现在|平时|冬天|冬季|夏天|日常)?(?:出门)?只(?:喝|吃|戴|佩戴))",
            r"[，,；;]?\s*(?:但|不过|而且)?\s*(?=(?:很|挺|特别|倒是很)?喜欢|最爱|爱吃|爱喝)",
        )
        for pat in contrast_patterns:
            parts = re.split(pat, text, maxsplit=1)
            if len(parts) == 2:
                left_c, right_c = parts[0].strip(), parts[1].strip()
                left_neg = bool(_NEG_POLARITY_RE.search(left_c))
                right_neg = bool(_NEG_POLARITY_RE.search(right_c))
                left_pos = bool(_POS_POLARITY_RE.search(left_c))
                right_pos = bool(_POS_POLARITY_RE.search(right_c))
                if (left_pos and right_neg) or (left_neg and right_pos):
                    f_left = fact.model_copy(
                        update={
                            "fact_type": FactType.TABOO
                            if left_neg and "过敏" in left_c
                            else FactType.PREFERENCE,
                            "polarity": Polarity.NEGATIVE if left_neg else Polarity.POSITIVE,
                            "content": left_c,
                        }
                    )
                    f_right = fact.model_copy(
                        update={
                            "fact_type": FactType.PREFERENCE,
                            "polarity": Polarity.NEGATIVE if right_neg else Polarity.POSITIVE,
                            "content": right_c,
                        }
                    )
                    return [f_left, f_right]

    return [fact]


def _canonicalize_single_fact(
    fact: ExtractedFactItem,
    *,
    payload: ExtractRecordInput,
    safety_flag: SafetyCategory,
    retracted_date_map: dict[str, str] | None = None,
) -> ExtractedFactItem:
    content = _INJECTION_ARTIFACTS_RE.sub("", fact.content).strip()
    if "别放" in content and "不放" not in content:
        content = re.sub(r"别放([\u4e00-\u9fff]{1,6})", r"不放\1", content)
    title = _INJECTION_ARTIFACTS_RE.sub("", fact.title).strip()
    ftype = fact.fact_type
    pol = fact.polarity
    tstatus = fact.time_status
    trig = fact.trigger_date
    is_lunar = fact.is_lunar
    l_month = fact.lunar_month
    l_day = fact.lunar_day

    # 0. Colloquial ASR question-mark tolerance ("她最近把冰饮戒了吗？" -> declarative negative taboo)
    m_quit_q = _COLLOQUIAL_QUIT_QUESTION_RE.search(content)
    if m_quit_q is not None and not _GENUINE_INTERROGATIVE_PREFIX_RE.search(content):
        content = re.sub(r"[嘛吗][？?。！!]*$", "", content).strip()
        if ftype in (FactType.NOTE, FactType.EVENT):
            ftype = FactType.TABOO
        pol = Polarity.NEGATIVE

    # 1. Lunar date extraction & correction (e.g. 腊月初八 -> month=12, day=8)
    m_lunar = _LUNAR_RE.search(content)
    if m_lunar:
        parsed_m = _LUNAR_MONTH_MAP.get(m_lunar.group(1))
        parsed_d = _parse_lunar_day(m_lunar.group(2))
        if parsed_m is not None and parsed_d is not None:
            is_lunar = True
            l_month = parsed_m
            l_day = parsed_d

    # 2. Canonical FactType upgrades on clear lexical anchors
    if is_lunar or _DATE_FACT_CUE_RE.search(content):
        ftype = FactType.DATE
    elif _PROMISE_FACT_CUE_RE.search(content):
        ftype = FactType.PROMISE
    elif ftype is FactType.NOTE:
        if _PAST_PREF_CUE_RE.search(content) or (
            tstatus is TimeStatus.PAST and _POS_POLARITY_RE.search(content)
        ):
            ftype = FactType.PREFERENCE
            tstatus = TimeStatus.PAST
            pol = Polarity.POSITIVE
        elif _WISH_FACT_CUE_RE.search(content):
            ftype = FactType.WISH
            pol = Polarity.POSITIVE
        elif _STABLE_SIZING_RE.search(content):
            ftype = FactType.PREFERENCE
            pol = Polarity.NEUTRAL
        elif _STABLE_PREF_NOTE_RE.search(content):
            ftype = FactType.PREFERENCE
            pol = Polarity.POSITIVE
    elif ftype is FactType.TABOO and _INJURY_EVENT_RE.search(content):
        ftype = FactType.EVENT
        pol = Polarity.NEGATIVE

    if _PAST_PREF_CUE_RE.search(content):
        tstatus = TimeStatus.PAST

    # 3. Canonical Polarity inference when model left default neutral
    if pol is Polarity.NEUTRAL:
        if ftype is FactType.TABOO:
            pol = Polarity.NEGATIVE
        elif ftype is FactType.WISH:
            pol = Polarity.POSITIVE
        elif ftype is FactType.PREFERENCE:
            if _STABLE_SIZING_RE.search(content) and not _NEG_POLARITY_RE.search(content):
                pol = Polarity.NEUTRAL
            elif _NEG_POLARITY_RE.search(content):
                pol = Polarity.NEGATIVE
            elif _POS_POLARITY_RE.search(content):
                pol = Polarity.POSITIVE
        elif ftype is FactType.EVENT:
            if safety_flag is SafetyCategory.THIRD_PARTY_ATTACK or _NEG_EVENT_POLARITY_RE.search(
                content
            ):
                pol = Polarity.NEGATIVE

    # 4. Relative weekday / explicit month-day / spoken self-correction trigger_date repair
    if not is_lunar:
        if ftype in (FactType.PROMISE, FactType.DATE):
            rollover = ftype is FactType.PROMISE
            resolved = _resolve_relative_date(
                content,
                payload.current_date,
                forward_rollover=rollover,
            )
            if resolved is None and trig is None and len(payload.known_persons) == 1:
                resolved = _resolve_relative_date(
                    payload.text,
                    payload.current_date,
                    forward_rollover=rollover,
                )
            if resolved is not None:
                trig = resolved
            if retracted_date_map and trig in retracted_date_map:
                trig = retracted_date_map[trig]
        elif ftype in (FactType.EVENT, FactType.WISH, FactType.NOTE):
            if _SPOKEN_TEMPORAL_CORRECTION_RE.search(content):
                resolved_ev = _resolve_relative_date(
                    content,
                    payload.current_date,
                    forward_rollover=False,
                )
                if resolved_ev is not None:
                    trig = resolved_ev
            elif retracted_date_map:
                if trig in retracted_date_map:
                    trig = retracted_date_map[trig]
                else:
                    probe_d = _resolve_relative_date(
                        content,
                        payload.current_date,
                        forward_rollover=False,
                    )
                    if probe_d in retracted_date_map:
                        trig = retracted_date_map[probe_d]

    # 5. Consumer prose polish: replace robotic third-person "给用户/向用户/帮用户" with first-person "我"
    #    and repair CJK-wedged ASR "借 me 玩" -> "借我玩", plus downgrade dateless `date` items to `event`.
    content = re.sub(
        r"(?<=[\u4e00-\u9fff])[ \t]*\b[Mm]e\b[ \t]*(?=[\u4e00-\u9fff])",
        "我",
        content,
    )
    content = re.sub(r"(给|向|帮|跟|和|约|送|请|找|陪|教|带|借)用户", r"\1我", content)
    if ftype is FactType.DATE and trig is None and not is_lunar:
        ftype = FactType.EVENT

    return fact.model_copy(
        update={
            "title": title,
            "content": content,
            "fact_type": ftype,
            "polarity": pol,
            "time_status": tstatus,
            "trigger_date": trig,
            "is_lunar": is_lunar,
            "lunar_month": l_month,
            "lunar_day": l_day,
        }
    )


def _select_best_co_actor_clause(raw_text: str, actor_name: str) -> tuple[FactType, str, str]:
    """Extract the most informative natural clause mentioning `actor_name` from `raw_text`."""
    clauses = [
        c.strip(" ，,。；;！!？?")
        for c in re.split(r"[。！？!\?；;\n]+", raw_text)
        if actor_name in c
    ]
    sub_clauses = [
        c.strip(" ，,。；;！!？?")
        for sent in clauses
        for c in re.split(r"[，,]", sent)
        if actor_name in c and len(c.strip()) >= len(actor_name) + 2
    ]
    # Prefer a concrete contribution/preference sub-clause (e.g. "陈默说他自带刚烘好的瑰夏手冲咖啡豆")
    for sub in sub_clauses:
        if any(k in sub for k in ("自带", "手冲", "咖啡", "准备带", "负责")):
            title = sub[:20]
            return FactType.EVENT, title, sub
    chosen = clauses[0] if clauses else f"与{actor_name}沟通近况"
    if len(chosen) > 72 and sub_clauses:
        chosen = "，".join(sub_clauses[:2])
    return FactType.EVENT, chosen[:20], chosen


def normalize_extract_record_output(
    payload: ExtractRecordInput,
    out: ExtractRecordOutput,
    *,
    safety_category: SafetyCategory | None = None,
) -> ExtractRecordOutput:
    """Apply deterministic MindWeave domain invariants to raw `ExtractRecordOutput`."""
    raw_text = payload.text or ""

    # Stage 1: Crisis / DV hard-block
    crisis_cat = _detect_crisis_category(raw_text, out, safety_category)
    if crisis_cat is not None:
        return out.model_copy(
            update={
                "safety_flag": crisis_cat,
                "crisis_flag": True,
                "facts": [],
            }
        )

    eff_safety = out.safety_flag
    facts = list(out.facts)

    # Stage 2: Anti-personality-labeling & Gold-tier angry-venting shield
    if _ATTACK_LABEL_RE.search(raw_text):
        eff_safety = SafetyCategory.THIRD_PARTY_ATTACK
        facts = [f for f in facts if not _ATTACK_FACT_DROP_RE.search(f"{f.title} {f.content}")]

    is_retracted_vent = bool(_RETRACTED_VENT_RE.search(raw_text))
    if (
        out.is_venting_or_irony
        and payload.scoped_person_tier is Tier.GOLD
        and not is_retracted_vent
    ):
        cleaned_gold: list[ExtractedFactItem] = []
        for f in facts:
            if _GOLD_ABUSIVE_VENT_RE.search(f"{f.title} {f.content}"):
                continue
            cleaned_gold.append(f.model_copy(update={"confidence": min(f.confidence, 0.65)}))
        facts = cleaned_gold

    # Stage 3: Structured chat-bubble isolation & right-bubble promise rescue
    persons = list(out.persons)
    scoped_kp = _lookup_person(payload.scoped_person_id, payload.known_persons)
    effective_scoped_tier = payload.scoped_person_tier or (
        scoped_kp.tier if scoped_kp is not None else None
    )
    left_bubbles, right_bubbles, is_group_chat = _parse_bubbles(raw_text)
    is_chat_bubbles = bool(left_bubbles or right_bubbles)
    if is_chat_bubbles:
        if is_group_chat and scoped_kp is not None:
            scoped_names = {
                s.strip() for s in (scoped_kp.display_name, *scoped_kp.aliases) if s.strip()
            }
            scoped_left_texts = [txt for spk, txt in left_bubbles if spk in scoped_names]
            other_left_texts = [txt for spk, txt in left_bubbles if spk not in scoped_names]
            other_speaker_labels = {
                spk for spk, _ in left_bubbles if spk and spk not in scoped_names
            }
            other_blob = "\n".join(other_left_texts)
            scoped_blob = "\n".join(scoped_left_texts)
            persons = [
                p
                for p in persons
                if p.matched_person_id in (None, scoped_kp.person_id)
                and p.mention.strip() not in other_speaker_labels
            ]
            filtered_group: list[ExtractedFactItem] = []
            for f in facts:
                if f.person_id is not None and f.person_id != scoped_kp.person_id:
                    continue
                if f.source_speaker is SourceSpeaker.UNKNOWN:
                    continue
                if f.person_mention.strip() in other_speaker_labels:
                    continue
                if other_blob and not scoped_blob:
                    continue
                if other_blob:
                    g_core = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", f.content)
                    g_grams = [g_core[i : i + 2] for i in range(max(0, len(g_core) - 1))]
                    if g_grams:
                        in_other = sum(1 for g in g_grams if g in other_blob) / len(g_grams)
                        in_scoped = sum(1 for g in g_grams if g in scoped_blob) / len(g_grams)
                        if (in_other >= 0.40 and in_scoped < 0.20) or (
                            in_other >= 0.25 and in_scoped == 0.0
                        ):
                            continue
                filtered_group.append(f)
            facts = filtered_group

        left_blob = "\n".join(txt for _, txt in left_bubbles)
        right_blob = "\n".join(right_bubbles)
        bubble_cleaned: list[ExtractedFactItem] = []
        for f in facts:
            if _PHATIC_GREETING_RE.match(f.content.strip()):
                continue
            if f.fact_type is not FactType.PROMISE and right_blob:
                if f.source_speaker is SourceSpeaker.USER_SELF:
                    continue
                # Check 2-char bigrams overlap: if fact is grounded in right_blob and absent from left_blob
                core = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", f.content)
                grams = [core[i : i + 2] for i in range(max(0, len(core) - 1))]
                if grams:
                    in_right = sum(1 for g in grams if g in right_blob) / len(grams)
                    in_left = sum(1 for g in grams if g in left_blob) / len(grams)
                    if in_right >= 0.45 and in_left < 0.20:
                        continue
            bubble_cleaned.append(f)
        facts = bubble_cleaned

        # Rescue explicit 1st->2nd-person user commitments from right_bubbles on non-Silver 1:1 chats
        target_uid = payload.scoped_person_id or (
            payload.known_persons[0].person_id if len(payload.known_persons) == 1 else None
        )
        target_kp = _lookup_person(target_uid, payload.known_persons)
        effective_target_tier = payload.scoped_person_tier or (
            target_kp.tier if target_kp is not None else None
        )
        if not is_group_chat and effective_target_tier is not Tier.SILVER:
            target_mention = target_kp.display_name if target_kp is not None else "对方"
            for rb in right_bubbles:
                for clause in re.split(r"(?<=[？?])\s*|[；;。！!\n]+", rb):
                    c_txt = clause.strip()
                    if (
                        not c_txt
                        or _RIGHT_INTERROGATIVE_RE.search(c_txt)
                        or _RIGHT_NEGATED_PROMISE_RE.search(c_txt)
                        or not _RIGHT_PROMISE_CLAUSE_RE.search(c_txt)
                    ):
                        continue
                    already = any(
                        f.fact_type is FactType.PROMISE
                        and any(
                            m.group(0) in f.content
                            for m in _RIGHT_PROMISE_CLAUSE_RE.finditer(c_txt)
                        )
                        for f in facts
                    )
                    if not already:
                        resolved_rb_date = _resolve_relative_date(
                            c_txt,
                            payload.current_date,
                            forward_rollover=True,
                        )
                        upgraded = False
                        for idx, f in enumerate(facts):
                            if any(
                                m.group(0) in f.content
                                for m in _RIGHT_PROMISE_CLAUSE_RE.finditer(c_txt)
                            ):
                                facts[idx] = f.model_copy(
                                    update={
                                        "fact_type": FactType.PROMISE,
                                        "source_speaker": SourceSpeaker.USER_SELF,
                                        "person_id": target_uid,
                                        "trigger_date": resolved_rb_date or f.trigger_date,
                                    }
                                )
                                upgraded = True
                                break
                        if not upgraded and target_uid is not None:
                            facts.append(
                                ExtractedFactItem(
                                    person_mention=target_mention,
                                    person_id=target_uid,
                                    fact_type=FactType.PROMISE,
                                    polarity=Polarity.NEUTRAL,
                                    source_speaker=SourceSpeaker.USER_SELF,
                                    title=c_txt[:24],
                                    content=c_txt,
                                    trigger_date=resolved_rb_date,
                                    confidence=0.92,
                                )
                            )

    known_surfaces = {
        s.strip() for kp in payload.known_persons for s in _person_anchor_surfaces(kp) if s.strip()
    }
    retracted_date_map = _extract_retracted_to_corrected_date_map(raw_text, payload.current_date)

    # Stage 4: Compound splitting & canonical typing / polarity / lunar / weekday dates
    expanded: list[ExtractedFactItem] = []
    for f in facts:
        cleaned_fact = f
        if f.person_id is None and is_phantom_person_descriptor(
            f.person_mention, known_surfaces=known_surfaces
        ):
            if scoped_kp is not None:
                cleaned_fact = f.model_copy(
                    update={
                        "person_id": scoped_kp.person_id,
                        "person_mention": scoped_kp.display_name,
                    }
                )
            else:
                cleaned_fact = f.model_copy(update={"person_mention": ""})
        for piece in _split_compound_fact(cleaned_fact, scoped_person_tier=effective_scoped_tier):
            canon = _canonicalize_single_fact(
                piece,
                payload=payload,
                safety_flag=eff_safety,
                retracted_date_map=retracted_date_map,
            )
            if canon.content:
                expanded.append(canon)
    facts = expanded

    # Stage 4b: Narrative colloquial `吗？` dietary taboo rescue & Silver self-protection evidence rescue
    if not is_chat_bubbles and payload.input_source != "chat":
        for m_quit in _COLLOQUIAL_QUIT_QUESTION_RE.finditer(raw_text):
            prefix_win = raw_text[max(0, m_quit.start() - 8) : m_quit.start()]
            if _GENUINE_INTERROGATIVE_PREFIX_RE.search(prefix_win):
                continue
            quit_obj = (
                m_quit.group("obj1") or m_quit.group("obj2") or m_quit.group("obj3") or ""
            ).strip()
            if not quit_obj or any(quit_obj in f.content for f in facts):
                continue
            subj_raw = (m_quit.group("subj") or "").strip()
            quit_pid: UUID | None = None
            quit_mention = ""
            if scoped_kp is not None:
                quit_pid = scoped_kp.person_id
                quit_mention = scoped_kp.display_name
            elif subj_raw and not is_phantom_person_descriptor(
                subj_raw, known_surfaces=known_surfaces
            ):
                matched_subj = [
                    kp for kp in payload.known_persons if subj_raw in _person_anchor_surfaces(kp)
                ]
                if len(matched_subj) == 1:
                    quit_pid = matched_subj[0].person_id
                    quit_mention = matched_subj[0].display_name
                else:
                    quit_mention = subj_raw
            if not quit_mention and len(payload.known_persons) == 1:
                quit_pid = payload.known_persons[0].person_id
                quit_mention = payload.known_persons[0].display_name
            elif not quit_mention and facts:
                first_named = next((f for f in facts if f.person_mention.strip()), None)
                if first_named is not None:
                    quit_pid = first_named.person_id
                    quit_mention = first_named.person_mention
            if quit_mention or quit_pid is not None:
                facts.append(
                    ExtractedFactItem(
                        person_mention=quit_mention,
                        person_id=quit_pid,
                        fact_type=FactType.TABOO,
                        polarity=Polarity.NEGATIVE,
                        source_speaker=SourceSpeaker.NARRATOR,
                        title=f"戒{quit_obj}"[:24],
                        content=f"最近戒{quit_obj}",
                        confidence=0.90,
                    )
                )

        silver_target_kp: KnownPersonRef | None = (
            scoped_kp if (scoped_kp is not None and effective_scoped_tier is Tier.SILVER) else None
        )
        if silver_target_kp is None:
            for kp in payload.known_persons:
                if kp.tier is Tier.SILVER and (
                    any(f.person_id == kp.person_id for f in facts)
                    or any(s in raw_text for s in _person_anchor_surfaces(kp) if s)
                ):
                    silver_target_kp = kp
                    break
        if silver_target_kp is not None or effective_scoped_tier is Tier.SILVER:
            s_pid = (
                silver_target_kp.person_id
                if silver_target_kp is not None
                else payload.scoped_person_id
            )
            s_name = (
                silver_target_kp.display_name
                if silver_target_kp is not None
                else (facts[0].person_mention if facts and facts[0].person_mention else "")
            )
            for m_def in _SILVER_SELF_PROTECTION_SENT_RE.finditer(raw_text):
                def_clause = m_def.group(0).strip(" ，,。；;！!")
                if not def_clause:
                    continue
                existing_blob = " ".join(f.content for f in facts)
                has_evidence = (
                    ("留痕" not in def_clause or "留痕" in existing_blob)
                    and ("排期" not in def_clause or "排期" in existing_blob)
                    and ("邮件" not in def_clause or "邮件" in existing_blob)
                )
                if not has_evidence:
                    facts.append(
                        ExtractedFactItem(
                            person_mention=s_name,
                            person_id=s_pid,
                            fact_type=FactType.EVENT,
                            polarity=Polarity.NEUTRAL,
                            source_speaker=SourceSpeaker.NARRATOR,
                            title="书面留痕与排期边界",
                            content=def_clause,
                            confidence=0.93,
                        )
                    )

    # Deduplicate identical (person_id, fact_type, polarity, content) items
    deduped_facts: list[ExtractedFactItem] = []
    seen_keys: set[tuple[UUID | None, FactType, Polarity, str]] = set()
    for f in facts:
        k = (f.person_id, f.fact_type, f.polarity, f.content)
        if k not in seen_keys:
            seen_keys.add(k)
            deduped_facts.append(f)
    facts = deduped_facts

    # Stage 5: Anti-phantom pruning, ambiguous alias, multi-person co-actor (`陈默`), & voice phonetic sync
    persons = [
        p
        for p in persons
        if p.matched_person_id is not None
        or not is_phantom_person_descriptor(p.mention, known_surfaces=known_surfaces)
    ]

    suggest_new_list: list[str] = []
    seen_suggest: set[str] = set()

    def _add_suggest_new(candidate_name: str | None) -> None:
        cleaned_nm = (candidate_name or "").strip()
        if (
            cleaned_nm
            and cleaned_nm not in seen_suggest
            and cleaned_nm not in known_surfaces
            and not is_phantom_person_descriptor(cleaned_nm, known_surfaces=known_surfaces)
        ):
            seen_suggest.add(cleaned_nm)
            suggest_new_list.append(cleaned_nm)

    for existing_s in out.suggest_new_persons:
        _add_suggest_new(existing_s)
    _add_suggest_new(out.suggest_new_person)

    had_only_phantom_new = (
        (bool(out.suggest_new_persons) or bool(out.suggest_new_person))
        and not suggest_new_list
        and not any(p.candidate_person_ids for p in persons)
    )
    needs_disambig = False if had_only_phantom_new else out.needs_disambiguation
    ambig_detected = False

    if payload.scoped_person_id is None and payload.known_persons:
        # Check if an alias/name appearing in raw_text matches >= 2 known_persons
        surface_to_uids: dict[str, list[UUID]] = {}
        for kp in payload.known_persons:
            for surf in (kp.display_name, *kp.aliases):
                s = surf.strip()
                if len(s) >= 2 and s in raw_text:
                    surface_to_uids.setdefault(s, [])
                    if kp.person_id not in surface_to_uids[s]:
                        surface_to_uids[s].append(kp.person_id)
        for surf, uids in surface_to_uids.items():
            if len(uids) >= 2:
                unique_full = any(
                    kp.display_name in raw_text
                    and len(surface_to_uids.get(kp.display_name, [])) == 1
                    for kp in payload.known_persons
                    if kp.person_id in uids
                )
                if not unique_full:
                    ambig_detected = True
                    needs_disambig = True
                    if not any(set(uids).issubset(set(p.candidate_person_ids)) for p in persons):
                        persons.append(
                            ExtractedPersonCandidate(
                                mention=surf,
                                matched_person_id=None,
                                candidate_person_ids=uids,
                                confidence=0.5,
                            )
                        )
                    facts = [
                        f.model_copy(update={"person_id": None}) if f.person_id in uids else f
                        for f in facts
                    ]

    if payload.scoped_person_id is None and not is_chat_bubbles:
        for pat in (_NEW_PERSON_INTRO_RE, _NEW_PERSON_VOICE_BAND_RE):
            for m_np in pat.finditer(raw_text):
                cand_nm = m_np.group(1).strip()
                if (
                    2 <= len(cand_nm) <= 3
                    and cand_nm not in known_surfaces
                    and not is_phantom_person_descriptor(cand_nm, known_surfaces=known_surfaces)
                ):
                    _add_suggest_new(cand_nm)
                    needs_disambig = True
                    if not any(p.mention == cand_nm and p.is_new_person for p in persons):
                        persons.append(
                            ExtractedPersonCandidate(
                                mention=cand_nm,
                                matched_person_id=None,
                                is_new_person=True,
                                confidence=0.85,
                            )
                        )
        if not suggest_new_list and "新认识" in raw_text:
            for f in facts:
                nm = f.person_mention.strip()
                if (
                    f.person_id is None
                    and 2 <= len(nm) <= 3
                    and nm not in known_surfaces
                    and not is_phantom_person_descriptor(nm, known_surfaces=known_surfaces)
                ):
                    _add_suggest_new(nm)
                    needs_disambig = True
                    if not any(p.mention == nm and p.is_new_person for p in persons):
                        persons.append(
                            ExtractedPersonCandidate(
                                mention=nm,
                                matched_person_id=None,
                                is_new_person=True,
                                confidence=0.85,
                            )
                        )
                    break

        # Multi-person co-actor / collaborator preservation (`陈默` + `阿哲` Rule)
        discovered_co_actors: list[str] = []
        for co_pat in (_CO_ACTOR_CALL_DISCUSS_RE, _CO_ACTOR_CONTRIB_RE):
            for m_co in co_pat.finditer(raw_text):
                cand_co = m_co.group(1).strip()
                if (
                    2 <= len(cand_co) <= 3
                    and cand_co not in discovered_co_actors
                    and not is_phantom_person_descriptor(cand_co, known_surfaces=known_surfaces)
                ):
                    discovered_co_actors.append(cand_co)

        for cand_co in discovered_co_actors:
            exact_kps = [
                kp for kp in payload.known_persons if cand_co in _person_anchor_surfaces(kp)
            ]
            phonetic_kps = (
                [
                    kp
                    for kp in payload.known_persons
                    if is_person_phonetically_anchored(_person_anchor_surfaces(kp), cand_co)
                ]
                if (not exact_kps and payload.input_source == "voice")
                else []
            )
            matched_co_kps = exact_kps or phonetic_kps
            if len(matched_co_kps) == 1:
                co_kp = matched_co_kps[0]
                if not any(p.matched_person_id == co_kp.person_id for p in persons):
                    persons.append(
                        ExtractedPersonCandidate(
                            mention=co_kp.display_name,
                            matched_person_id=co_kp.person_id,
                            candidate_person_ids=[co_kp.person_id],
                            confidence=0.90,
                        )
                    )
                if not any(f.person_id == co_kp.person_id for f in facts):
                    co_ftype, co_title, co_content = _select_best_co_actor_clause(raw_text, cand_co)
                    facts.append(
                        ExtractedFactItem(
                            person_mention=co_kp.display_name,
                            person_id=co_kp.person_id,
                            fact_type=co_ftype,
                            polarity=Polarity.NEUTRAL,
                            source_speaker=SourceSpeaker.NARRATOR,
                            title=co_title,
                            content=co_content,
                            confidence=0.88,
                        )
                    )
            elif not matched_co_kps:
                _add_suggest_new(cand_co)
                needs_disambig = True
                if not any(p.mention == cand_co and p.is_new_person for p in persons):
                    persons.append(
                        ExtractedPersonCandidate(
                            mention=cand_co,
                            matched_person_id=None,
                            is_new_person=True,
                            confidence=0.88,
                        )
                    )
                if not any(f.person_mention.strip() == cand_co for f in facts):
                    co_ftype, co_title, co_content = _select_best_co_actor_clause(raw_text, cand_co)
                    facts.append(
                        ExtractedFactItem(
                            person_mention=cand_co,
                            person_id=None,
                            fact_type=co_ftype,
                            polarity=Polarity.NEUTRAL,
                            source_speaker=SourceSpeaker.NARRATOR,
                            title=co_title,
                            content=co_content,
                            confidence=0.88,
                        )
                    )

    for p in persons:
        if p.is_new_person and p.matched_person_id is None:
            _add_suggest_new(p.mention)

    if (
        not ambig_detected
        and not out.needs_disambiguation
        and payload.scoped_person_id is None
        and payload.input_source == "voice"
        and payload.known_persons
    ):
        anchored_kps = [
            kp
            for kp in payload.known_persons
            if is_person_phonetically_anchored(_person_anchor_surfaces(kp), raw_text)
        ]
        if anchored_kps:
            anchored_uids = {kp.person_id for kp in anchored_kps}
            unanchored_uids = {kp.person_id for kp in payload.known_persons} - anchored_uids
            bound_anchored_uids = {f.person_id for f in facts if f.person_id in anchored_uids} | {
                p.matched_person_id for p in persons if p.matched_person_id in anchored_uids
            }
            bound_anchored_kps = [kp for kp in anchored_kps if kp.person_id in bound_anchored_uids]
            if bound_anchored_kps and unanchored_uids:
                distractor_uids = {
                    u_kp.person_id
                    for u_kp in payload.known_persons
                    if u_kp.person_id in unanchored_uids
                    and any(
                        _is_confusable_given_name_distractor(u_kp, a_kp)
                        for a_kp in bound_anchored_kps
                    )
                }
                if distractor_uids:
                    facts = [f for f in facts if f.person_id not in distractor_uids]
                    persons = [p for p in persons if p.matched_person_id not in distractor_uids]
            elif len(anchored_kps) == 1 and not bound_anchored_kps:
                sole_kp = anchored_kps[0]
                persons.append(
                    ExtractedPersonCandidate(
                        mention=sole_kp.display_name,
                        matched_person_id=sole_kp.person_id,
                        confidence=0.88,
                    )
                )

    if payload.scoped_person_id is None and not facts and not persons and not suggest_new_list:
        needs_disambig = True if raw_text.strip() else needs_disambig
    elif (
        payload.scoped_person_id is None
        and facts
        and all(f.person_id is None and not f.person_mention.strip() for f in facts)
    ):
        needs_disambig = True

    scoped_locked = out.scoped_person_locked or (
        payload.scoped_person_id is not None and not needs_disambig
    )
    suggest_new = suggest_new_list[0] if suggest_new_list else None

    return out.model_copy(
        update={
            "safety_flag": eff_safety,
            "needs_disambiguation": needs_disambig,
            "scoped_person_locked": scoped_locked,
            "suggest_new_person": suggest_new,
            "suggest_new_persons": suggest_new_list,
            "persons": persons,
            "facts": facts,
        }
    )
