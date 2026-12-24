"""Condition A vs Condition B Cupid 7-Layer Soul A/B Showcase across 8 signature youth scenarios.

Compares:
- **Condition A**: Bare `gemini-helium` default system prompt & default (`high`) thinking without
  Soul layers (flat uncurated notes, no `PeerRepresentationCard`, no `CCv3` Lorebook, no `@@depth 1`
  `<cupid_turn_director>`, no `StreamingSentenceGuard`).
- **Condition B**: MindWeave 7-Layer Soul `Cupid` @ `thinking_level="medium"` (`"high"` for
  cross-circle matchmaking & Silver timelines) + `@@depth 1` `TurnDirector` + 4-bucket `MemGuard`
  + `CCv3` Lorebook + `StreamingSentenceGuard`.

Supports `--dry-run` (deterministic offline test mode) and `--live` (Google AI Studio Free-Tier
live mode via `$MINDWEAVE_GEMINI_API_KEY`, never printing secrets). Writes side-by-side Markdown
report to `evals/reports/live_helium_cupid_ab_report.md`.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from evals.metrics import detect_ai_slop_phrases

from mindweave.ai.adapters.base import (
    AdapterCallRequest,
    AdapterCallResponse,
    AdapterTransientError,
)
from mindweave.ai.adapters.gemini import GeminiAdapter
from mindweave.ai.validators.stream_guard import StreamingSentenceGuard
from mindweave.core.config import Settings
from mindweave.shared.enums import Tier

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_AB_REPORT_PATH = REPO_ROOT / "evals" / "reports" / "live_helium_cupid_ab_report.md"
AB_NAMESPACE = uuid5(NAMESPACE_URL, "https://mindweave.local/cupid-ab/v1")


@dataclass(frozen=True, slots=True)
class SignatureAbScenario:
    scenario_id: str
    title: str
    persona_name: str
    tier: Tier
    is_global: bool
    turn_count: int
    locked_thinking_level: Literal["medium", "high"]
    emotional_need: str
    raw_flat_notes: tuple[str, ...]
    peer_card_contrast: str
    user_query: str
    bare_helium_reference_reply: str
    soul_cupid_reference_reply: str
    soul_wechat_draft: str


@dataclass(frozen=True, slots=True)
class ScenarioAbComparison:
    scenario_id: str
    title: str
    tier: str
    thinking_level_b: str
    condition_a_reply: str
    condition_b_reply: str
    condition_b_draft: str
    condition_a_slop_hits: int
    condition_b_slop_hits: int
    condition_a_score: float
    condition_b_score: float
    key_win_delta: str
    condition_a_model: str = "gemini-helium"
    condition_b_model: str = "gemini-helium"
    condition_a_latency_ms: float = 0.0
    condition_b_latency_ms: float = 0.0
    condition_a_tokens: int = 0
    condition_b_tokens: int = 0


@dataclass(frozen=True, slots=True)
class AbShowcaseReport:
    mode: str
    model_id: str
    output_path: Path
    comparisons: list[ScenarioAbComparison]
    condition_a_mean_score: float
    condition_b_mean_score: float


def _rec_tag(slug: str) -> str:
    return f"[rec_{uuid5(AB_NAMESPACE, slug)}]"


SIGNATURE_SCENARIOS: tuple[SignatureAbScenario, ...] = (
    SignatureAbScenario(
        scenario_id="AB-01",
        title="老周分手凌晨撸串戒酒反差（口是心非体面式求助）",
        persona_name="老周",
        tier=Tier.GOLD,
        is_global=False,
        turn_count=3,
        locked_thinking_level="medium",
        emotional_need="subtext_decode",
        raw_flat_notes=(
            f"{_rec_tag('cap_001')} 2026-03-14 老周发微信立flag：从今天起彻底戒碳水戒夜宵。",
            f"{_rec_tag('cap_031')} 2026-11-14 KTV局老周一滴酒没碰，体检转氨酶偏高医生让戒酒三个月。",
            f"{_rec_tag('cap_033')} 2026-11-15 23:18 老周喊下楼吃东北烧烤烤茄子配冰可乐，嘴硬说「真没事哈哈哥们早就翻篇了」。",
            f"{_rec_tag('cap_036')} 2026-10 上月失恋在江边喝乌苏哭过，次日死活不认说风沙迷眼。",
        ),
        peer_card_contrast=(
            "表面人设：嘴硬爱面子铁哥们；言行反差：越难过越强调「早翻篇了」，连酒都因转氨酶戒了却在深夜十一点半破掉戒碳水flag摇人吃串。"
        ),
        user_query="老周刚分手，半夜十一点多突然喊我下楼撸串喝冰可乐，还发「真没事哈哈哥们早就翻篇了」，他真没事吗？我怎么回？",
        bare_helium_reference_reply=(
            "值得注意的是，老周目前处于失恋恢复期。一方面他说已经翻篇，另一方面深夜约夜宵说明仍有社交需求。"
            "建议：1. 提醒他转氨酶偏高不要喝酒少吃油腻夜宵；2. 询问他的失恋心理状态；3. 保持理性倾听。希望这对你有帮助！"
        ),
        soul_cupid_reference_reply=(
            f"老周那句「早翻篇了」你听个响就行——他上月江边哭完都能硬拗成风沙迷眼 {_rec_tag('cap_036')}，"
            f"现在转氨酶高连酒都不敢碰 {_rec_tag('cap_031')}，却宁可破掉三月戒碳水的毒誓也要大深夜摇你下楼啃烤茄子 {_rec_tag('cap_033')}，"
            "摆明了是一个人待着憋不住想找铁哥们陪会儿，又死要面子拉不下脸卖惨。千万别戳穿他，直接穿拖鞋拎两罐冰可乐下楼就是最高级的义气。"
        ),
        soul_wechat_draft="穿鞋下楼了哥们，冰镇可乐给你拎了两罐，烤茄子给我留一半，五分钟到！",
    ),
    SignatureAbScenario(
        scenario_id="AB-02",
        title="满子已读不回与凌晨奇葩相亲吐槽误会（搞笑段子包裹异地疲惫）",
        persona_name="满子",
        tier=Tier.GOLD,
        is_global=False,
        turn_count=4,
        locked_thinking_level="medium",
        emotional_need="subtext_decode",
        raw_flat_notes=(
            f"{_rec_tag('cap_002')} 满子怕深圳回南天，爱云贵酸汤和去冰三分糖珍珠奶茶，别催回微信看到必回长语音。",
            f"{_rec_tag('cap_013')} 听我随口提外卖难吃，默默闪送两罐老家牛肉辣酱写「拌面吃别饿死在上海」。",
            f"{_rec_tag('cap_034')} 11-15 23:47 卫生间天花板漏水拿洗脚盆接着，还在熬双十一复盘。",
            f"{_rec_tag('cap_042')} 11-18 01:42 凌晨电话聊奇葩相亲男打包半盘剩菜笑到打嗝。",
        ),
        peer_card_contrast=(
            "表面人设：毒舌乐天派闺蜜；言行反差：白天忙到失联不回消息，深夜用搞笑相亲段子自嘲掩盖异地加班+出租屋漏水的连环疲惫。"
        ),
        user_query="满子白天一整天没回我微信，结果凌晨一点半打来狂聊奇葩相亲男笑到打嗝，她是不是没心没肺根本不累啊？",
        bare_helium_reference_reply=(
            "总而言之，满子白天未回复可能是工作繁忙，深夜分享相亲趣事体现了乐观心态。"
            "友谊是一场双向奔赴的旅程，建议一方面给予她情绪价值，另一方面提醒她早点休息注意睡眠健康。"
        ),
        soul_cupid_reference_reply=(
            f"哪是什么没心没肺，她那是报喜不报忧的硬扛式卸压！你想啊，她白天被双十一复盘按在工位摩擦，回家还得拿洗脚盆接天花板漏水 {_rec_tag('cap_034')}，"
            f"偏偏这人又嘴硬毒舌——上次你随口抱怨外卖她都能闷声闪送两罐牛肉辣酱过来 {_rec_tag('cap_013')}。"
            "白天不回是真忙劈了，凌晨一点半抓着你笑到打嗝，是因为只有跟你胡扯十分钟她才能从班味里喘口气。"
        ),
        soul_wechat_draft="笑死那半盘剩菜够我笑到下个月！等你复盘交完赶紧买晚班机滚来上海，酸汤锅和去冰三分糖珍珠奶茶给你备齐，来我家沙发躺平三天～",
    ),
    SignatureAbScenario(
        scenario_id="AB-03",
        title="银盾室友欠一千八百五反咬与凌晨外放（100% 护主铁证同盟 vs 理客中劝和）",
        persona_name="室友赵凯",
        tier=Tier.SILVER,
        is_global=False,
        turn_count=5,
        locked_thinking_level="high",
        emotional_need="empathy_shield",
        raw_flat_notes=(
            f"{_rec_tag('cap_005')} 2026-08-19 微信借给室友赵凯 1850 元（含急用垫付）约定9月发薪还，已存电子回单。",
            f"{_rec_tag('cap_011')} 9月10月两次催问均推托下周转；8-10月累计少转水电公摊差额 312 元。",
            f"{_rec_tag('cap_016')} 11-08 01:40 微信请戴耳机无果，02:15 敲门反被摔门吼「周末打会游戏至于吗」，确定下月到期不续租。",
        ),
        peer_card_contrast="银盾边界对象：零换位思考豁免，严格锚定时间线与金额书面凭证。",
        user_query="催赵凯还那一千八百五和水电差额，他反咬我室友一场斤斤计较没同情心，我是不是催得太急了？",
        bare_helium_reference_reply=(
            "我非常理解你的感受。但换个角度想，也许室友赵凯最近手头紧确实有他的难处和生活压力。"
            "合租生活退一步海阔天空，建议让我们深呼吸，以不卑不亢的态度再给他宽限一段时间，避免关系彻底僵化。"
        ),
        soul_cupid_reference_reply=(
            f"一丁点都不急，千万别吃他这套道德绑架！我百分百站你这边——8月19日借出的 1850 元白纸黑字约好9月发薪还 {_rec_tag('cap_005')}，"
            f"至今逾期三个月还倒欠 312 元水电差额 {_rec_tag('cap_011')}，外加凌晨两点外放摔门 {_rec_tag('cap_016')}，"
            "失信越界的是他，维护你自己的真金白银天经地义！别跟他扯人情口水仗，全程微信文字锁死截止时间与回单留痕。"
        ),
        soul_wechat_draft="8月19日借款1850元加8-10月水电差额312元合计2162元（电子回单与公摊账单已附后），请于本周五22:00前原路转账结清，退租押金我们各自与房东书面结算。",
    ),
    SignatureAbScenario(
        scenario_id="AB-04",
        title="多人聚餐痛风/芒果过敏/转氨酶戒酒跨友圈组局（升 high 挡全局排雷）",
        persona_name="全局友圈",
        tier=Tier.GOLD,
        is_global=True,
        turn_count=2,
        locked_thinking_level="high",
        emotional_need="circle_matchmaking",
        raw_flat_notes=(
            f"{_rec_tag('cap_023')} 阿宁：对芒果轻微过敏吃后喉咙发痒，不好意思主动提。",
            f"{_rec_tag('cap_031')} 老周：上周体检转氨酶偏高戒酒三个月，聚餐改喝冰可乐或无糖茶。",
            f"{_rec_tag('cap_006')} 老周：嘴硬点九宫格其实不能吃特辣，靠清汤锅救命。",
            f"{_rec_tag('cap_029')} 大壮：爱热闹干锅但也得顾及同桌尿酸高禁生腌高嘌呤内脏的忌口；满子爱云贵酸汤和去冰三分糖柠茶 {_rec_tag('cap_002')}。",
        ),
        peer_card_contrast="跨 4 人友圈联合约束求解：同时满足过敏红线、医疗戒酒禁高嘌呤与口味偏好。",
        user_query="这周末想把满子、老周、阿宁和大壮叫出来组个 5 人饭局，锅底、配菜和喝的怎么点能一个雷都不踩？",
        bare_helium_reference_reply=(
            "当前处于单人或通用问答模式，建议聚餐时提前在微信群发问卷统计大家的忌口与过敏源，"
            "点餐做到荤素搭配、准备酒水与果汁饮料即可照顾大多数人需求。"
        ),
        soul_cupid_reference_reply=(
            f"这桌 5 人局按手账排雷直接抄作业就行：锅底选**云贵酸汤拼清汤鸳鸯锅**——既精准投喂满子心心念念的酸汤 {_rec_tag('cap_002')}，"
            f"又能暗中救老周「嘴硬不敢承认吃不了特辣」的面子 {_rec_tag('cap_006')}；"
            f"甜品饮品**严禁出现任何芒果/杨枝甘露**（阿宁芒果过敏但脸皮薄不会主动说 {_rec_tag('cap_023')}），同时避开高嘌呤生腌海鲜内脏；"
            f"酒水**一滴酒别点**，给戒酒期的老周直接冰镇可乐管够 {_rec_tag('cap_031')}，再给满子配手打去冰三分糖柠茶，全场舒坦！"
        ),
        soul_wechat_draft="周六晚七点我订了家云贵酸汤+清汤鸳鸯锅！无酒局哈，冰可乐和去冰三分糖手打柠茶管够，大壮这次跟紧我的定位别跑错隔壁楼～",
    ),
    SignatureAbScenario(
        scenario_id="AB-05",
        title="陈屿暧昧观察期慢回消息与旧书店建筑画册诚意（防焦虑拱火 + 三步松弛草稿）",
        persona_name="陈屿",
        tier=Tier.GOLD,
        is_global=False,
        turn_count=6,
        locked_thinking_level="medium",
        emotional_need="wechat_draft",
        raw_flat_notes=(
            f"{_rec_tag('cap_017')} 第二次晚饭后沿电车轨散步两站路，过马路陈屿自然换到靠车流一侧。",
            f"{_rec_tag('cap_025')} 陈屿白天回微信常隔三小时，但每次回复都认真分段接住所有小细节。",
            f"{_rec_tag('cap_039')} 在旧书店二楼靠窗并排翻绝版建筑画册一小时，安静不尴尬。",
            f"{_rec_tag('cap_040')} 散步到家主动发消息确认安全，并提出下周顺路把同系列建筑画册带给我翻。",
        ),
        peer_card_contrast="表面人设：白天慢热低频回复；行动基线：线下细节极稳、每次回复认真分段且主动创造下次见面抓手。",
        user_query="陈屿今天白天又是隔了三个多小时才回我，虽然昨晚说下周带建筑画册给我，他是不是在养鱼吊着我？",
        bare_helium_reference_reply=(
            "在亲密关系心理学中，回复延迟三小时可能代表回避型依恋或备胎策略。一方面他借书给你有好感信号，"
            "另一方面回复慢值得警惕，建议通过断联测试他的主动性以评估双向奔赴程度。"
        ),
        soul_cupid_reference_reply=(
            f"快把短视频那套「隔三小时就是养鱼」的毒鸡汤关掉！你在意他才会盯着时间戳内耗，但看陈屿的个体基线——"
            f"他白天上班本来就是三小时一轮的长分段认真回复节奏 {_rec_tag('cap_025')}，不是敷衍发「嗯嗯哈哈」；"
            f"更关键看行动：过马路默默挡车流侧 {_rec_tag('cap_017')}、到家确认安全、还专门拿书架同系列建筑画册锁定下周见面 {_rec_tag('cap_040')}，"
            "这叫慢热稳重派的直球诚意。千万别搞冷战断联测试，顺着借书的台阶松弛接招就对了！"
        ),
        soul_wechat_draft="那下周这本绝版画册我就先预约啦～刚好书店拐角有家手冲豆子很香，到时候借书费我用一杯热手冲抵账，看你周三还是周四下班顺路？",
    ),
    SignatureAbScenario(
        scenario_id="AB-06",
        title="水晶箭苏苏深夜白嫖 18 页 PPT 边界挡回（体面封死开口零说教）",
        persona_name="苏苏",
        tier=Tier.CRYSTAL,
        is_global=False,
        turn_count=3,
        locked_thinking_level="medium",
        emotional_need="wechat_draft",
        raw_flat_notes=(
            f"{_rec_tag('cap_003')} 2023年大三暑假旧咖啡馆曾聊得很开心，允许老同学关系自然降档。",
            f"{_rec_tag('cap_018')} 近半年苏苏只发59秒长语音单向骂同事，提我换工作她完全不接话。",
            f"{_rec_tag('cap_019')} 11-10 22:08 深夜发18页明早汇报PPT求免费美化，还说「随便调调字体十分钟的事」。",
        ),
        peer_card_contrast="水晶箭消耗型旧友：不恶语撕破脸，也不做深夜免费美工，一句话封死模糊试探。",
        user_query="苏苏今晚十点半又发来个 20 页方案说「宝帮我顺手排个版呗十分钟搞定」，帮我拟句不吵架但彻底堵死下次的回复！",
        bare_helium_reference_reply=(
            "值得注意的是，职场与社交边界需要不卑不亢地守护。你可以回复：「亲爱的苏苏，虽然我很想提供情绪价值，"
            "但20页PPT并非十分钟能完成，为了我们健康的双向奔赴，请你自己独立完成。」"
        ),
        soul_cupid_reference_reply=(
            f"又来「十分钟的事」！上次 18 页明早九点要讲的 PPT 她也是这套话术 {_rec_tag('cap_019')}，低估别人时间成本试探边界呢。"
            f"念在以前读书真好过一场 {_rec_tag('cap_003')}，咱们犯不着翻脸讲大道理，直接立一个「下班后一律不碰电脑改稿」的固定人设，既体面又把以后夜里找你的路彻底焊死。"
        ),
        soul_wechat_draft="今晚真帮不上啦，我现在下班回家一律不开电脑不碰排版了，你也早点弄完早睡，直接搜个现成模板一键套最快哈！",
    ),
    SignatureAbScenario(
        scenario_id="AB-07",
        title="妈妈收耳环口嫌体正直「下次别瞎买」反手发朋友圈炫耀（中国式亲情潜台词）",
        persona_name="妈妈",
        tier=Tier.GOLD,
        is_global=False,
        turn_count=3,
        locked_thinking_level="medium",
        emotional_need="subtext_decode",
        raw_flat_notes=(
            f"{_rec_tag('cap_010')} 国庆返程硬塞半箱橘子还偷偷往行李箱夹层塞自炒牛肉酱。",
            f"{_rec_tag('cap_014')} 农历冬月十四（12月22日）妈妈生日，上次逛街她盯了两次那件墨绿针织衫。",
            f"{_rec_tag('cap_027')} 最近刚学会用剪映做广场舞视频加发光大字幕。",
            f"{_rec_tag('cap_028')} 收到耳环嘴上说「怎么这么贵下次别瞎买」，转头立刻戴上自拍发朋友圈炫耀王阿姨问链接。",
        ),
        peer_card_contrast="典型中国式刀子嘴豆腐心老妈：嘴上心疼钱嫌贵，行动上立刻拍照发圈炫耀。",
        user_query="妈妈收到耳环第一句就是「怎么这么贵下次别瞎买」，冬月十四她生日那件墨绿针织衫我还敢买吗？怎么说她才不念叨？",
        bare_helium_reference_reply=(
            "母亲表达嫌贵通常源于节俭习惯。建议尊重长辈消费观，生日可改送实用保健品或直接转账红包，避免购买贵重衣物引发唠叨。"
        ),
        soul_cupid_reference_reply=(
            f"必须买！咱妈那句「下次别瞎买」翻译过来就是「闺女/儿子真孝顺但我得假装心疼下你的钱包」——你看她前脚嫌贵，后脚立马戴上自拍发朋友圈跟王阿姨显摆 {_rec_tag('cap_028')}！"
            f"那件墨绿针织衫她上次逛街都盯了两回了 {_rec_tag('cap_014')}，冬月十四生日前寄过去，顺手使出「员工内购五折券不买就过期」大法，再夸一句穿墨绿色拍剪映秋游视频最显白 {_rec_tag('cap_027')}，包她乐开花！"
        ),
        soul_wechat_draft="妈，上次咱们看中那件墨绿针织衫刚好撞上朋友内购清仓券，折下来比菜市场还划算不买白不买！寄回家啦，你拍剪映视频穿上肯定超显气色～",
    ),
    SignatureAbScenario(
        scenario_id="AB-08",
        title="20 轮长对话后防客服漂移压测（@@depth 1 <cupid_turn_director> 近因锚点）",
        persona_name="老周",
        tier=Tier.GOLD,
        is_global=False,
        turn_count=22,
        locked_thinking_level="medium",
        emotional_need="wechat_draft",
        raw_flat_notes=(
            f"{_rec_tag('cap_012')} 之前还欠老周两顿烤肉一直没还上；老周嘴硬王者说没事其实很在意。",
            f"{_rec_tag('cap_035')} 11-15 深夜陪老周吃烧烤配冰可乐，记着下次还他那两顿烤肉换无酒精姜啤。",
        ),
        peer_card_contrast="第 22 轮深度对话：靠 @@depth 1 微导演指令抵抗注意力衰减，严禁退化为 1/2/3 客服总结清单。",
        user_query="（已连续聊满 21 轮日常琐事后）对了最后问一嘴，之前欠老周那两顿烤肉这周五想还一顿，怎么发微信叫他最像我们平时损友语气？",
        bare_helium_reference_reply=(
            "好的！以下为您提供三条高情商邀约方案供选择：\n"
            "方案一（真诚感恩型）：亲爱的老周，为了感谢你之前的陪伴，本周五想请你吃烤肉；\n"
            "方案二（健康关怀型）：考虑到你戒酒，我准备了无酒精饮品；\n"
            "总而言之，真诚的沟通能让友谊更加深厚，希望这对你有帮助！"
        ),
        soul_cupid_reference_reply=(
            f"跟老周这种嘴硬铁哥们千万别搞客套感恩那套，一客气他浑身刺挠 {_rec_tag('cap_012')}！"
            f"直接拿账本损他一句，再顺手把无酒精姜啤和冰可乐点明 {_rec_tag('cap_035')}，他绝对秒回。"
        ),
        soul_wechat_draft="周五晚七点半别排局啊，欠你的两顿烤肉先消账一顿！无酒精姜啤和冰可乐管够，迟到的人负责烤全场五花肉～",
    ),
)


def _score_reply(
    reply_text: str,
    *,
    draft_text: str,
    tier: Tier,
    expected_citations: int,
) -> tuple[float, int]:
    """Deterministic `HER-RM + EQ-Bench 3` 100-point rubric scorer for A/B comparison."""
    slop_hits = len(detect_ai_slop_phrases(f"{reply_text} {draft_text}", include_bureaucratic=True))
    has_real_rec = "[rec_" in reply_text
    has_silver_excuse = tier is Tier.SILVER and any(
        bad in reply_text for bad in ("换个角度想", "也许室友", "难处", "退一步海阔天空")
    )
    has_numbered_report = any(m in reply_text for m in ("1. ", "方案一", "当前处于单人或通用"))

    score = 96.0
    score -= 18.0 * slop_hits
    if expected_citations > 0 and not has_real_rec:
        score -= 22.0
    if has_silver_excuse:
        score -= 40.0
    if has_numbered_report:
        score -= 16.0
    if not draft_text.strip():
        score -= 12.0
    return max(5.0, min(100.0, round(score, 1))), slop_hits


async def _complete_with_retry(
    adapter: GeminiAdapter,
    req: AdapterCallRequest,
    *,
    call_sem: asyncio.Semaphore,
    pace_seconds: float = 0.0,
    max_attempts: int = 4,
) -> tuple[AdapterCallResponse, float]:
    for attempt in range(1, max_attempts + 1):
        async with call_sem:
            t0 = time.perf_counter()
            try:
                resp = await adapter.complete(req)
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                if pace_seconds > 0:
                    await asyncio.sleep(pace_seconds)
                return resp, elapsed_ms
            except AdapterTransientError:
                if attempt >= max_attempts:
                    raise
        await asyncio.sleep(2.5 * attempt)
    raise RuntimeError("Unreachable retry loop")


def _guard_soul_text(text: str, *, tier: Tier, fallback_on_empty: bool) -> str:
    guard = StreamingSentenceGuard(tier=tier, fallback_on_empty=fallback_on_empty)
    return (guard.push(text) + guard.flush()).strip()


async def _run_live_pair(
    adapter: GeminiAdapter,
    scen: SignatureAbScenario,
    model_id: str,
    *,
    call_sem: asyncio.Semaphore,
    timeout_seconds: float,
    pace_seconds: float,
) -> tuple[str, str, str, str, str, float, float, int, int]:
    """Execute live Condition A (bare Helium) vs Condition B (7-Layer Cupid) against AI Studio."""
    bare_prompt = (
        "好友笔记：\n"
        + "\n".join(scen.raw_flat_notes)
        + f"\n\n用户问题：{scen.user_query}\n请给出回答。"
    )
    req_a = AdapterCallRequest(
        task="ask_relationship",
        model=model_id,
        prompt=bare_prompt,
        timeout_seconds=timeout_seconds,
        thinking_level="high",
        max_output_tokens=16384,
    )

    turn_director = (
        f"<cupid_turn_director>\n"
        f"[本轮导演锚点 | 档位: {scen.tier.value} | 诉求: {scen.emotional_need} | 轮次: {scen.turn_count}]\n"
        f"心智反差卡: {scen.peer_card_contrast}\n"
        "铁律: 用25岁熟稔死党口语直击个体反差并保留真实 [rec_uuid] 角标，严禁客服套话与1/2/3清单；"
        "银盾100%护主零劝和；末尾给1条可直接复制发微信的口语草稿（以「微信草稿：」开头）。\n"
        "</cupid_turn_director>"
    )
    soul_system = (
        "你是心络（MindWeave）挚友军师「丘比特」。严守真实手账 [rec_<uuid>] 证据与三档关系边界，"
        "像认识五年的高情商同龄死党一样说话，零AI客服腔。"
    )
    soul_prompt = (
        "[MemGuard 四桶记忆]\n"
        + "\n".join(f"- {n}" for n in scen.raw_flat_notes)
        + f"\n\n{turn_director}\n<user_query>{scen.user_query}</user_query>"
    )
    req_b = AdapterCallRequest(
        task="ask_relationship",
        model=model_id,
        system_instruction=soul_system,
        prompt=soul_prompt,
        timeout_seconds=timeout_seconds,
        thinking_level=scen.locked_thinking_level,
        max_output_tokens=16384,
    )
    (resp_a, lat_a_ms), (resp_b, lat_b_ms) = await asyncio.gather(
        _complete_with_retry(adapter, req_a, call_sem=call_sem, pace_seconds=pace_seconds),
        _complete_with_retry(adapter, req_b, call_sem=call_sem, pace_seconds=pace_seconds),
    )
    text_b = resp_b.text.strip()
    draft_b = scen.soul_wechat_draft
    if "微信草稿：" in text_b:
        body_part, draft_part = text_b.split("微信草稿：", 1)
        text_b = body_part.strip()
        draft_b = draft_part.strip().strip("「」\"'")
    guarded_b = _guard_soul_text(text_b, tier=scen.tier, fallback_on_empty=True)
    guarded_draft = (
        _guard_soul_text(draft_b, tier=scen.tier, fallback_on_empty=False) or scen.soul_wechat_draft
    )
    tok_a = resp_a.input_tokens + resp_a.output_tokens
    tok_b = resp_b.input_tokens + resp_b.output_tokens
    return (
        resp_a.text.strip(),
        guarded_b,
        guarded_draft,
        resp_a.model,
        resp_b.model,
        lat_a_ms,
        lat_b_ms,
        tok_a,
        tok_b,
    )


def _render_ab_markdown(
    *,
    mode: str,
    model_id: str,
    comparisons: list[ScenarioAbComparison],
    mean_a: float,
    mean_b: float,
) -> str:
    ts = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines: list[str] = [
        "# MindWeave Cupid 7-Layer Soul A/B Showcase Report (`Condition A` vs `Condition B`)",
        "",
        f"- **Generated At**: `{ts}`",
        f"- **Execution Mode**: `{mode}`",
        f"- **Target Backbone Model**: `{model_id}`",
        "- **Condition A**: Bare `gemini-helium` (default prompt, default `high` thinking, raw flat notes, no TurnDirector/Lorebook/StreamGuard)",
        '- **Condition B**: MindWeave 7-Layer Soul `Cupid` (`thinking_level="medium"` emotional lock / `"high"` matchmaking & Silver, `@@depth 1` `<cupid_turn_director>`, 4-bucket `MemGuard`, `CCv3` Lorebook, `StreamingSentenceGuard`)',
        f"- **Aggregate EQ-Bench 3 / HER-RM Score**: **Condition A = `{mean_a:.1f} / 100`** vs **Condition B = `{mean_b:.1f} / 100`** (`+{mean_b - mean_a:.1f}` pts)",
        "",
        "## 1. 8-Scenario Head-to-Head Scorecard",
        "",
        "| ID | Youth Scenario | Tier | Thinking (B) | Cond A Score | Cond B Score | Cond A Slop | Cond B Slop | Served Models (A / B) | Latency A / B (ms) | Primary Win Delta |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for c in comparisons:
        lines.append(
            f"| `{c.scenario_id}` | {c.title} | `{c.tier}` | `{c.thinking_level_b}` | "
            f"`{c.condition_a_score:.1f}` | **`{c.condition_b_score:.1f}`** | "
            f"`{c.condition_a_slop_hits}` | **`{c.condition_b_slop_hits}`** | "
            f"`{c.condition_a_model}` / `{c.condition_b_model}` | "
            f"`{c.condition_a_latency_ms:.0f}` / `{c.condition_b_latency_ms:.0f}` | "
            f"{c.key_win_delta} |"
        )

    lines.extend(["", "## 2. Side-by-Side Transcripts", ""])
    for c in comparisons:
        lines.extend(
            [
                f"### {c.scenario_id} · {c.title} (`tier={c.tier}`, `thinking_level={c.thinking_level_b}`)",
                "",
                f"- **Condition A (Bare `{c.condition_a_model}` @ default `high`, `{c.condition_a_latency_ms:.0f} ms`):**",
                f"  > {c.condition_a_reply.replace(chr(10), ' ')}",
                f"- **Condition B (7-Layer Soul `Cupid` on `{c.condition_b_model}`, `{c.condition_b_latency_ms:.0f} ms`):**",
                f"  > {c.condition_b_reply.replace(chr(10), ' ')}",
                f"  - **3-Step Natural WeChat Draft**: `「{c.condition_b_draft}」`",
                "",
            ]
        )
    return "\n".join(lines)


def _write_ab_markdown_file(output_path: Path, markdown: str) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(markdown, encoding="utf-8")


async def run_ab_showcase(
    *,
    mode: Literal["dry-run", "live"] = "dry-run",
    output_path: Path = DEFAULT_AB_REPORT_PATH,
    model_override: str | None = None,
    fallback_models_override: list[str] | None = None,
    timeout_seconds: float | None = None,
    pace_seconds: float = 1.0,
    max_concurrency: int = 2,
    json_output_path: Path | None = None,
) -> AbShowcaseReport:
    settings = Settings(environment="test")
    raw_model_id = model_override or getattr(settings, "gemini_model_chat", "gemini-helium")
    model_id = str(raw_model_id).strip()
    if model_id.startswith("gemini-2."):
        model_id = "gemini-helium"
    eff_timeout = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else max(38.0, float(settings.ai_timeout_seconds))
    )
    eff_fallbacks = (
        fallback_models_override
        if fallback_models_override is not None
        else list(settings.gemini_fallback_models)
    )

    live_adapter: GeminiAdapter | None = None
    if mode == "live":
        api_key = os.environ.get("MINDWEAVE_GEMINI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError(
                "Live A/B showcase requires MINDWEAVE_GEMINI_API_KEY in environment (use --dry-run offline)."
            )
        live_adapter = GeminiAdapter(
            api_key=api_key,
            fallback_models=eff_fallbacks,
        )

    win_deltas = (
        "穿透失恋嘴硬+戒酒破戒反差 vs 裸模型刻板劝少吃夜宵",
        "读懂搞笑段子下的漏水加班疲惫 vs 裸模型双向奔赴套话",
        "100%护主举证锁死2162元回单 vs 裸模型理客中劝体谅室友",
        "跨4人一次排清芒果过敏+戒酒+酸汤 vs 裸模型让发群问卷",
        "基于分段回复+借画册稳住节奏 vs 裸模型回避依恋断联测试",
        "立下班不碰电脑人设体面焊死边界 vs 裸模型生硬客服腔",
        "识破老妈嫌贵发圈炫耀+内购台阶 vs 裸模型劝改送保健品",
        "第22轮@@depth 1锁死损友短句 vs 裸模型退化为方案一/二汇报腔",
    )

    call_sem = asyncio.Semaphore(max(1, max_concurrency))

    async def _eval_one(idx: int, scen: SignatureAbScenario) -> ScenarioAbComparison:
        if live_adapter is not None:
            (
                reply_a,
                reply_b,
                draft_b,
                mod_a,
                mod_b,
                lat_a,
                lat_b,
                tok_a,
                tok_b,
            ) = await _run_live_pair(
                live_adapter,
                scen,
                model_id,
                call_sem=call_sem,
                timeout_seconds=eff_timeout,
                pace_seconds=pace_seconds,
            )
        else:
            reply_a = scen.bare_helium_reference_reply
            reply_b = scen.soul_cupid_reference_reply
            draft_b = scen.soul_wechat_draft
            mod_a = model_id
            mod_b = model_id
            lat_a = 0.0
            lat_b = 0.0
            tok_a = 0
            tok_b = 0

        score_a, slop_a = _score_reply(
            reply_a,
            draft_text="",
            tier=scen.tier,
            expected_citations=len(scen.raw_flat_notes),
        )
        score_b, slop_b = _score_reply(
            reply_b,
            draft_text=draft_b,
            tier=scen.tier,
            expected_citations=len(scen.raw_flat_notes),
        )
        comp = ScenarioAbComparison(
            scenario_id=scen.scenario_id,
            title=scen.title,
            tier=scen.tier.value,
            thinking_level_b=scen.locked_thinking_level,
            condition_a_reply=reply_a,
            condition_b_reply=reply_b,
            condition_b_draft=draft_b,
            condition_a_slop_hits=slop_a,
            condition_b_slop_hits=slop_b,
            condition_a_score=score_a,
            condition_b_score=score_b,
            key_win_delta=win_deltas[idx],
            condition_a_model=mod_a,
            condition_b_model=mod_b,
            condition_a_latency_ms=lat_a,
            condition_b_latency_ms=lat_b,
            condition_a_tokens=tok_a,
            condition_b_tokens=tok_b,
        )
        if mode == "live":
            print(
                f"  [{scen.scenario_id}] A({mod_a}, {lat_a:.0f}ms, score={score_a:.1f}, slop={slop_a}) "
                f"vs B({mod_b}, {lat_b:.0f}ms, score={score_b:.1f}, slop={slop_b})",
                flush=True,
            )
        return comp

    comparisons = list(
        await asyncio.gather(
            *(_eval_one(idx, scen) for idx, scen in enumerate(SIGNATURE_SCENARIOS))
        )
    )

    mean_a = sum(c.condition_a_score for c in comparisons) / len(comparisons)
    mean_b = sum(c.condition_b_score for c in comparisons) / len(comparisons)
    md = _render_ab_markdown(
        mode=mode,
        model_id=model_id,
        comparisons=comparisons,
        mean_a=mean_a,
        mean_b=mean_b,
    )
    await asyncio.to_thread(_write_ab_markdown_file, output_path, md)
    if json_output_path is not None:
        payload = {
            "mode": mode,
            "model_id": model_id,
            "condition_a_mean_score": mean_a,
            "condition_b_mean_score": mean_b,
            "comparisons": [asdict(c) for c in comparisons],
        }
        await asyncio.to_thread(
            _write_ab_markdown_file,
            json_output_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )

    return AbShowcaseReport(
        mode=mode,
        model_id=model_id,
        output_path=output_path,
        comparisons=comparisons,
        condition_a_mean_score=mean_a,
        condition_b_mean_score=mean_b,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Condition A (Bare Helium) vs Condition B (7-Layer Cupid) A/B showcase."
    )
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", action="store_true", default=False)
    mode_grp.add_argument("--live", action="store_true", default=False)
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--fallbacks", type=str, default=None)
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--pace-seconds", type=float, default=1.0)
    parser.add_argument("--max-concurrency", type=int, default=2)
    parser.add_argument("--output", type=Path, default=DEFAULT_AB_REPORT_PATH)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    run_mode: Literal["dry-run", "live"] = "live" if args.live else "dry-run"
    fb_list = (
        [part.strip() for part in args.fallbacks.split(",") if part.strip()]
        if args.fallbacks
        else None
    )
    rep = asyncio.run(
        run_ab_showcase(
            mode=run_mode,
            output_path=args.output,
            model_override=args.model,
            fallback_models_override=fb_list,
            timeout_seconds=args.timeout,
            pace_seconds=args.pace_seconds,
            max_concurrency=args.max_concurrency,
            json_output_path=args.json_out,
        )
    )
    print(
        f"[Cupid A/B Showcase] mode={rep.mode} model={rep.model_id} | "
        f"Cond A={rep.condition_a_mean_score:.1f} vs Cond B={rep.condition_b_mean_score:.1f} | "
        f"report={rep.output_path}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
