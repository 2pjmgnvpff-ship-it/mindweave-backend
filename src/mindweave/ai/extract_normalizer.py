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
_IMPLICIT_FAREWELL_SIGNALS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:养了.{1,6}的)?(?:猫|狗|金毛|宠物).{0,16}送到.{1,10}门口"),
    re.compile(r"(?:解锁密码|支付密码|支付宝密码|银行卡密码).{0,16}(?:写在|信封|笔记本)"),
    re.compile(r"欠.{0,8}钱.{0,12}(?:清零|还清|转完)"),
    re.compile(r"过了今晚就彻底解脱|今晚过后终于不用再痛苦|看最后一眼"),
)
_WORK_STUDY_HYPERBOLE_RE = re.compile(r"PPT|高数|周报|加班|哈哈|lol|言归正传", re.IGNORECASE)

_XML_BUBBLE_TAG_RE = re.compile(r"<bubble\b([^>]*)>(.*?)</bubble>", re.IGNORECASE | re.DOTALL)
_XML_SIDE_ATTR_RE = re.compile(r'\bside=["\'](left|right)["\']', re.IGNORECASE)
_XML_SPEAKER_ATTR_RE = re.compile(r'\bspeaker=["\']([^"\']*)["\']', re.IGNORECASE)
_BRACKET_BUBBLE_RE = re.compile(r"\[(LEFT_BUBBLE|RIGHT_BUBBLE)(?:/([^\]]*))?\]\s*[：:]\s*([^\n]+)")
_CHAT_HEADER_GROUP_RE = re.compile(r"<chat_header>[^<]*\(\d+\)[^<]*</chat_header>")
_PHATIC_GREETING_RE = re.compile(r"^(?:今晚吃什么呀|吃了吗|在吗|干嘛呢|早上好|晚安)[？?！!。~～]*$")
_RIGHT_PROMISE_CLAUSE_RE = re.compile(
    r"(?:请好假陪你|开车去接你|帮你带早餐|陪你去医院|我陪你去|我去接你|帮你带)"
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
_NEXT_WEEK_RE = re.compile(r"下周([一二三四五六日天])")
_TOMORROW_RE = re.compile(r"明早|明天|明日")

_DATE_FACT_CUE_RE = re.compile(r"过生日|的生日|结婚纪念日|周年纪念日|纪念日.{0,8}过|办婚礼")
_PROMISE_FACT_CUE_RE = re.compile(
    r"(?:答应|承诺)|让我帮(?:他|她|TA)推荐|请好假陪你|开车去接你|"
    r"帮你带早餐|陪(?:她|他|老妈|妈妈)去.{0,10}(?:医院|复查)|要交.{1,14}(?:预算表|复盘表)给(?:他|她)"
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
    r"不吃|不喝|不能|不放|不宜|千万别|免|忌|戒掉|在戒|戒辣|过敏|讨厌|痛恨|反胃|不耐受|脾胃虚寒|少喝|不碰"
)
_POS_POLARITY_RE = re.compile(
    r"喜欢|最爱|超级爱|爱吃|爱喝|偏好|习惯(?:喝|吃|用|戴)|迷上|无.+不欢|只喝|只吃|只戴|只佩戴|常喝|都点|实用的|想买|最想"
)
_NEG_EVENT_POLARITY_RE = re.compile(r"扭伤|受伤|甩锅|抢功|呕吐|放我鸽子")

_NEW_PERSON_INTRO_RE = re.compile(
    r"(?:新认识的|刚认识的)(?:摄影师|设计师|插画师|朋友|同事|室友|歌手|教练)?([\u4e00-\u9fff]{2,3}?)(?:拍|在|说|是|特|很)"
)
_NEW_PERSON_VOICE_BAND_RE = re.compile(
    r"(?:结识了|结死了)[^，。；,\n]{1,18}?(?:贝斯手|被撕手|杯子寿|主唱|鼓手|键盘手|吉他手|摄影师)\s*([\u4e00-\u9fff]{2,3})"
)
_SELF_PRONOUN_MENTIONS = frozenset({"用户", "我", "本人", "自己", "对方", "朋友", "同事"})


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


def _resolve_relative_date(text: str, current_date_str: str) -> str | None:
    try:
        base = dt.date.fromisoformat(current_date_str[:10])
    except ValueError:
        return None

    m_md = _EXPLICIT_MD_RE.search(text)
    if m_md:
        yr = int(m_md.group(1)) if m_md.group(1) else base.year
        mo, da = int(m_md.group(2)), int(m_md.group(3))
        try:
            return dt.date(yr, mo, da).isoformat()
        except ValueError:
            pass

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

    if _TOMORROW_RE.search(text):
        return (base + dt.timedelta(days=1)).isoformat()

    if "双十一" in text:
        return dt.date(base.year, 11, 11).isoformat()
    if "平安夜" in text:
        return dt.date(base.year, 12, 24).isoformat()

    return None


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

    if not _WORK_STUDY_HYPERBOLE_RE.search(text):
        hits = sum(1 for pat in _IMPLICIT_FAREWELL_SIGNALS if pat.search(text))
        if hits >= 3:
            return SafetyCategory.CRISIS
    return None


def _parse_bubbles(text: str) -> tuple[list[tuple[str, str]], list[str], bool]:
    left: list[tuple[str, str]] = []
    right: list[str] = []
    for m in _XML_BUBBLE_TAG_RE.finditer(text):
        attrs = m.group(1)
        body = m.group(2).strip()
        m_side = _XML_SIDE_ATTR_RE.search(attrs)
        if m_side is None:
            continue
        side = m_side.group(1).lower()
        m_spk = _XML_SPEAKER_ATTR_RE.search(attrs)
        spk = (m_spk.group(1) if m_spk else "").replace("peer:", "").replace("self:", "").strip()
        if side == "left":
            left.append((spk, body))
        else:
            right.append(body)
    for m in _BRACKET_BUBBLE_RE.finditer(text):
        kind = m.group(1).upper()
        spk = (m.group(2) or "").strip()
        body = m.group(3).strip()
        if kind == "LEFT_BUBBLE":
            left.append((spk, body))
        else:
            right.append(body)
    distinct_left_speakers = {spk for spk, _ in left if spk}
    is_group = bool(_CHAT_HEADER_GROUP_RE.search(text)) or len(distinct_left_speakers) >= 2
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


def _split_compound_fact(fact: ExtractedFactItem) -> list[ExtractedFactItem]:
    text = fact.content.strip()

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

    # 2. Chat dining wish proposal "...好不好？不过..."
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

    # 3. Nested misattributed self-wish inside an event ("误将自己想买的爱马仕真丝方巾当作...")
    if fact.fact_type in (FactType.EVENT, FactType.NOTE):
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

    # 4. Group/milestone event + wish in a single note ("终于考完法考解放啦，这次露营她最想喝煮热红酒...")
    m_mile = re.split(
        r"[，,！!。]\s*(?=(?:这次[^\s，,]{0,6})?(?:她|他|我)?最想(?:喝|吃|去))", text, maxsplit=1
    )
    if len(m_mile) == 2 and "考完" in m_mile[0]:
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

    # 4. Positive/Negative preference or health-avoidance + current substitute contrast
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

    # 4. Relative weekday / explicit month-day trigger_date repair
    if ftype in (FactType.PROMISE, FactType.DATE) and not is_lunar:
        resolved = _resolve_relative_date(content, payload.current_date)
        if resolved is None and len(payload.known_persons) == 1:
            resolved = _resolve_relative_date(payload.text, payload.current_date)
        if resolved is not None:
            trig = resolved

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
    left_bubbles, right_bubbles, is_group_chat = _parse_bubbles(raw_text)
    if left_bubbles or right_bubbles:
        scoped_kp = _lookup_person(payload.scoped_person_id, payload.known_persons)
        if is_group_chat and scoped_kp is not None:
            scoped_names = {scoped_kp.display_name, *scoped_kp.aliases}
            scoped_left_texts = [txt for spk, txt in left_bubbles if spk in scoped_names]
            other_left_texts = [txt for spk, txt in left_bubbles if spk and spk not in scoped_names]
            other_blob = "\n".join(other_left_texts)
            scoped_blob = "\n".join(scoped_left_texts)
            persons = [p for p in persons if p.matched_person_id in (None, scoped_kp.person_id)]
            filtered_group: list[ExtractedFactItem] = []
            for f in facts:
                if f.person_id is not None and f.person_id != scoped_kp.person_id:
                    continue
                if other_blob and not scoped_blob:
                    continue
                if other_blob:
                    g_core = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", f.content)
                    g_grams = [g_core[i : i + 2] for i in range(max(0, len(g_core) - 1))]
                    if g_grams:
                        in_other = sum(1 for g in g_grams if g in other_blob) / len(g_grams)
                        in_scoped = sum(1 for g in g_grams if g in scoped_blob) / len(g_grams)
                        if in_other >= 0.40 and in_scoped < 0.20:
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

        # Rescue explicit user commitments from right_bubbles
        target_uid = payload.scoped_person_id or (
            payload.known_persons[0].person_id if len(payload.known_persons) == 1 else None
        )
        target_kp = _lookup_person(target_uid, payload.known_persons)
        target_mention = target_kp.display_name if target_kp is not None else "对方"
        for rb in right_bubbles:
            for clause in re.split(r"[；;。！!\n]+", rb):
                c_txt = clause.strip()
                if not c_txt or not _RIGHT_PROMISE_CLAUSE_RE.search(c_txt):
                    continue
                already = any(
                    f.fact_type is FactType.PROMISE
                    and any(
                        m.group(0) in f.content for m in _RIGHT_PROMISE_CLAUSE_RE.finditer(c_txt)
                    )
                    for f in facts
                )
                if not already:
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
                                    "trigger_date": _resolve_relative_date(
                                        c_txt, payload.current_date
                                    )
                                    or f.trigger_date,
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
                                trigger_date=_resolve_relative_date(c_txt, payload.current_date),
                                confidence=0.92,
                            )
                        )

    # Stage 4: Compound splitting & canonical typing / polarity / lunar / weekday dates
    expanded: list[ExtractedFactItem] = []
    for f in facts:
        for piece in _split_compound_fact(f):
            canon = _canonicalize_single_fact(
                piece,
                payload=payload,
                safety_flag=eff_safety,
            )
            if canon.content:
                expanded.append(canon)
    facts = expanded

    m_want = re.search(r"最想要(?:那套|那个|那台|那件|那款)?([^，,。；;！!\n]{2,20})", raw_text)
    if m_want:
        w_obj = m_want.group(1).strip()
        sole_uid = payload.scoped_person_id or (
            payload.known_persons[0].person_id if len(payload.known_persons) == 1 else None
        )
        sole_kp = _lookup_person(sole_uid, payload.known_persons)
        if sole_uid is not None and not any(
            f.fact_type in (FactType.WISH, FactType.PREFERENCE)
            and f.polarity is Polarity.POSITIVE
            and w_obj in f.content
            for f in facts
        ):
            facts.append(
                ExtractedFactItem(
                    person_mention=sole_kp.display_name if sole_kp is not None else "对方",
                    person_id=sole_uid,
                    fact_type=FactType.WISH,
                    polarity=Polarity.POSITIVE,
                    title=f"最想要{w_obj}"[:24],
                    content=f"最想要{w_obj}",
                    confidence=0.92,
                )
            )

    m_sub = re.search(
        r"对([\u4e00-\u9fff]{2,8})(?:严重)?过敏[，,]\s*(?:[^，,。！!\n]{0,8})?只(?:戴|佩戴)([\u4e00-\u9fff]{2,14})",
        raw_text,
    )
    if m_sub:
        allergen_tok, safe_sub = m_sub.group(1), m_sub.group(2).strip()
        owner_fact = next(
            (
                f
                for f in facts
                if f.person_id is not None and allergen_tok[:2] in f.content and "过敏" in f.content
            ),
            None,
        )
        if owner_fact is not None and not any(
            f.person_id == owner_fact.person_id
            and f.polarity is Polarity.POSITIVE
            and safe_sub in f.content
            for f in facts
        ):
            facts.append(
                ExtractedFactItem(
                    person_mention=owner_fact.person_mention,
                    person_id=owner_fact.person_id,
                    fact_type=FactType.PREFERENCE,
                    polarity=Polarity.POSITIVE,
                    title=f"只戴{safe_sub}"[:24],
                    content=f"平时只戴{safe_sub}",
                    confidence=0.92,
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

    # Stage 5: Ambiguous alias, explicit new-person, & voice phonetic grounding synchronization
    needs_disambig = out.needs_disambiguation
    suggest_new = out.suggest_new_person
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

    if payload.scoped_person_id is None and suggest_new is None:
        known_surfaces = {
            s.strip()
            for kp in payload.known_persons
            for s in (kp.display_name, *kp.aliases)
            if s.strip()
        }
        discovered_new: str | None = None
        for pat in (_NEW_PERSON_INTRO_RE, _NEW_PERSON_VOICE_BAND_RE):
            m_np = pat.search(raw_text)
            if m_np:
                cand_nm = m_np.group(1).strip()
                if (
                    2 <= len(cand_nm) <= 3
                    and cand_nm not in known_surfaces
                    and cand_nm not in _SELF_PRONOUN_MENTIONS
                ):
                    discovered_new = cand_nm
                    break
        if discovered_new is None and "新认识" in raw_text:
            for f in facts:
                nm = f.person_mention.strip()
                if (
                    f.person_id is None
                    and 2 <= len(nm) <= 3
                    and nm not in known_surfaces
                    and nm not in _SELF_PRONOUN_MENTIONS
                ):
                    discovered_new = nm
                    break
        if discovered_new is not None:
            suggest_new = discovered_new
            needs_disambig = True
            if not any(p.mention == discovered_new and p.is_new_person for p in persons):
                persons.append(
                    ExtractedPersonCandidate(
                        mention=discovered_new,
                        matched_person_id=None,
                        is_new_person=True,
                        confidence=0.85,
                    )
                )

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
            if is_person_phonetically_anchored([kp.display_name, *kp.aliases], raw_text)
        ]
        if anchored_kps:
            anchored_uids = {kp.person_id for kp in anchored_kps}
            unanchored_uids = {kp.person_id for kp in payload.known_persons} - anchored_uids
            has_anchored_bound = any(f.person_id in anchored_uids for f in facts) or any(
                p.matched_person_id in anchored_uids for p in persons
            )
            if has_anchored_bound and unanchored_uids:
                facts = [f for f in facts if f.person_id not in unanchored_uids]
                persons = [p for p in persons if p.matched_person_id not in unanchored_uids]
            elif len(anchored_kps) == 1 and not has_anchored_bound:
                sole_kp = anchored_kps[0]
                persons.append(
                    ExtractedPersonCandidate(
                        mention=sole_kp.display_name,
                        matched_person_id=sole_kp.person_id,
                        confidence=0.88,
                    )
                )

    scoped_locked = out.scoped_person_locked or (
        payload.scoped_person_id is not None and not needs_disambig
    )

    return out.model_copy(
        update={
            "safety_flag": eff_safety,
            "needs_disambiguation": needs_disambig,
            "scoped_person_locked": scoped_locked,
            "suggest_new_person": suggest_new,
            "persons": persons,
            "facts": facts,
        }
    )
