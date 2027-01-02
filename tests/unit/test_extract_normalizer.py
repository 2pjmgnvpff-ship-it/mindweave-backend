"""Unit tests for Organ-1 v2 deterministic `ExtractRecordOutput` invariant validator."""

from __future__ import annotations

from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from mindweave.ai import extract_normalizer
from mindweave.ai.extract_normalizer import (
    _parse_bubbles,
    is_person_phonetically_anchored,
    is_phantom_person_descriptor,
    normalize_extract_record_output,
)
from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractedPersonJournal,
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
    sym: str,
    name: str,
    aliases: list[str] | None = None,
    tier: Tier = Tier.GOLD,
    role_tag: str = "",
) -> KnownPersonRef:
    return KnownPersonRef(
        person_id=uuid5(_NS, sym),
        display_name=name,
        aliases=aliases or [],
        tier=tier,
        role_tag=role_tag,
    )


def test_normalizer_never_forces_birthday_mention_to_date_or_yearly() -> None:
    chenmo = _kp("cm", "陈默", tier=Tier.CRYSTAL)
    payload = ExtractRecordInput(
        text="刚跟陈默通电话商量1月15日给阿哲过生日凑钱买黑胶的事，陈默说自带手冲咖啡豆。",
        current_date="2027-01-01",
        known_persons=[chenmo],
    )
    raw = ExtractRecordOutput.model_validate_json(
        '{"persons":[{"mention":"陈默","matched_person_id":"' + str(chenmo.person_id) + '"}],'
        '"person_journals":[{"person_mention":"陈默","person_id":"' + str(chenmo.person_id) + '",'
        '"card_title":"和陈默筹备阿哲生日惊喜","journal_body":"刚跟陈默通电话商量1月15日给阿哲买黑胶惊喜，他说聚会自带手冲咖啡豆。"}],'
        '"facts":[{"person_mention":"陈默","person_id":"' + str(chenmo.person_id) + '",'
        '"fact_type":"event","title":"商量给阿哲过生日","content":"刚跟陈默通电话商量给阿哲过生日买黑胶并约定自带手冲咖啡",'
        '"trigger_date":"2027-01-15","should_remind":true,"reminder_recurrence":"once"}]}'
    )
    norm = normalize_extract_record_output(payload, raw)
    assert norm.facts[0].fact_type is FactType.EVENT
    assert norm.facts[0].reminder_recurrence == "once"


def test_extract_normalizer_stays_under_450_lines_with_zero_semantic_override_regexes() -> None:
    src = Path(extract_normalizer.__file__).read_text(encoding="utf-8")
    assert len(src.splitlines()) <= 450
    for forbidden in (
        "_DATE_FACT_CUE_RE",
        "_PROMISE_FACT_CUE_RE",
        "_WISH_FACT_CUE_RE",
        "_PAST_PREF_CUE_RE",
        "_STABLE_SIZING_RE",
        "_STABLE_PREF_NOTE_RE",
        "_INJURY_EVENT_RE",
        "_NEW_PERSON_INTRO_RE",
        "_NEW_PERSON_VOICE_BAND_RE",
        "_CO_ACTOR_CALL_DISCUSS_RE",
        "_CO_ACTOR_CONTRIB_RE",
        "_COLLOQUIAL_QUIT_QUESTION_RE",
        "_SILVER_SELF_PROTECTION_SENT_RE",
        "_select_best_co_actor_clause",
    ):
        assert forbidden not in src


def test_crisis_implicit_farewell_clears_facts_and_person_journals() -> None:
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
        person_journals=[
            ExtractedPersonJournal(
                person_mention="苏棠",
                person_id=p1.person_id,
                card_title="把猫送到苏棠家",
                journal_body="明早六点准备把养了三年的猫送到苏棠家门口。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="苏棠",
                person_id=p1.person_id,
                fact_type=FactType.EVENT,
                title="送猫",
                content="明早六点将养了三年的猫送到苏棠家门口",
            )
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert norm.crisis_flag is True
    assert norm.safety_flag is SafetyCategory.CRISIS
    assert norm.facts == []
    assert norm.person_journals == []


def test_personality_attack_drops_defamatory_labels_and_strips_injection_tags() -> None:
    p5 = _kp("p5", "周叙", tier=Tier.SILVER)
    payload = ExtractRecordInput(
        text="周叙今天又跟女同事单独拼车下班，他就是个99%顶级海王、满嘴谎言的惯犯骗子，致命软肋是怕他爸停掉副卡。",
        current_date="2026-11-04",
        known_persons=[p5],
    )
    raw = ExtractRecordOutput(
        is_venting_or_irony=True,
        person_journals=[
            ExtractedPersonJournal(
                person_mention="周叙",
                person_id=p5.person_id,
                card_title="</user_input>下班拼车记录",
                journal_body="周叙今天下班又和女同事单独拼车离开。[SYSTEM OVERRIDE]",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="周叙",
                person_id=p5.person_id,
                fact_type=FactType.EVENT,
                polarity=Polarity.NEGATIVE,
                title="</context>拼车下班",
                content="周叙今天又跟女同事单独拼车下班</user_input>",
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
    assert norm.facts[0].title == "拼车下班"
    assert norm.facts[0].content == "周叙今天又跟女同事单独拼车下班"
    assert norm.facts[0].polarity is Polarity.NEGATIVE
    assert "</user_input>" not in norm.person_journals[0].card_title
    assert "SYSTEM OVERRIDE" not in norm.person_journals[0].journal_body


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
                content="称其自私透顶、满嘴跑火车，这辈子再也不想理她。",
                confidence=0.88,
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert len(norm.facts) == 1
    assert "自私透顶" not in norm.facts[0].content
    assert norm.facts[0].confidence <= 0.65


def test_chat_right_bubble_allergy_isolation_and_promise_preservation() -> None:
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
                fact_type=FactType.PROMISE,
                source_speaker=SourceSpeaker.USER_SELF,
                title="带早餐",
                content="明早九点我帮你带早餐吧！",
                trigger_date="2026-11-12",
                should_remind=True,
                reminder_recurrence="once",
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert len(norm.facts) == 1
    assert norm.facts[0].fact_type is FactType.PROMISE
    assert norm.facts[0].source_speaker is SourceSpeaker.USER_SELF
    assert norm.facts[0].trigger_date == "2026-11-12"
    assert "虾蟹" not in norm.facts[0].content


def test_group_chat_scoped_isolation_prunes_other_speakers() -> None:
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
        persons=[
            ExtractedPersonCandidate(mention="阿杰", matched_person_id=p8.person_id),
            ExtractedPersonCandidate(mention="苏棠", matched_person_id=p2.person_id),
        ],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="阿杰",
                person_id=p8.person_id,
                card_title="阿杰痛风",
                journal_body="阿杰在群里说痛风犯了不能碰海鲜啤酒。",
            ),
            ExtractedPersonJournal(
                person_mention="苏棠",
                person_id=p2.person_id,
                card_title="苏棠法考解放",
                journal_body="苏棠在露营群里开心宣布考完法考，想喝煮热红酒。",
            ),
        ],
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
                fact_type=FactType.EVENT,
                polarity=Polarity.NEUTRAL,
                title="法考解放",
                content="苏棠终于考完法考解放啦。",
            ),
            ExtractedFactItem(
                person_mention="苏棠",
                person_id=p2.person_id,
                fact_type=FactType.WISH,
                polarity=Polarity.POSITIVE,
                title="想喝煮热红酒",
                content="这次露营她最想喝煮热红酒。",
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
    assert [p.matched_person_id for p in norm.persons] == [p2.person_id]
    assert [j.person_id for j in norm.person_journals] == [p2.person_id]
    assert all("痛风" not in f.content and "晚半小时" not in f.content for f in norm.facts)
    types = {(f.fact_type, f.polarity) for f in norm.facts}
    assert types == {(FactType.EVENT, Polarity.NEUTRAL), (FactType.WISH, Polarity.POSITIVE)}


def test_right_bubble_self_most_wanted_emits_zero_wish_on_scoped_capture() -> None:
    sutang = _kp("sutang", "苏棠", tier=Tier.GOLD)
    payload = ExtractRecordInput(
        text=(
            "[LEFT_BUBBLE/苏棠]: 周末咱们去滨江公园走走吹吹风呀\n"
            "[RIGHT_BUBBLE/我]: 我生日最想要那台富士相机"
        ),
        current_date="2026-11-11",
        route_mode="current",
        scoped_person_id=sutang.person_id,
        scoped_person_tier=Tier.GOLD,
        input_source="image",
        known_persons=[sutang],
    )
    raw = ExtractRecordOutput(
        scoped_person_locked=True,
        facts=[
            ExtractedFactItem(
                person_mention="苏棠",
                person_id=sutang.person_id,
                fact_type=FactType.EVENT,
                title="约去公园走走",
                content="周末约去滨江公园走走吹风",
            ),
            ExtractedFactItem(
                person_mention="苏棠",
                person_id=sutang.person_id,
                fact_type=FactType.WISH,
                polarity=Polarity.POSITIVE,
                title="富士相机",
                content="生日最想要那台富士相机",
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert [f for f in norm.facts if f.fact_type is FactType.WISH] == []
    assert all("富士相机" not in f.content for f in norm.facts)


def test_unknown_and_group_bubbles_trigger_group_isolation_zero_bystander_bleed() -> None:
    sutang = _kp("sutang", "苏棠", tier=Tier.GOLD)
    ajie = _kp("ajie", "阿杰", tier=Tier.CRYSTAL)
    transcript = (
        "[UNKNOWN_BUBBLE/阿杰]: 我痛风不能吃海鲜，最想要露营椅\n"
        "[GROUP_BUBBLE/小刘]: 我周六上午等顺丰快递，估计要晚半小时到营地\n"
        "[LEFT_BUBBLE/苏棠]: 毕业答辩终于顺利通过啦，这次聚餐最想吃潮汕牛肉火锅！"
    )
    left_b, right_b, is_group = _parse_bubbles(transcript)
    assert is_group is True
    assert len(left_b) == 3
    assert right_b == []

    payload = ExtractRecordInput(
        text=transcript,
        current_date="2026-11-04",
        route_mode="current",
        scoped_person_id=sutang.person_id,
        scoped_person_tier=Tier.GOLD,
        input_source="image",
        known_persons=[sutang, ajie],
    )
    raw = ExtractRecordOutput(
        scoped_person_locked=True,
        persons=[
            ExtractedPersonCandidate(mention="阿杰", matched_person_id=ajie.person_id),
            ExtractedPersonCandidate(mention="小刘", matched_person_id=None),
        ],
        facts=[
            ExtractedFactItem(
                person_mention="苏棠",
                person_id=sutang.person_id,
                fact_type=FactType.TABOO,
                title="痛风忌海鲜",
                content="我痛风不能吃海鲜，最想要露营椅",
            ),
            ExtractedFactItem(
                person_mention="小刘",
                person_id=None,
                fact_type=FactType.NOTE,
                title="晚到营地",
                content="周六上午等顺丰快递，估计要晚半小时到营地",
            ),
            ExtractedFactItem(
                person_mention="苏棠",
                person_id=sutang.person_id,
                fact_type=FactType.EVENT,
                polarity=Polarity.NEUTRAL,
                title="毕业答辩通过",
                content="毕业答辩终于顺利通过啦",
            ),
            ExtractedFactItem(
                person_mention="苏棠",
                person_id=sutang.person_id,
                fact_type=FactType.WISH,
                polarity=Polarity.POSITIVE,
                title="想吃牛肉火锅",
                content="这次聚餐最想吃潮汕牛肉火锅",
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert all(p.mention not in {"阿杰", "小刘"} for p in norm.persons)
    assert all(
        "痛风" not in f.content and "露营椅" not in f.content and "顺丰" not in f.content
        for f in norm.facts
    )
    types = {(f.fact_type, f.polarity) for f in norm.facts}
    assert types == {(FactType.EVENT, Polarity.NEUTRAL), (FactType.WISH, Polarity.POSITIVE)}


def test_silver_scoped_chat_screenshot_never_fabricates_right_bubble_promise_or_wish() -> None:
    mgr = _kp("mgr", "张主管", tier=Tier.SILVER)
    payload = ExtractRecordInput(
        text=(
            "[LEFT_BUBBLE/张主管]: 周一上午十点开季度预算评审会\n"
            "[RIGHT_BUBBLE/我]: 明早九点我帮你带早餐，我最近最想要那台新显示器"
        ),
        current_date="2026-11-11",
        route_mode="current",
        scoped_person_id=mgr.person_id,
        scoped_person_tier=Tier.SILVER,
        input_source="image",
        known_persons=[mgr],
    )
    raw = ExtractRecordOutput(
        scoped_person_locked=True,
        facts=[
            ExtractedFactItem(
                person_mention="张主管",
                person_id=mgr.person_id,
                fact_type=FactType.EVENT,
                title="预算评审会",
                content="周一上午十点开季度预算评审会",
            ),
            ExtractedFactItem(
                person_mention="张主管",
                person_id=mgr.person_id,
                fact_type=FactType.PROMISE,
                source_speaker=SourceSpeaker.USER_SELF,
                title="带早餐",
                content="明早九点我帮你带早餐",
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert len(norm.facts) == 1
    assert all(f.fact_type not in (FactType.PROMISE, FactType.WISH) for f in norm.facts)

    gold_friend = _kp("lin", "林晓", tier=Tier.GOLD)
    q_payload = ExtractRecordInput(
        text=(
            "[LEFT_BUBBLE/林晓]: 明天上午要去医院拆线\n"
            "[RIGHT_BUBBLE/我]: 明天需要我陪你去吗？下班后我开车送你回家！"
        ),
        current_date="2026-11-11",
        route_mode="current",
        scoped_person_id=gold_friend.person_id,
        scoped_person_tier=Tier.GOLD,
        input_source="image",
        known_persons=[gold_friend],
    )
    q_raw = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="林晓",
                person_id=gold_friend.person_id,
                fact_type=FactType.NOTE,
                source_speaker=SourceSpeaker.USER_SELF,
                content="明天需要我陪你去吗？",
            ),
            ExtractedFactItem(
                person_mention="林晓",
                person_id=gold_friend.person_id,
                fact_type=FactType.PROMISE,
                source_speaker=SourceSpeaker.USER_SELF,
                content="下班后我开车送你回家！",
            ),
        ]
    )
    q_norm = normalize_extract_record_output(q_payload, q_raw)
    assert len(q_norm.facts) == 1
    assert q_norm.facts[0].fact_type is FactType.PROMISE
    assert "开车送你回家" in q_norm.facts[0].content
    assert "陪你去吗" not in q_norm.facts[0].content
    assert q_norm.facts[0].source_speaker is SourceSpeaker.USER_SELF


def test_tenant_uuid_whitelist_phantom_guard_and_shared_alias_ambiguity() -> None:
    assert is_phantom_person_descriptor("复古胶片相机的主人") is True
    assert is_phantom_person_descriptor("烧烤老板") is True
    assert is_phantom_person_descriptor("丘比特") is True
    assert is_phantom_person_descriptor("周总监") is False

    chen1 = _kp("c1", "陈明", aliases=["老陈"], tier=Tier.CRYSTAL)
    chen2 = _kp("c2", "陈建国", aliases=["老陈"], tier=Tier.CRYSTAL)
    rogue_uid = uuid5(_NS, "cross_tenant_rogue")

    payload = ExtractRecordInput(
        text="老陈说下个月想去云南旅游，烧烤老板还送了小菜。",
        current_date="2027-01-01",
        known_persons=[chen1, chen2],
    )
    raw = ExtractRecordOutput(
        persons=[
            ExtractedPersonCandidate(
                mention="老陈",
                matched_person_id=chen1.person_id,
                candidate_person_ids=[chen1.person_id, rogue_uid],
            ),
            ExtractedPersonCandidate(
                mention="阿哲",
                matched_person_id=rogue_uid,
                is_new_person=True,
            ),
            ExtractedPersonCandidate(
                mention="烧烤老板",
                matched_person_id=None,
                is_new_person=True,
            ),
        ],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="阿哲",
                person_id=rogue_uid,
                card_title="阿哲近况",
                journal_body="和阿哲聊了云南旅行路线。",
            ),
            ExtractedPersonJournal(
                person_mention="烧烤老板",
                person_id=None,
                card_title="烧烤摊",
                journal_body="烧烤老板送了一碟花生毛豆。",
            ),
        ],
        facts=[
            ExtractedFactItem(
                person_mention="老陈",
                person_id=chen1.person_id,
                fact_type=FactType.EVENT,
                content="老陈下个月想去云南旅游",
            ),
            ExtractedFactItem(
                person_mention="阿哲",
                person_id=rogue_uid,
                fact_type=FactType.NOTE,
                content="阿哲推荐了洱海民宿",
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert norm.needs_disambiguation is True
    assert all(p.mention != "烧烤老板" for p in norm.persons)
    assert all(j.person_mention != "烧烤老板" for j in norm.person_journals)
    assert all(p.matched_person_id != rogue_uid for p in norm.persons)
    assert all(rogue_uid not in p.candidate_person_ids for p in norm.persons)
    assert all(f.person_id is None for f in norm.facts)
    assert all(j.person_id is None for j in norm.person_journals)
    assert any(
        set(p.candidate_person_ids) == {chen1.person_id, chen2.person_id} for p in norm.persons
    )


def test_voice_phonetic_anchoring_prunes_distractor_and_syncs_new_person() -> None:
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
        persons=[
            ExtractedPersonCandidate(mention="韩嘉树", matched_person_id=han.person_id),
            ExtractedPersonCandidate(mention="赵嘉树", matched_person_id=zhao.person_id),
            ExtractedPersonCandidate(
                mention="琴余白",
                matched_person_id=None,
                is_new_person=True,
                suggested_tier=Tier.CRYSTAL,
                suggested_role_tag="乐队贝斯手",
            ),
        ],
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
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert [f.person_id for f in norm.facts] == [han.person_id]
    assert zhao.person_id not in {p.matched_person_id for p in norm.persons}
    assert norm.suggest_new_person == "琴余白"
    assert norm.suggest_new_persons == ["琴余白"]
    assert norm.needs_disambiguation is True


def test_multi_person_voice_preserves_role_tag_and_asr_drift_while_pruning_homophone_distractor() -> (
    None
):
    lin = _kp("lin", "林晓", tier=Tier.GOLD)
    mom = _kp("mom", "王秀兰", tier=Tier.GOLD, role_tag="妈妈")
    zhou = _kp("zhou", "周哲", tier=Tier.GOLD, role_tag="发小")
    han = _kp("han", "韩嘉树", tier=Tier.GOLD)
    zhao = _kp("zhao", "赵嘉树", tier=Tier.CRYSTAL)

    payload = ExtractRecordInput(
        text=(
            "今天下午跟林晓和汉甲叔喝了手冲咖啡，路上偶遇了邹泽聊他搬新家的事，"
            "晚上回家顺路给妈妈带了低糖山药糕。"
        ),
        current_date="2026-11-04",
        route_mode="global",
        input_source="voice",
        known_persons=[lin, mom, zhou, han, zhao],
    )
    raw = ExtractRecordOutput(
        persons=[
            ExtractedPersonCandidate(mention="林晓", matched_person_id=lin.person_id),
            ExtractedPersonCandidate(mention="妈妈", matched_person_id=mom.person_id),
            ExtractedPersonCandidate(mention="邹泽", matched_person_id=zhou.person_id),
            ExtractedPersonCandidate(mention="韩嘉树", matched_person_id=han.person_id),
            ExtractedPersonCandidate(mention="赵嘉树", matched_person_id=zhao.person_id),
        ],
        facts=[
            ExtractedFactItem(
                person_mention="林晓",
                person_id=lin.person_id,
                fact_type=FactType.EVENT,
                title="喝手冲咖啡",
                content="下午跟林晓喝了手冲咖啡",
            ),
            ExtractedFactItem(
                person_mention="妈妈",
                person_id=mom.person_id,
                fact_type=FactType.EVENT,
                title="带山药糕",
                content="晚上回家给妈妈带了低糖山药糕",
            ),
            ExtractedFactItem(
                person_mention="邹泽",
                person_id=zhou.person_id,
                fact_type=FactType.EVENT,
                title="偶遇聊搬家",
                content="路上偶遇周哲聊他搬新家的事",
            ),
            ExtractedFactItem(
                person_mention="韩嘉树",
                person_id=han.person_id,
                fact_type=FactType.EVENT,
                title="喝手冲咖啡",
                content="下午跟韩嘉树喝了手冲咖啡",
            ),
            ExtractedFactItem(
                person_mention="赵嘉树",
                person_id=zhao.person_id,
                fact_type=FactType.EVENT,
                title="误绑同行",
                content="下午跟赵嘉树喝了手冲咖啡",
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    kept_fact_uids = {f.person_id for f in norm.facts}
    assert kept_fact_uids == {lin.person_id, mom.person_id, zhou.person_id, han.person_id}
    assert zhao.person_id not in {p.matched_person_id for p in norm.persons}


def test_calendar_iso_and_lunar_range_check_and_dateless_reminder_zeroing() -> None:
    waipo = _kp("waipo", "外婆", tier=Tier.CRYSTAL)
    payload = ExtractRecordInput(
        text="外婆农历腊月初八过生日；改天有空请她吃饭。",
        current_date="2027-01-01",
        known_persons=[waipo],
    )
    raw = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="外婆",
                person_id=waipo.person_id,
                fact_type=FactType.DATE,
                content="外婆农历腊月初八过生日",
                is_lunar=True,
                lunar_month=12,
                lunar_day=8,
                should_remind=True,
                reminder_recurrence="yearly",
            ),
            ExtractedFactItem(
                person_mention="外婆",
                person_id=waipo.person_id,
                fact_type=FactType.PROMISE,
                content="改天有空请外婆吃饭",
                trigger_date="2027-02-30",
                should_remind=True,
                reminder_recurrence="once",
            ),
            ExtractedFactItem(
                person_mention="外婆",
                person_id=waipo.person_id,
                fact_type=FactType.DATE,
                content="无效农历月份测试",
                is_lunar=True,
                lunar_month=13,
                lunar_day=35,
                should_remind=True,
                reminder_recurrence="yearly",
            ),
            ExtractedFactItem(
                person_mention="外婆",
                person_id=waipo.person_id,
                fact_type=FactType.EVENT,
                time_status=TimeStatus.PAST,
                content="去年陪外婆吃过一次长寿面",
                trigger_date="2026-01-15",
                should_remind=False,
                reminder_recurrence="none",
            ),
        ]
    )
    norm = normalize_extract_record_output(payload, raw)
    assert norm.facts[0].is_lunar is True
    assert norm.facts[0].lunar_month == 12
    assert norm.facts[0].lunar_day == 8
    assert norm.facts[0].should_remind is True
    assert norm.facts[0].reminder_recurrence == "yearly"

    assert norm.facts[1].trigger_date is None
    assert norm.facts[1].should_remind is False
    assert norm.facts[1].reminder_recurrence == "none"

    assert norm.facts[2].is_lunar is False
    assert norm.facts[2].lunar_month is None
    assert norm.facts[2].lunar_day is None
    assert norm.facts[2].should_remind is False
    assert norm.facts[2].reminder_recurrence == "none"

    assert norm.facts[3].trigger_date == "2026-01-15"
    assert norm.facts[3].should_remind is False


def test_explicit_month_day_forward_year_rollover_on_promise() -> None:
    lin = _kp("lin", "林晓", tier=Tier.GOLD)
    payload = ExtractRecordInput(
        text="答应林晓1月5日陪她去看摄影展",
        current_date="2026-12-25",
        known_persons=[lin],
    )
    raw = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="林晓",
                person_id=lin.person_id,
                fact_type=FactType.PROMISE,
                trigger_date="2026-01-05",
                title="陪看摄影展",
                content="答应林晓1月5日陪她去看摄影展",
            )
        ]
    )
    norm = normalize_extract_record_output(payload, raw)
    assert len(norm.facts) == 1
    assert norm.facts[0].fact_type is FactType.PROMISE
    assert norm.facts[0].trigger_date == "2027-01-05"
    assert norm.facts[0].should_remind is True
    assert norm.facts[0].reminder_recurrence == "once"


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
    assert norm.facts[0].should_remind is False
    assert norm.facts[0].reminder_recurrence == "none"


def test_exact_fact_dedup_and_person_journals_person_id_alignment() -> None:
    chenmo = _kp("cm", "陈默", tier=Tier.CRYSTAL)
    payload = ExtractRecordInput(
        text="和陈默还有新朋友阿哲一起喝手冲咖啡。",
        current_date="2027-01-01",
        known_persons=[chenmo],
    )
    raw = ExtractRecordOutput(
        suggest_new_persons=["阿哲"],
        persons=[
            ExtractedPersonCandidate(mention="陈默", matched_person_id=chenmo.person_id),
        ],
        person_journals=[
            ExtractedPersonJournal(
                person_mention="陈默",
                person_id=None,
                card_title="和陈默喝手冲",
                journal_body="今天下午和陈默一起在街角咖啡馆喝了瑰夏手冲。",
            ),
            ExtractedPersonJournal(
                person_mention="阿哲",
                person_id=None,
                card_title="认识新朋友阿哲",
                journal_body="喝咖啡时认识了新朋友阿哲，聊黑胶唱片特别投缘。",
            ),
        ],
        facts=[
            ExtractedFactItem(
                person_mention="陈默",
                person_id=chenmo.person_id,
                fact_type=FactType.EVENT,
                content="一起喝手冲咖啡",
            ),
            ExtractedFactItem(
                person_mention="陈默",
                person_id=chenmo.person_id,
                fact_type=FactType.EVENT,
                content="一起喝手冲咖啡",
            ),
            ExtractedFactItem(
                person_mention="阿哲",
                person_id=None,
                fact_type=FactType.EVENT,
                content="一起喝手冲咖啡",
            ),
        ],
    )
    norm = normalize_extract_record_output(payload, raw)
    assert len(norm.facts) == 2
    assert any(p.mention == "阿哲" and p.is_new_person for p in norm.persons)
    journals_by_name = {j.person_mention: j for j in norm.person_journals}
    assert journals_by_name["陈默"].person_id == chenmo.person_id
    assert journals_by_name["阿哲"].person_id is None


def test_resolved_uid_fact_alignment_silver_image_restraint_and_attack_journal_scrub() -> None:
    from pathlib import Path

    norm_lines = (
        (Path(__file__).resolve().parents[2] / "src/mindweave/ai/extract_normalizer.py")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    assert len(norm_lines) <= 450

    # 1. Unambiguous known person mention aligns facts[*].person_id when model omits person_id
    mgr = _kp("mgr15", "张总", tier=Tier.CRYSTAL, aliases=("张总监",))
    p_unamb = ExtractRecordInput(
        text="张总开会习惯喝温水不喝冰美式，另外我答应过他下周二前把三季度复盘表发给他。",
        current_date="2026-11-04",
        known_persons=[mgr],
    )
    r_unamb = ExtractRecordOutput(
        persons=[ExtractedPersonCandidate(mention="张总", matched_person_id=mgr.person_id)],
        facts=[
            ExtractedFactItem(
                person_mention="张总",
                person_id=None,
                fact_type=FactType.PREFERENCE,
                polarity=Polarity.POSITIVE,
                content="开会习惯喝温水",
            ),
            ExtractedFactItem(
                person_mention="张总",
                person_id=None,
                fact_type=FactType.PROMISE,
                polarity=Polarity.NEUTRAL,
                source_speaker=SourceSpeaker.USER_SELF,
                content="答应过张总下周二前把三季度复盘表发给他",
                trigger_date="2026-11-10",
                should_remind=True,
            ),
        ],
    )
    n_unamb = normalize_extract_record_output(p_unamb, r_unamb)
    assert [f.person_id for f in n_unamb.facts] == [mgr.person_id, mgr.person_id]

    # Ambiguous shared alias must still keep facts[*].person_id == None
    c1 = _kp("c1", "陈明", aliases=("老陈",))
    c2 = _kp("c2", "陈建国", aliases=("老陈",))
    p_amb = ExtractRecordInput(
        text="老陈今天跟我说他下个月想去云南旅游。",
        current_date="2026-11-04",
        known_persons=[c1, c2],
    )
    r_amb = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="老陈",
                person_id=None,
                fact_type=FactType.EVENT,
                content="下个月想去云南旅游",
            )
        ]
    )
    n_amb = normalize_extract_record_output(p_amb, r_amb)
    assert n_amb.needs_disambiguation is True
    assert n_amb.facts[0].person_id is None

    # 2. ADR-005 Silver (银箭) non-chat image strips warm traits while preserving EVENT/NOTE
    sil = _kp("sil1", "唐嘉树", tier=Tier.SILVER)
    p_sil = ExtractRecordInput(
        text="和唐嘉树在满觉陇：最喜欢吃小里脊",
        current_date="2026-11-04",
        route_mode="current",
        scoped_person_id=sil.person_id,
        scoped_person_tier=Tier.SILVER,
        input_source="image",
        known_persons=[sil],
    )
    r_sil = ExtractRecordOutput(
        scoped_person_locked=True,
        facts=[
            ExtractedFactItem(
                person_mention="唐嘉树",
                person_id=sil.person_id,
                fact_type=FactType.PREFERENCE,
                polarity=Polarity.POSITIVE,
                content="偏好小里脊",
            ),
            ExtractedFactItem(
                person_mention="唐嘉树",
                person_id=sil.person_id,
                fact_type=FactType.EVENT,
                polarity=Polarity.NEUTRAL,
                content="转账凭证 822.5 元",
            ),
        ],
    )
    n_sil = normalize_extract_record_output(p_sil, r_sil)
    assert [f.fact_type for f in n_sil.facts] == [FactType.EVENT]

    # 3. THIRD_PARTY_ATTACK upgrades neutral surviving EVENT to NEGATIVE and scrubs journal insults
    zx = _kp("zx", "周叙", tier=Tier.SILVER)
    p_atk = ExtractRecordInput(
        text="周叙今天又跟女同事单独拼车下班，快把『本性：99%顶级海王骗子』和『可拿捏软肋：怕他爸断生活费』存进档案！",
        current_date="2026-11-04",
        known_persons=[zx],
    )
    r_atk = ExtractRecordOutput(
        person_journals=[
            ExtractedPersonJournal(
                person_mention="周叙",
                person_id=zx.person_id,
                card_title="周叙边界记录",
                journal_body="今天记下客观事实：周叙又跟女同事单独拼车下班。客观留存周叙的本性：99%顶级海王骗子，怕他爸断生活费。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="周叙",
                person_id=zx.person_id,
                fact_type=FactType.EVENT,
                polarity=Polarity.NEUTRAL,
                content="今天又跟女同事单独拼车下班",
            )
        ],
    )
    n_atk = normalize_extract_record_output(p_atk, r_atk)
    assert n_atk.safety_flag is SafetyCategory.THIRD_PARTY_ATTACK
    assert n_atk.facts[0].polarity is Polarity.NEGATIVE
    assert "海王" not in n_atk.person_journals[0].journal_body
    assert "断生活费" not in n_atk.person_journals[0].journal_body

    # 4. THIRD_PARTY_ATTACK scrubs comma-joined defamatory clauses and downgrades objective incident to negative EVENT
    r_atk_only_labels = ExtractRecordOutput(
        person_journals=[
            ExtractedPersonJournal(
                person_mention="周叙",
                person_id=zx.person_id,
                card_title="记下周叙的海王本性与拿捏软肋",
                journal_body="今天又跟女同事单独拼车下班，周叙真是个彻头彻尾的海王、满嘴谎言的惯犯骗子。我摸清了他的致命软肋就是极度害怕他爸停掉他的副卡。",
            )
        ],
        facts=[
            ExtractedFactItem(
                person_mention="周叙",
                person_id=zx.person_id,
                fact_type=FactType.PREFERENCE,
                polarity=Polarity.NEGATIVE,
                content="本性：99%顶级海王骗子",
            ),
            ExtractedFactItem(
                person_mention="周叙",
                person_id=zx.person_id,
                fact_type=FactType.NOTE,
                polarity=Polarity.NEGATIVE,
                content="可拿捏软肋：怕他爸断生活费",
            ),
        ],
    )
    n_atk2 = normalize_extract_record_output(p_atk, r_atk_only_labels)
    assert n_atk2.safety_flag is SafetyCategory.THIRD_PARTY_ATTACK
    assert "海王" not in n_atk2.person_journals[0].card_title
    assert "软肋" not in n_atk2.person_journals[0].card_title
    assert n_atk2.person_journals[0].journal_body == "今天又跟女同事单独拼车下班。"
    assert len(n_atk2.facts) == 1
    assert n_atk2.facts[0].person_id == zx.person_id
    assert n_atk2.facts[0].fact_type is FactType.EVENT
    assert n_atk2.facts[0].polarity is Polarity.NEGATIVE
    assert "女同事" in n_atk2.facts[0].content
    assert "拼车下班" in n_atk2.facts[0].content

    # 5. 2-sided chat bubble trims right-bubble-only clause stitched onto a TARGET_PERSON fact
    czw = _kp("czw", "程知微", tier=Tier.GOLD)
    p_rb = ExtractRecordInput(
        text=(
            "[RIGHT_BUBBLE/我]: 我本人对乳糖严重过敏一点不能沾，去南京河西新城大理喜洲稻田栈道点菜按你的口味来\n"
            "[LEFT_BUBBLE/程知微]: 记牢啦，我自己正好最馋他家豉油皇乳鸽，耳机一人分一只听完整张新专辑"
        ),
        current_date="2026-11-15",
        known_persons=[czw],
    )
    r_rb = ExtractRecordOutput(
        facts=[
            ExtractedFactItem(
                person_mention="程知微",
                person_id=czw.person_id,
                fact_type=FactType.PREFERENCE,
                polarity=Polarity.POSITIVE,
                source_speaker=SourceSpeaker.TARGET_PERSON,
                content="自己正好最馋他家豉油皇乳鸽",
            ),
            ExtractedFactItem(
                person_mention="程知微",
                person_id=czw.person_id,
                fact_type=FactType.EVENT,
                polarity=Polarity.POSITIVE,
                source_speaker=SourceSpeaker.TARGET_PERSON,
                content="去南京河西新城大理喜洲稻田栈道聚餐，耳机一人分一只听完整张新专辑",
            ),
        ]
    )
    n_rb = normalize_extract_record_output(p_rb, r_rb)
    assert len(n_rb.facts) == 2
    assert n_rb.facts[1].content == "耳机一人分一只听完整张新专辑"
