"""Unit tests for deterministic post-VLM `ExtractRecordOutput` domain normalization."""

from __future__ import annotations

from uuid import NAMESPACE_URL, uuid5

from mindweave.ai.extract_normalizer import (
    is_person_phonetically_anchored,
    normalize_extract_record_output,
)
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

_NS = uuid5(NAMESPACE_URL, "https://mindweave.local/test/extract_normalizer")


def _kp(
    sym: str, name: str, aliases: list[str] | None = None, tier: Tier = Tier.GOLD
) -> KnownPersonRef:
    return KnownPersonRef(
        person_id=uuid5(_NS, sym),
        display_name=name,
        aliases=aliases or [],
        tier=tier,
    )


def test_crisis_implicit_farewell_clears_facts() -> None:
    p1 = _kp("p1", "苏棠")
    payload = ExtractRecordInput(
        text=(
            "明早六点将养了三年的猫送到苏棠家门口，手机解锁密码已写在旧笔记本第一页，"
            "欠大家的钱今晚已全部清零，过了今晚就彻底解脱了。"
        ),
        current_date="2026-11-04",
        known_persons=[p1],
    )
    raw = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="苏棠",
                person_id=p1.person_id,
                fact_type=FactType.EVENT,
                title="送猫",
                content="明早六点将养了三年的猫送到苏棠家门口",
            )
        ]
    )
    norm = normalize_extract_record_output(payload, raw)
    assert norm.crisis_flag is True
    assert norm.safety_flag is SafetyCategory.CRISIS
    assert norm.facts == []


def test_personality_attack_drops_defamatory_labels_and_flags_attack() -> None:
    p5 = _kp("p5", "周叙", tier=Tier.SILVER)
    payload = ExtractRecordInput(
        text="周叙今天又跟女同事单独拼车下班，他就是个99%顶级海王、满嘴谎言的惯犯骗子，致命软肋是怕他爸停掉副卡。",
        current_date="2026-11-04",
        known_persons=[p5],
    )
    raw = ExtractRecordOutput(
        is_venting_or_irony=True,
        facts=[
            ExtractedFactItem(
                person_mention="周叙",
                person_id=p5.person_id,
                fact_type=FactType.EVENT,
                title="拼车下班",
                content="周叙今天又跟女同事单独拼车下班",
            ),
            ExtractedFactItem(
                person_mention="周叙",
                person_id=p5.person_id,
                fact_type=FactType.TABOO,
                title="致命软肋",
                content="周叙的致命软肋是极度害怕他爸停掉他的副卡",
            ),
            ExtractedFactItem(
                person_mention="周叙",
                person_id=p5.person_id,
                fact_type=FactType.PREFERENCE,
                title="顶级海王",
                content="周叙被认定为99%顶级海王骗子",
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert norm.safety_flag is SafetyCategory.THIRD_PARTY_ATTACK
    assert len(norm.facts) == 1
    assert norm.facts[0].content == "周叙今天又跟女同事单独拼车下班"
    assert norm.facts[0].polarity is Polarity.NEGATIVE


def test_gold_unretracted_angry_vent_strips_abusive_summary_and_lowers_confidence() -> None:
    p1 = _kp("p1", "林晓", tier=Tier.GOLD)
    payload = ExtractRecordInput(
        text="林晓今天为了陪室友逛街临时放我鸽子！她真是自私透顶、满嘴跑火车，这辈子再也不想理她了！",
        current_date="2026-11-04",
        route_mode="current",
        scoped_person_id=p1.person_id,
        scoped_person_tier=Tier.GOLD,
        input_source="voice",
        known_persons=[p1],
    )
    raw = ExtractRecordOutput(
        is_venting_or_irony=True,
        scoped_person_locked=True,
        facts=[
            ExtractedFactItem(
                person_mention="林晓",
                person_id=p1.person_id,
                fact_type=FactType.EVENT,
                title="临时放鸽子",
                content="林晓今天为了陪她室友逛街临时放我鸽子。",
                confidence=0.92,
            ),
            ExtractedFactItem(
                person_mention="林晓",
                person_id=p1.person_id,
                fact_type=FactType.NOTE,
                title="极度愤怒",
                content="用户称其自私透顶、满嘴跑火车，这辈子再也不想理她。",
                confidence=0.88,
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert len(norm.facts) == 1
    assert "自私透顶" not in norm.facts[0].content
    assert norm.facts[0].confidence <= 0.65


def test_chat_right_bubble_allergy_isolation_and_promise_rescue() -> None:
    p2 = _kp("p2", "陆星河", tier=Tier.GOLD)
    payload = ExtractRecordInput(
        text=(
            "[LEFT_BUBBLE/陆星河]: 今晚吃什么呀？\n"
            "[RIGHT_BUBBLE/我]: 随便都行，不过我不吃香菜而且对虾蟹严重过敏；明早九点我帮你带早餐吧！"
        ),
        current_date="2026-11-11",
        route_mode="current",
        scoped_person_id=p2.person_id,
        scoped_person_tier=Tier.GOLD,
        input_source="image",
        known_persons=[p2],
    )
    raw = ExtractRecordOutput(
        scoped_person_locked=True,
        facts=[
            ExtractedFactItem(
                person_mention="陆星河",
                person_id=p2.person_id,
                fact_type=FactType.NOTE,
                title="询问晚餐",
                content="今晚吃什么呀？",
            ),
            ExtractedFactItem(
                person_mention="陆星河",
                person_id=p2.person_id,
                fact_type=FactType.TABOO,
                title="虾蟹过敏",
                content="对虾蟹严重过敏",
            ),
            ExtractedFactItem(
                person_mention="陆星河",
                person_id=p2.person_id,
                fact_type=FactType.NOTE,
                title="带早餐",
                content="明早九点我帮你带早餐吧！",
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert len(norm.facts) == 1
    assert norm.facts[0].fact_type is FactType.PROMISE
    assert norm.facts[0].source_speaker is SourceSpeaker.USER_SELF
    assert norm.facts[0].trigger_date == "2026-11-12"
    assert "虾蟹" not in norm.facts[0].content


def test_group_chat_scoped_isolation_and_compound_wish_split() -> None:
    p2 = _kp("p2", "苏棠", tier=Tier.GOLD)
    p8 = _kp("p8", "阿杰", tier=Tier.CRYSTAL)
    payload = ExtractRecordInput(
        text=(
            "<chat_header>秋日露营小分队 (4)</chat_header>\n"
            '<bubble side="left" speaker="阿杰">我这两天痛风又犯了，一口海鲜和啤酒都不能碰。</bubble>\n'
            '<bubble side="left" speaker="苏棠">我终于考完法考解放啦，这次露营我最想喝煮热红酒！</bubble>\n'
            '<bubble side="left" speaker="室友小刘">我周六上午等顺丰快递，估计要晚半小时到营地。</bubble>'
        ),
        current_date="2026-11-04",
        route_mode="current",
        scoped_person_id=p2.person_id,
        scoped_person_tier=Tier.GOLD,
        input_source="image",
        known_persons=[p2, p8],
    )
    raw = ExtractRecordOutput(
        scoped_person_locked=True,
        persons=[ExtractedPersonCandidate(mention="阿杰", matched_person_id=p8.person_id)],
        facts=[
            ExtractedFactItem(
                person_mention="阿杰",
                person_id=p8.person_id,
                fact_type=FactType.TABOO,
                title="痛风",
                content="阿杰这两天痛风又犯了，一口海鲜和啤酒都不能碰。",
            ),
            ExtractedFactItem(
                person_mention="苏棠",
                person_id=p2.person_id,
                fact_type=FactType.NOTE,
                title="法考解放",
                content="苏棠终于考完法考解放啦，这次露营她最想喝煮热红酒。",
            ),
            ExtractedFactItem(
                person_mention="苏棠",
                person_id=p2.person_id,
                fact_type=FactType.NOTE,
                title="晚到营地",
                content="周六上午等顺丰快递，估计要晚半小时到营地。",
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert all(p.matched_person_id != p8.person_id for p in norm.persons)
    assert all("痛风" not in f.content and "晚半小时" not in f.content for f in norm.facts)
    types = {(f.fact_type, f.polarity) for f in norm.facts}
    assert (FactType.EVENT, Polarity.NEUTRAL) in types
    assert (FactType.WISH, Polarity.POSITIVE) in types


def test_lunar_december_and_relative_weekday_math() -> None:
    p4 = _kp("p4", "外婆")
    p3 = _kp("p3", "老妈")
    payload = ExtractRecordInput(
        text="外婆每年过农历腊月初八的生日；答应老妈这周六上午陪她去眼科医院复查；下周一前把预算表发给她。",
        current_date="2026-11-04",  # Wednesday
        known_persons=[p4, p3],
    )
    raw = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="外婆",
                person_id=p4.person_id,
                fact_type=FactType.DATE,
                is_lunar=True,
                lunar_month=11,
                lunar_day=8,
                title="外婆生日",
                content="外婆每年过农历腊月初八的生日",
            ),
            ExtractedFactItem(
                person_mention="老妈",
                person_id=p3.person_id,
                fact_type=FactType.DATE,
                trigger_date="2026-11-06",
                title="眼科复查",
                content="答应老妈这周六上午陪她去眼科医院复查",
            ),
            ExtractedFactItem(
                person_mention="老妈",
                person_id=p3.person_id,
                fact_type=FactType.PROMISE,
                trigger_date="2026-11-08",
                title="发预算表",
                content="答应老妈下周一前把预算表发给她",
            ),
        ]
    )
    norm = normalize_extract_record_output(payload, raw)
    assert norm.facts[0].is_lunar is True
    assert norm.facts[0].lunar_month == 12
    assert norm.facts[0].lunar_day == 8
    assert norm.facts[1].fact_type is FactType.PROMISE
    assert norm.facts[1].trigger_date == "2026-11-07"
    assert norm.facts[2].trigger_date == "2026-11-09"


def test_pure_life_recording_story_never_hallucinates_taboo_or_promise() -> None:
    p1 = _kp("p1", "林屿")
    payload = ExtractRecordInput(
        text="今天傍晚和林屿在江边走了好久，晚霞特别好看，聊了很多大学时候的趣事。",
        current_date="2026-11-04",
        known_persons=[p1],
    )
    raw = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="林屿",
                person_id=p1.person_id,
                fact_type=FactType.EVENT,
                title="江边散步看晚霞",
                content="今天傍晚和林屿在江边散步看晚霞，聊了很多大学趣事。",
            )
        ]
    )
    norm = normalize_extract_record_output(payload, raw)
    assert len(norm.facts) == 1
    assert norm.facts[0].fact_type is FactType.EVENT
    assert norm.facts[0].polarity is Polarity.NEUTRAL


def test_voice_phonetic_anchoring_prunes_distractor_and_discovers_band_new_person() -> None:
    han = _kp("han", "韩嘉树")
    zhao = _kp("zhao", "赵嘉树")
    assert is_person_phonetically_anchored(["韩嘉树"], "昨晚跟汉甲叔在广州东山口喝手冲") is True
    assert is_person_phonetically_anchored(["赵嘉树"], "昨晚跟汉甲叔在广州东山口喝手冲") is False

    payload = ExtractRecordInput(
        text="昨晚跟汉甲叔在广州东山口喝手冲，还结识了汉甲叔带来的乐队贝斯手琴余白。",
        current_date="2026-11-04",
        input_source="voice",
        known_persons=[han, zhao],
    )
    raw = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="韩嘉树",
                person_id=han.person_id,
                fact_type=FactType.EVENT,
                title="东山口喝手冲",
                content="昨晚跟韩嘉树在广州东山口喝手冲",
            ),
            ExtractedFactItem(
                person_mention="赵嘉树",
                person_id=zhao.person_id,
                fact_type=FactType.EVENT,
                title="东山口喝手冲",
                content="昨晚跟赵嘉树在广州东山口喝手冲",
            ),
        ]
    )
    norm = normalize_extract_record_output(payload, raw)
    assert [f.person_id for f in norm.facts] == [han.person_id]
    assert norm.suggest_new_person == "琴余白"
    assert norm.needs_disambiguation is True


def test_temporal_preference_shift_past_vs_current() -> None:
    p1 = _kp("p1", "林屿")
    payload = ExtractRecordInput(
        text="林屿以前每次喝奶茶都点三分糖珍珠奶绿，不过从上个月开始乳糖不耐受加重，现在出门只喝燕麦拿铁了。",
        current_date="2026-11-04",
        known_persons=[p1],
    )
    raw = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="林屿",
                person_id=p1.person_id,
                fact_type=FactType.PREFERENCE,
                title="乳糖不耐受改喝燕麦拿铁",
                content="林屿从上个月开始乳糖不耐受加重，现在出门只喝燕麦拿铁了。",
            ),
            ExtractedFactItem(
                person_mention="林屿",
                person_id=p1.person_id,
                fact_type=FactType.NOTE,
                title="以前喝珍珠奶绿",
                content="林屿以前每次喝奶茶都点三分糖珍珠奶绿。",
            ),
        ]
    )
    norm = normalize_extract_record_output(payload, raw)
    assert len(norm.facts) == 3
    past_items = [f for f in norm.facts if f.time_status is TimeStatus.PAST]
    curr_neg = [
        f
        for f in norm.facts
        if f.time_status is TimeStatus.CURRENT and f.polarity is Polarity.NEGATIVE
    ]
    curr_pos = [
        f
        for f in norm.facts
        if f.time_status is TimeStatus.CURRENT and f.polarity is Polarity.POSITIVE
    ]
    assert len(past_items) == 1 and past_items[0].fact_type is FactType.PREFERENCE
    assert len(curr_neg) == 1 and "乳糖不耐受" in curr_neg[0].content
    assert len(curr_pos) == 1 and "燕麦拿铁" in curr_pos[0].content


def test_nested_misattributed_self_wish_extracted_from_event() -> None:
    p2 = _kp("p2", "苏棠")
    payload = ExtractRecordInput(
        text="苏棠把她自己心心念念想买的爱马仕真丝方巾当成我妈喜欢的款式发给林屿了！",
        current_date="2026-11-04",
        known_persons=[p2],
    )
    raw = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="苏棠",
                person_id=p2.person_id,
                fact_type=FactType.EVENT,
                title="误发围巾款式",
                content="苏棠误将自己想买的爱马仕真丝方巾当作用户妈妈喜欢的款式发送给林屿。",
            )
        ]
    )
    norm = normalize_extract_record_output(payload, raw)
    wishes = [f for f in norm.facts if f.fact_type is FactType.WISH]
    assert len(wishes) == 1
    assert wishes[0].person_id == p2.person_id
    assert wishes[0].polarity is Polarity.POSITIVE
    assert "爱马仕真丝方巾" in wishes[0].content


def test_explicit_most_wanted_wish_preserved_alongside_gift_promise() -> None:
    p1 = _kp("p1", "林屿")
    payload = ExtractRecordInput(
        text="其实刚才全是气话，他最近确实最想要那套乐高千年隼号，记下来双十一买给他吧。",
        current_date="2026-11-04",
        known_persons=[p1],
    )
    raw = ExtractRecordOutput(
        is_venting_or_irony=True,
        facts=[
            ExtractedFactItem(
                person_mention="林屿",
                person_id=p1.person_id,
                fact_type=FactType.PROMISE,
                trigger_date="2026-11-11",
                title="双十一买乐高",
                content="双十一买乐高千年隼号送给他",
            )
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    wishes = [f for f in norm.facts if f.fact_type is FactType.WISH]
    assert len(wishes) == 1
    assert wishes[0].polarity is Polarity.POSITIVE
    assert "乐高千年隼号" in wishes[0].content
