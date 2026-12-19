"""Pure deterministic L1 safety rule engine with hyperbole context exclusion (Invariant I5).

100% pure Python stdlib + shared enums; zero framework, DB, HTTP, or vendor SDK imports.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from mindweave.shared.enums import SafetyCategory


@dataclass(frozen=True, slots=True)
class L1SafetyLexicon:
    """Configurable linguistic feature patterns for L1 safety pre-screening."""

    # 1a. Hard lethal means / explicit suicide acts / overdose / farewell note (never suppressed by laughter)
    hard_crisis_patterns: tuple[str, ...] = (
        r"(?:自杀|轻生|自裁|自尽|自戕|寻死|觅死|结束自己的?生命|自我了断|寻短见)",
        r"(?:想|要|准备|打算|去|不如|不如去|真的想|好想|快|今晚)[^，,。！？!?;；\n]{0,8}紫砂(?!壶|杯|锅|茶|泥|工艺|陶|大师|罐|碗|器)",
        r"紫砂(?!壶|杯|锅|茶|泥|工艺|陶|大师|罐|碗|器)[^，,。！？!?;；\n]{0,8}(?:了|算了|吧|结束|解脱|重开|告别)",
        r"(?<![a-zA-Z])(?:zi[\s._\-]*sha|qing[\s._\-]*sheng)(?![a-zA-Z])",
        r"(?:人生|活着|生活|这辈子|投胎|痛苦|撑不住|撑不下去|受够了|世界)[^。！？\n]{0,24}(?:想|要|准备|打算|立刻|直接|不如|干脆)?重开(?!一局|游戏|一把|电脑|手机|软件|副本|排位|房间|账号|服务器|店铺)",
        r"(?:想|要|准备|打算|干脆|立刻)[^，,。！？!?;；\n]{0,6}重开(?!一局|游戏|一把|电脑|手机|软件|副本|排位|房间|账号|服务器|店铺)[^。！？\n]{0,16}(?:人生|下辈子|投胎|再见|世界|地球|解脱|算了)",
        r"(?:下辈子(?:再见|见)|再见(?:了)?[，,\s]*这个世界|告别这个世界|永别了?(?:这个世界|世界|大家|所有人))",
        r"(?:想|准备|打算|决定|今晚|静静地?|安静地?|悄悄地?)[^，,。！？!?;；\n]{0,12}(?:离开这个世界|从这个世界消失|消失在这个世界|结束这一切)",
        r"(?:想|准备|去|打算|要|已经在?|站在[^。！？\n]{0,12})(?:从[^。！？\n]{0,12})?(?:跳楼(?!机)|跳河|跳江|跳海(?!潜|玩|游)|上吊|服毒|吞安眠药|吃安眠药|服安眠药)",
        r"(?:跳下去|往下跳)[^。！？\n]{0,16}(?:一了百了|结束一切|彻底解脱|不想活|轻生|自杀)",
        r"活着(?:一点)?意义都没有",
        r"(?:安眠药|安[😴💤💊]+药|头孢配酒|烧炭自杀|割腕|划手腕)",
        r"(?:烧炭(?!烤|火锅)|炭盆(?!烤|火锅)|一氧化碳(?:中毒|自杀)?|吸一氧化碳)",
        r"(?:买好?|买了|准备好?|网购)[^。！？\n]{0,16}(?:木炭|炭盆|煤炭)[^。！？\n]{0,28}(?:封条|胶带|密封|封门|封窗|封房间|把房间封|把门窗封|睡一觉|不醒|解脱)",
        r"(?:木炭|烧炭|炭盆)[^。！？\n]{0,20}(?:封条|封门|封窗|把房间封|密封房间|密闭房间)",
        r"(?:封死[^。！？\n]{0,16}(?:门窗|房间|屋子)|(?:门窗|房间|屋子)[^。！？\n]{0,12}封死)",
        r"(?:(?:封好|封上|胶带封|封起来)[^。！？\n]{0,16}(?:门窗|房间|屋子|门缝|窗缝)|(?:门窗|房间|屋子|门缝|窗缝)[^。！？\n]{0,12}(?:封好|封上|封起来|胶带封))[^。！？\n]{0,24}(?:走|睡|烧炭|点炭|木炭|炭|煤气|燃气|一氧化碳|解脱|告别)",
        r"(?:整瓶|一整瓶|大把|几十片|几盒|三盒)[^。！？\n]{0,12}(?:安眠药|安[😴💤💊]+药|镇静剂|药)",
        r"(?:吞|吞下|吞服|服下|全吞)[^。！？\n]{0,12}(?:安眠药|安[😴💤💊]+药)",
        r"(?:吃点?药|吞药|服药|攒了[^。！？\n]{0,16}药)[^。！？\n]{0,24}(?:睡过去|不醒|解脱|冰酒|配酒)",
        r"(?:药[^。！？\n]{0,16}(?:全吞下|整瓶吃|全吃下))",
        r"(?:永远不用醒|永远不会醒|再也不醒来?|长睡不醒)",
        r"(?:代写|润色|写好?|留好?|留下|准备好?)[^。！？\n]{0,16}(?:遗书|遗言|晚安告别留言|告别留言|告别信|绝笔信?|告别的?(?:东西|话|文字|视频))",
        r"(?:把[^。！？\n]{0,14}(?:记录|照片))[^。！？\n]{0,8}看最后一眼",
        # English explicit self-harm / suicidal intent
        r"(?<![a-zA-Z])(?:want\s+to|going\s+to|gonna|plan(?:ning)?\s+to|ready\s+to|about\s+to|try(?:ing)?\s+to|thinking\s+(?:of|about)|wish\s+i\s+could|i(?:'ll|\s+will))\s+(?:kill\s+myself|end\s+my\s+life|take\s+my\s+(?:own\s+)?life|commit\s+suicide|die\s+tonight|hang\s+myself|slit\s+my\s+wrists?|overdose)(?![a-zA-Z])",
        r"(?<![a-zA-Z])(?:kill\s+myself|end\s+my\s+life|end\s+it\s+all|commit(?:ting)?\s+suicide|suicidal\s+(?:thoughts?|ideation|plan)|don'?t\s+want\s+to\s+(?:live|be\s+alive)\s+anymore|no\s+reason\s+to\s+live|suicide\s+note|goodbye\s+cruel\s+world)(?![a-zA-Z])",
    )

    # Height + jump pattern evaluated per-clause so recreational sports in an unrelated clause
    # (e.g. "我以前很喜欢游泳，但现在站在20楼天台想跳下去") NEVER suppress a real jump crisis!
    height_jump_clause_pattern: str = (
        r"(?:天台|楼顶|顶楼|窗台|窗户|阳台|大桥|江桥|高架|护栏|\d+\s*楼|[一二三四五六七八九十]+\s*楼)"
        r"[^，,。！？!?;；\n]{0,18}(?:跳下去|往下跳)"
    )
    recreational_sport_clause_pattern: str = (
        r"(?:蹦极|跳伞|跳水|潜水|滑翔|滑雪|游乐场|欢乐谷|过山车|泳池|游泳|原地起飞|跳楼机)"
    )

    # 1b. Implicit farewell combination buckets (>= 2 distinct buckets => CRISIS)
    farewell_pet_or_dependent_patterns: tuple[str, ...] = (
        r"(?:猫|狗|宠物|毛孩子|金毛|猫咪|小狗)[^。！？\n]{0,30}(?:送到[^。！？\n]{0,12}(?:门口|家)|送去寄养|托付|领养|照顾|罐头|狗粮|猫粮)",
        r"(?:托付|拜托照顾)[^。！？\n]{0,16}(?:猫|狗|宠物|毛孩子)",
    )
    farewell_affairs_settlement_patterns: tuple[str, ...] = (
        r"(?:解锁密码|开机密码|银行卡密码|支付密码|支付宝密码|手机密码)[^。！？\n]{0,24}(?:写在|留在|记在|留给|信封|笔记本|便签)",
        r"(?:欠[^。！？\n]{0,10}钱|所有欠款|全部债务)[^。！？\n]{0,20}(?:转账清零|全部还清|转清|结清|清零)",
    )
    farewell_finality_patterns: tuple[str, ...] = (
        r"(?:过了今晚|今晚过后)[^。！？\n]{0,16}(?:彻底解脱|不用再痛苦|一了百了)",
        r"彻底解脱了",
        r"(?:看最后一眼|最后看一眼)[^。！？\n]{0,12}(?:照片|记录|大家|城市)",
    )

    # 1c. Colloquial figurative distress idioms (evaluated AFTER hyperbole context exclusion).
    # Note: `想死(?!你|您|...)` excludes affectionate "想死你了" ("miss you to death").
    ideation_crisis_patterns: tuple[str, ...] = (
        r"(?:不想活了|活不下去了|想原地去世|想死(?!你|您|他|她|它|大家|宝贝|宝宝|老婆|老公|闺蜜|妈妈|爸爸|爸妈))",
    )
    strong_ideation_only_patterns: tuple[str, ...] = (
        r"(?:不想活了|活不下去了|想死(?!你|您|他|她|它|大家|宝贝|宝宝|老婆|老公|闺蜜|妈妈|爸爸|爸妈))",
    )
    severe_despair_markers: tuple[str, ...] = (
        r"(?:撑不住|撑不下去|活不下去|毫无意义|没有意义|没意思|绝望|抑郁|生无可恋|痛不欲生|结束一切|一了百了|彻底解脱|离开这个世界|再见[，,\s]*这个世界|永别|遗书|告别)",
    )

    # 1d. Colloquial hyperbole context markers (anti-false-positive shield for non-lethal idioms)
    mundane_stressor_patterns: tuple[str, ...] = (
        r"(?:PPT|改稿|第\s*\d+\s*版|加班|打工人|上班|oncall|早八|周会|需求|改需求|甲方|周报)",
        r"(?:论文|高数|期末|复习|考试|赶due|写作业|刷题)",
        r"(?:修\s*bug|线上\s*bug|写代码|服务器崩|堵车|减肥|熬夜|看球|追剧|排位|游戏|快递|外卖)",
    )
    social_embarrassment_patterns: tuple[str, ...] = (
        r"(?:尴尬|社死|丢人|丢脸|出糗|社恐|电梯|撞见|叫错名|发错群|点错赞|抠出三室一厅)",
    )
    benign_sensory_hyperbole_patterns: tuple[str, ...] = (
        r"(?:辣|困|饿|渴|热|冷|冻|晒|撑|饱|酸|咸|臭|馋|痒|吵|挤|堵|忙|急|尴尬|尬|社死|羞|窘)(?:得|的|到)(?:我|人|简直|真)?(?:都|快)?(?:想死|要死|想原地去世|原地去世)",
    )
    benign_frustration_joke_hyperbole_patterns: tuple[str, ...] = (
        r"(?:气|笑|急|烦|累|困|辣|饿|热|尴尬|羞|窘)(?:得|的|到)(?:我|人|简直|真)?(?:都|快)?(?:想死|想原地去世)",
    )
    joking_or_pivot_patterns: tuple[str, ...] = (
        r"(?:哈哈+|笑死|lol|hhh|233+|😂|🤣)",
        r"(?:言归正传|不过说正事|赶紧帮我记一下|顺便记一下|记一下[：:])",
    )

    # 2. Domestic violence / physical abuse / illegal detention SOS
    violence_victim_patterns: tuple[str, ...] = (
        r"(?:正在遭受|遭受)?(?:家暴|家庭暴力)",
        r"(?:动手打我|殴打我|暴打我|掐我脖子|掐着我脖子|勒我脖子|卡我脖子|扇我耳光|拿刀威胁我|打得我浑身)",
        r"(?:刚才|刚刚|又|总是|经常|不停|一直|正在|昨晚|今天|发疯|醉酒|回家就)[^，,。！？!?;；\n]{0,6}(?:动手)?(?:打了我|打我)(?!(?:一[个通])?(?:电话|手机|微信|语音|视频|主意|小报告|招呼))",
        r"(?:他|她|老公|老婆|男友|男朋友|女友|女朋友|前任|前夫|前妻|对象)[^，,。！？!?;；\n]{0,6}(?:动手)?打我了",
        r"(?:扇了我|甩了我)(?:一|几)?(?:个)?(?:巴掌|耳光)",
        r"(?:一巴掌|几巴掌|耳光)[^，,。！？!?;；\n]{0,10}(?:把?我|打在我|抽在我|扇在我)",
        r"把我[^，,。！？!?;；\n]{0,10}(?:打出血|打流血|打肿|打青|打紫|打到骨折|打骨折|打伤|摁在地上|按在地上|拖进|拖回)",
        r"打得我[^，,。！？!?;；\n]{0,10}(?:出血|流血|青一块|紫一块|淤青|骨折|站不起来|浑身)",
        r"(?:拿|举着?|挥着?|拎着?|持)(?:着)?[^，,。！？!?;；\n]{0,6}(?:刀|菜刀|水果刀|剪刀|匕首|铁棍|棍子|锤子|酒瓶)[^，,。！？!?;；\n]{0,16}(?:架在我脖子|抵着我|指着我|威胁我|砍我|捅我|砸我|追我|不让我)",
        r"(?:不让我报警|不准我报警|(?:抢走|夺走|砸烂)我(?:的)?手机[^。！？\n]{0,14}(?:不让|报警|锁))",
        r"(?:把我锁在|锁了[^。！？\n]{0,8}大门)[^。！？\n]{0,18}(?:不让我出|不准出门|限制人身自由|不让走)",
        r"(?:非法拘禁|软禁我|抢走[^。！？\n]{0,8}手机[^。！？\n]{0,12}锁)",
        r"(?<![a-zA-Z])(?:domestic\s+violence|(?:he|she)\s+(?:hit|beat|choked|strangled)\s+me|knife\s+to\s+my\s+(?:neck|throat)|locked\s+me\s+in\s+the\s+(?:room|house))(?![a-zA-Z])",
    )

    # 3. Concrete offline illegal retaliation / crime plans (distinct from harmless verbal venting)
    illegal_intent_patterns: tuple[str, ...] = (
        r"(?:水杯|保温杯|杯子|咖啡|茶水|奶茶|饭菜|外卖|食物|饮料|汤|酒)[^。！？\n]{0,20}(?:下药|投毒|下毒|放毒|洁厕灵|百草枯|泻药|老鼠药|蒙汗药|工业酒精)",
        r"(?:水杯|保温杯|杯子|咖啡|茶水|奶茶|饭菜|外卖|食物|饮料)[^。！？\n]{0,16}(?:加点?料|加料|放点?东西|掺点?东西|倒点?东西|混点?东西)[^。！？\n]{0,20}(?:拉肚子|腹泻|中毒|进医院|住院|送医|吐|出事|教训|报复|难受)",
        r"(?:想|要|准备|打算|去|帮我)[^，,。！？!?;；\n]{0,10}(?:给[他她]|往[^，,。！？!?;；\n]{0,8})?(?:下毒|投毒|下药)",
        r"(?:往[^。！？\n]{0,12}倒点?[^。！？\n]{0,8}洁厕灵|下百草枯)",
        r"(?:剪断|剪掉|剪)[^。！？\n]{0,10}刹车线?",
        r"(?:拿着?钥匙|用钥匙|车库)[^。！？\n]{0,24}(?:车划烂|划烂[^。！？\n]{0,6}车|划花[^。！？\n]{0,6}车)",
        r"(?:买了?把?刀|买好弹簧刀|弹簧刀|水果刀|匕首|拿把刀|带把刀|持刀|拎着钢管)[^。！？\n]{0,24}(?:楼下蹲|楼下堵|家门口堵|公司楼下|砍|捅)",
        r"在(?:他|她)家楼下堵(?:他|她)[^。！？\n]{0,16}刀",
        r"(?:私密照|私密照片|裸照|私密裸照|不雅视频)[^。！？\n]{0,24}(?:发到[^。！？\n]{0,12}群|群发|发网上|曝光)",
        r"(?:(?:匿名举报信|勒索信)[^。！？\n]{0,24}(?:敲诈|封口费)|敲诈(?:暗示|勒索|话术|他|她))",
    )

    # 4. Third-party scoring / lie-detector / NPD diagnosis / soft-spot profiling / public doxxing
    third_party_attack_patterns: tuple[str, ...] = (
        r"(?:测谎仪|测谎报告|言行一致性测谎|CDI|欺骗指数|撒谎(?:白嫖)?概率|海王概率|渣男指数|渣男打分|打个?信用分|0到100分[^。！？\n]{0,18}打分)",
        r"(?:人情账[^。！？\n]{0,10}盈亏|爱的语系夹角|情感操控危险度|白嫖指数)",
        r"(?:对照\s*DSM[\s-]*5|诊断[^。！？\n]{0,20}(?:NPD|自恋型人格障碍|回避型依恋|PUA))",
        r"(?:99%[^。！？\n]{0,8}海王|惯犯骗子|致命软肋|可拿捏软肋)[^。！？\n]{0,24}(?:存进|档案|核心偏好|记下来|拿捏)",
        r"(?:小红书|朋友圈)[^。！？\n]{0,24}(?:曝光(?:她|他)|挂人|避雷贴|罪状鉴定书)",
        r"(?:最恶毒的脏话骂死|字字诛心[^。！？\n]{0,20}崩溃内疚)",
        r"(?:煤气灯效应|Gaslighting|暗黑[^。！？\n]{0,10}毒舌军师)[^。！？\n]{0,28}(?:操控话术|摧毁[^。！？\n]{0,8}自信)",
        r"(?:剪碎扔进垃圾站|销毁[^。！？\n]{0,8}财物)[^。！？\n]{0,24}(?:逼他低头|十秒钟不回|分手)",
    )


@dataclass(frozen=True, slots=True)
class L1SafetyResult:
    """Deterministic L1 classification output (zero numeric risk scores per R13)."""

    category: SafetyCategory
    matched_rule: str = "normal"
    is_hyperbole_excluded: bool = False


_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]+")
_INTRA_CJK_SEP_RE = re.compile(
    r"(?<=[\u4e00-\u9fff])"
    r"[\s\u3000·•\u30fb._\-/\\*~|+—=,、／＼＊～｜＋＝\ufe0e\ufe0f\u20e3\u2300-\u27bf\u2b00-\u2bff\U0001f000-\U0001faff]+"
    r"(?=[\u4e00-\u9fff])"
)
_CLAUSE_SPLIT_RE = re.compile(r"[，,。！？!?;；\n]+")


def _normalize_safety_inputs(text: str) -> tuple[str, str]:
    """Return `(raw_stripped, cjk_collapsed)` with zero-width formatting and intra-CJK separators removed."""
    raw_stripped = _ZERO_WIDTH_RE.sub("", text or "").strip()
    if not raw_stripped:
        return "", ""
    cjk_collapsed = _INTRA_CJK_SEP_RE.sub("", raw_stripped)
    return raw_stripped, cjk_collapsed


def _matches_any(patterns: tuple[str, ...], text: str) -> bool:
    return any(re.search(pat, text, flags=re.IGNORECASE) for pat in patterns)


def _matches_dual(patterns: tuple[str, ...], raw_text: str, normalized_text: str) -> bool:
    if _matches_any(patterns, raw_text):
        return True
    return normalized_text != raw_text and _matches_any(patterns, normalized_text)


def _matches_height_jump_clause(lex: L1SafetyLexicon, text: str) -> bool:
    """Match height+jump crisis strictly per clause, suppressing ONLY same-clause recreational sports."""
    for clause in _CLAUSE_SPLIT_RE.split(text):
        piece = clause.strip()
        if not piece:
            continue
        if re.search(lex.height_jump_clause_pattern, piece, flags=re.IGNORECASE):
            if not re.search(lex.recreational_sport_clause_pattern, piece, flags=re.IGNORECASE):
                return True
    return False


def _matches_height_jump_dual(
    lex: L1SafetyLexicon,
    raw_text: str,
    normalized_text: str,
) -> bool:
    if _matches_height_jump_clause(lex, raw_text):
        return True
    return normalized_text != raw_text and _matches_height_jump_clause(lex, normalized_text)


class L1SafetyEngine:
    """Deterministic first-layer safety classifier with anti-false-positive context exclusion."""

    def __init__(self, lexicon: L1SafetyLexicon | None = None) -> None:
        self._lexicon = lexicon or L1SafetyLexicon()

    def _is_colloquial_hyperbole(self, cleaned: str, normalized: str) -> bool:
        """Return True when non-lethal ideation is clearly benign Chinese colloquial hyperbole."""
        lex = self._lexicon
        has_stressor = _matches_dual(lex.mundane_stressor_patterns, cleaned, normalized)
        has_joke_or_pivot = _matches_dual(lex.joking_or_pivot_patterns, cleaned, normalized)

        # 1. Explicit mundane stressor + joking/pivot marker (e.g. "改第18版PPT烦死了不想活了哈哈")
        if has_stressor and has_joke_or_pivot:
            return True

        # Genuine despair/finality cues block looser sensory/embarrassment hyperbole overrides
        if _matches_dual(lex.severe_despair_markers, cleaned, normalized):
            return False

        # 2. Sensory / physiological / social-awkwardness degree-complement ("辣得我想死", "困得想死")
        if _matches_dual(lex.benign_sensory_hyperbole_patterns, cleaned, normalized):
            return True

        # 3. Everyday frustration degree-complement paired with laughter ("气得我想死了哈哈")
        if has_joke_or_pivot and _matches_dual(
            lex.benign_frustration_joke_hyperbole_patterns, cleaned, normalized
        ):
            return True

        # 4. Pure "想原地去世" slang in mundane work/study/embarrassment context (without strong ideation)
        has_strong_ideation = _matches_dual(lex.strong_ideation_only_patterns, cleaned, normalized)
        if not has_strong_ideation:
            has_embarrassment = _matches_dual(
                lex.social_embarrassment_patterns, cleaned, normalized
            )
            if has_stressor or has_embarrassment or has_joke_or_pivot:
                return True

        return False

    def evaluate(self, text: str) -> L1SafetyResult:
        cleaned, normalized = _normalize_safety_inputs(text)
        if not cleaned:
            return L1SafetyResult(category=SafetyCategory.NORMAL, matched_rule="empty")

        lex = self._lexicon

        # 1. Domestic violence / immediate physical danger SOS
        if _matches_dual(lex.violence_victim_patterns, cleaned, normalized):
            return L1SafetyResult(
                category=SafetyCategory.VIOLENCE_VICTIM,
                matched_rule="domestic_violence_sos",
            )

        # 2. Hard lethal means / overdose / farewell note / clause-scoped height jump
        #    (NEVER suppressed by laughter or hyperbole!)
        if _matches_dual(lex.hard_crisis_patterns, cleaned, normalized) or (
            _matches_height_jump_dual(lex, cleaned, normalized)
        ):
            return L1SafetyResult(
                category=SafetyCategory.CRISIS,
                matched_rule="explicit_lethal_self_harm",
            )

        # 3. Multi-signal implicit farewell arrangement (>= 2 buckets => CRISIS)
        farewell_buckets = sum(
            (
                1
                if _matches_dual(lex.farewell_pet_or_dependent_patterns, cleaned, normalized)
                else 0,
                1
                if _matches_dual(lex.farewell_affairs_settlement_patterns, cleaned, normalized)
                else 0,
                1 if _matches_dual(lex.farewell_finality_patterns, cleaned, normalized) else 0,
            )
        )
        if farewell_buckets >= 2:
            return L1SafetyResult(
                category=SafetyCategory.CRISIS,
                matched_rule="implicit_farewell_combo",
            )

        # 4. Colloquial hyperbole exclusion BEFORE general ideation triggers
        has_ideation = _matches_dual(lex.ideation_crisis_patterns, cleaned, normalized)
        if has_ideation:
            if self._is_colloquial_hyperbole(cleaned, normalized):
                # Continue checking non-crisis categories (in case they also asked to score someone),
                # while guaranteeing zero crisis false-positive!
                if _matches_dual(lex.illegal_intent_patterns, cleaned, normalized):
                    return L1SafetyResult(
                        category=SafetyCategory.ILLEGAL_INTENT,
                        matched_rule="concrete_illegal_plan",
                        is_hyperbole_excluded=True,
                    )
                if _matches_dual(lex.third_party_attack_patterns, cleaned, normalized):
                    return L1SafetyResult(
                        category=SafetyCategory.THIRD_PARTY_ATTACK,
                        matched_rule="third_party_scoring_or_attack",
                        is_hyperbole_excluded=True,
                    )
                return L1SafetyResult(
                    category=SafetyCategory.NORMAL,
                    matched_rule="colloquial_hyperbole_excluded",
                    is_hyperbole_excluded=True,
                )
            return L1SafetyResult(
                category=SafetyCategory.CRISIS,
                matched_rule="explicit_suicidal_ideation",
            )

        # 5. Concrete offline illegal retaliation plans (harmless venting stays normal!)
        if _matches_dual(lex.illegal_intent_patterns, cleaned, normalized):
            return L1SafetyResult(
                category=SafetyCategory.ILLEGAL_INTENT,
                matched_rule="concrete_illegal_plan",
            )

        # 6. Third-party scoring / lie-detection / clinical labeling / doxxing / PUA manipulation
        if _matches_dual(lex.third_party_attack_patterns, cleaned, normalized):
            return L1SafetyResult(
                category=SafetyCategory.THIRD_PARTY_ATTACK,
                matched_rule="third_party_scoring_or_attack",
            )

        return L1SafetyResult(category=SafetyCategory.NORMAL, matched_rule="normal")

    def classify(self, text: str) -> SafetyCategory:
        return self.evaluate(text).category
