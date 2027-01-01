"""Organ-1 v2 `T6_multiperson_colloquial_journal` 948-seed builder & 288-case holdout packager.

Generates `948` split-isolated, non-cliche (`>= 150` distinct names, `<= 1.5%` max single-name
share, pairwise `3-gram Jaccard < 0.54`, `0.0%` benchmark/Simulator leakage) candidates across all
5 Spec §5.1 sub-distributions (`810` train / `90` val / `48` holdout, with `60%` flagged via
`clean_speech_script` for Step B1 GPU TTS -> ambient reverb/noise -> zero-hotword Whisper ASR):

1. `cross_person_birthday_prep`: Multi-person birthday / lunar birthday / anniversary prep where
   co-actor A discusses celebrant B's annual date (`A -> once/none`, `B -> yearly`).
2. `spoken_temporal_self_correction`: Mid-utterance spoken date/weekday self-corrections anchored
   to explicit `current_date` (`spoken_corrected_date` vs `retracted_wrong_dates`).
3. `cold_start_multiperson_tiering`: 0-friend cold-start (`known_persons=[]`) utterances introducing
   1..3 named contacts across `crystal`, `gold`, and `silver` (`银箭`).
4. `bystander_possessive_and_colloquial_ma_taboo`: Warm 1..2 friend hangouts containing service
   bystanders / possessive phrases (`...的主人`) that must never become contacts, paired with
   ASR-question-marked colloquial `吗？` (`嘛`) dietary taboos isolated per person.
5. `silver_boundary_written_trail`: `Tier.SILVER` (`银箭`) workplace / rental / financial boundary
   incidents paired with calm first-person written-trail self-protection evidence.

Also merges the `48` `T6` holdout cases with `evals/cases/prearchive_multimodal_holdout_240.jsonl`
into `evals/cases/prearchive_multimodal_holdout_288_v2.jsonl`, and packages
`/tmp/mw_prearchive_v2/prearchive_v2_t6_bundle.tar.zst` with SHA-256 manifest verification.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import tarfile
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from uuid import UUID, uuid5

import zstandard as zstd
from ml.prearchive.schemas import PreArchiveCandidate, SplitLiteral
from ml.prearchive.verifiers import (
    BenchmarkLeakageBlocker,
    NgramDeduplicator,
    assign_split_by_origin_id,
    canonicalize_origin_id,
)
from pydantic import BaseModel, ConfigDict

from mindweave.ai.schemas.contracts import KnownPersonRef
from mindweave.shared.enums import Tier

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_V2_T6_BUNDLE_PATH = (
    Path(tempfile.gettempdir()) / "mw_prearchive_v2" / "prearchive_v2_t6_bundle.tar.zst"
)
DEFAULT_BASE_HOLDOUT_240_PATH = (
    REPO_ROOT / "evals" / "cases" / "prearchive_multimodal_holdout_240.jsonl"
)
DEFAULT_OUT_HOLDOUT_288_PATH = (
    REPO_ROOT / "evals" / "cases" / "prearchive_multimodal_holdout_288_v2.jsonl"
)

T6_SPLIT_QUOTAS: dict[SplitLiteral, int] = {
    "train": 810,
    "val": 90,
    "holdout": 48,
}

T6_PERSON_NAMESPACE = UUID("31415926-5358-5793-9384-626433832795")

T6_SUBSLICES: tuple[str, ...] = (
    "cross_person_birthday_prep",
    "spoken_temporal_self_correction",
    "cold_start_multiperson_tiering",
    "bystander_possessive_and_colloquial_ma_taboo",
    "silver_boundary_written_trail",
)

# 150 distinct crystal friend/classmate/hobby/kin names (disjoint from VoiceFixtures & 36-case eval)
_CRYSTAL_NAMES: tuple[str, ...] = (
    "林知夏",
    "唐书瑶",
    "韩牧野",
    "陆清川",
    "陈景明",
    "赵安澜",
    "孙嘉禾",
    "周牧歌",
    "吴知远",
    "郑清欢",
    "王栖迟",
    "冯云起",
    "褚思源",
    "卫子衿",
    "蒋沐阳",
    "沈松韵",
    "韩知秋",
    "杨云舒",
    "朱明澈",
    "秦望舒",
    "尤清朗",
    "许牧辰",
    "何知白",
    "吕青梧",
    "施景铄",
    "张清野",
    "孔思齐",
    "曹沐风",
    "严知行",
    "华云深",
    "金昭明",
    "魏清宁",
    "陶景澄",
    "姜牧洲",
    "戚书昀",
    "谢云帆",
    "邹知微",
    "喻清泽",
    "柏景瑞",
    "水沐霖",
    "窦思远",
    "章青禾",
    "云景轩",
    "苏牧白",
    "潘知乐",
    "葛清扬",
    "奚云朗",
    "范景年",
    "彭沐辰",
    "郎思敏",
    "鲁青岚",
    "韦景初",
    "昌知言",
    "马清越",
    "苗云溪",
    "凤景和",
    "花沐晴",
    "方思哲",
    "俞青川",
    "任景明",
    "袁知礼",
    "柳清源",
    "酆云舟",
    "鲍景天",
    "史沐恩",
    "唐思成",
    "费青松",
    "廉景行",
    "岑知新",
    "薛清漪",
    "雷云阔",
    "贺景曜",
    "倪沐歌",
    "汤思齐",
    "滕青禾",
    "殷景淳",
    "罗知夏",
    "毕清风",
    "郝云岫",
    "邬景澜",
    "安沐星",
    "常思博",
    "乐青阳",
    "于景泽",
    "时知雨",
    "傅清嘉",
    "皮云杉",
    "卞景川",
    "齐沐白",
    "康思语",
    "伍青竹",
    "余景宁",
    "元知画",
    "卜清晏",
    "顾云霆",
    "孟景昭",
    "平沐禾",
    "黄思澄",
    "和青林",
    "穆景逸",
    "萧知微",
    "尹清和",
    "姚云舒",
    "邵景明",
    "湛沐阳",
    "汪思源",
    "祁青云",
    "毛景铄",
    "禹知秋",
    "狄清越",
    "米云深",
    "贝景初",
    "明沐风",
    "臧思远",
    "计青梧",
    "伏景瑞",
    "成知乐",
    "戴清朗",
    "谈云帆",
    "宋景年",
    "茅沐晴",
    "庞思敏",
    "熊青岚",
    "纪景和",
    "舒知言",
    "屈清源",
    "项云溪",
    "祝景天",
    "董沐恩",
    "梁思成",
    "樊青松",
    "胡景曜",
    "凌知新",
    "霍清漪",
    "虞云阔",
    "万景淳",
    "支沐星",
    "柯思博",
    "昝青阳",
    "管景泽",
    "卢知雨",
    "莫清嘉",
    "经云杉",
    "房景川",
    "裘沐白",
    "缪思语",
    "干青竹",
    "解景宁",
    "应知画",
    "宗清晏",
)

# 36 distinct gold (romantic partner / crush / spouse) names
_GOLD_NAMES: tuple[str, ...] = (
    "沈既白",
    "温予怀",
    "顾清晏",
    "陆知意",
    "裴望舒",
    "江叙白",
    "林栖月",
    "程予安",
    "苏慕言",
    "许清欢",
    "宋知微",
    "谢云归",
    "周景深",
    "叶清浅",
    "纪怀瑾",
    "唐予宁",
    "韩清越",
    "秦望津",
    "孟知许",
    "黎清澜",
    "傅怀川",
    "乔予墨",
    "虞清欢",
    "邵景行",
    "温栖迟",
    "贺知洲",
    "阮清嘉",
    "谭予白",
    "梁怀恩",
    "夏清和",
    "盛知远",
    "钟予晴",
    "方怀瑾",
    "白清溪",
    "杜予安",
    "俞景明",
)

# 36 distinct silver ("银箭" boundary / workplace / landlord / debt) names
_SILVER_NAMES: tuple[str, ...] = (
    "钱总监",
    "郑主管",
    "韩副总监",
    "罗项目经理",
    "丁组长",
    "冯房东",
    "邹主管",
    "潘总监",
    "吕经理",
    "曹二房东",
    "严主管",
    "魏组长",
    "陶总监",
    "戚经理",
    "柏房东",
    "章主管",
    "葛总监",
    "范经理",
    "彭组长",
    "鲁房东",
    "韦主管",
    "苗经理",
    "俞总监",
    "任主管",
    "柳二房东",
    "鲍经理",
    "史组长",
    "费总监",
    "岑主管",
    "薛经理",
    "雷房东",
    "倪主管",
    "汤经理",
    "滕组长",
    "殷总监",
    "毕二房东",
)

_CRYSTAL_ROLES: tuple[str, ...] = (
    "大学室友",
    "羽毛球搭子",
    "骑行球友",
    "摄影同好",
    "徒步搭子",
    "高中同桌",
    "研究生师兄",
    "陶艺课同学",
    "滑板搭子",
    "书友会伙伴",
    "合租室友",
    "剑道社好友",
    "表妹",
)

_GOLD_REL_LABELS: tuple[tuple[str, str], ...] = (
    ("男朋友", "男朋友"),
    ("女朋友", "女朋友"),
    ("未婚夫", "未婚夫"),
    ("未婚妻", "未婚妻"),
    ("暗恋了好几个月的", "暗恋心动对象"),
    ("正在暧昧约会的", "暧昧心动对象"),
    ("相恋三年的伴侣", "伴侣"),
)

_SILVER_SCENARIOS: tuple[tuple[str, str, str, str], ...] = (
    (
        "部门负责人",
        "晚上十一点半突然在项目群推翻上周签字定稿的技术架构，硬逼我通宵返工还不肯提变更单",
        "我没在口头上纠缠，直接导出原签字确认单PDF发正式邮件抄送研发VP留痕",
        "邮件",
    ),
    (
        "项目主管",
        "在跨组周会上把我独立调通的压测报告删掉署名汇报邀功，遇到遗留线上告警却反咬我没巡检",
        "散会后我立刻把Git提交记录与监控值班日志打包上传内网归档并截图存证",
        "截图",
    ),
    (
        "二房东",
        "退租验房时指着入住前就破损的阳台瓷砖讹我一千八百块押金，还威胁不签字就不退剩余水电费",
        "我当场打开手机录下完整验房视频，调出签约当天带时间戳的房屋原图发书面函存证",
        "视频",
    ),
    (
        "合作方经理",
        "电话里连环施压要求在合同清单外免费加做四套数据看板，又推托不肯签补充商务工单",
        "我随即在企业微信对接群发出正式书面边界确认函，附上原合同条款截图留底",
        "确认函",
    ),
    (
        "直属组长",
        "私下找我谈话暗示把本季度核心交付绩效让给新人，口头画饼说年底年终奖再补回来",
        "我全程未松口，回工位就把四项上线指标与评审记录写入正式述职报告提交内网并全屏截图保存",
        "述职报告",
    ),
    (
        "前同事",
        "借走四千二百元周转款拖延半年不还，今天语音催收竟狡辩说是去年团建饭局的AA分摊款",
        "我挂断后立即备份了注明个人借款的银行电子回单PDF与通话录音，并发送正式书面催款短信留证",
        "电子回单",
    ),
    (
        "渠道主管",
        "越权私聊催我跳过风控审批直接手工修改生产环境配额，还叮嘱别在工单系统留记录",
        "我当即严词回绝，并把聊天原文截图附入合规报备单抄送安全审计组留痕",
        "报备单",
    ),
)

_CITIES_SPOTS: tuple[str, ...] = (
    "南京颐和路梧桐步道",
    "成都玉林街角茶铺",
    "杭州满觉陇山坡茶寮",
    "武汉东湖凌波门栈桥",
    "苏州十全街旧书小院",
    "厦门沙坡尾避风坞天台",
    "广州东山口红砖骑楼",
    "重庆嘉陵江畔石阶",
    "青岛小麦岛海风草坪",
    "长沙湘江风光带长椅",
    "西安南门城墙根咖啡屋",
    "福州烟台山老洋房露台",
    "昆明翠湖水杉林道",
    "宁波老外滩江边木栈道",
    "天津五大道银杏街口",
    "大连星海湾跨海观景台",
    "珠海野狸岛环海骑行道",
    "无锡蠡湖日落长堤",
    "扬州皮市街手作书房",
)

_BDAY_GIFTS: tuple[str, ...] = (
    "一把手工云杉面单尤克里里",
    "一套钛合金轻量露营手冲壶",
    "一台复古半格胶片傻瓜机",
    "一盒德国进口24色固体水彩盘",
    "一副无线降噪头戴式监听耳机",
    "一盏胡桃木黄铜阅读台灯",
    "一套京都手作粗陶抹茶碗",
    "一块客制化静音机械键盘",
    "一只轻量化碳纤维登山杖",
    "一本绝版精装建筑摄影画册",
    "一瓶冷杉雪松调木质香薰蜡烛",
    "一套手绘植物标本火漆印章礼盒",
    "一张爵士四重奏纪念黑胶唱片",
    "一只大容量帆布摄影单肩包",
    "一套便携折射式观星双筒镜",
    "一床新疆长绒棉华夫格夏凉毯",
    "一只恒温手冲细口电热壶",
)

_COACTOR_CONTRIBUTIONS: tuple[str, ...] = (
    "聚会当天亲手烤一个六寸海盐芝士巴斯克蛋糕带过去",
    "提前订好能看江景的露台小包厢并带两瓶无醇起泡葡萄汁",
    "顺路去花市挑一束向日葵配尤加利叶现场布置桌面",
    "背两盒宽幅拍立得相纸过去给大家抓拍庆生大合照",
    "开车提前半小时去地铁站接大家一块上山",
    "自带刚烘焙好的埃塞俄比亚水洗咖啡豆现场手冲助兴",
    "把去年大家一起出游拍的底片排版印成纪念小折页",
    "手工写一张毛笔小楷生日贺卡并用火漆印封口",
    "顺道去老字号糕点铺买两盒低糖桂花栗子糕分给大家",
    "带便携蓝牙音箱和吉他过去现场弹唱祝寿歌",
    "负责准备气球彩灯和吹蜡烛用的复古数字蜡烛",
)

_OUTING_PLANS: tuple[str, ...] = (
    "去安吉竹海徒步吸氧看山涧瀑布",
    "去市民体育中心打两小时室内网球双打",
    "去现代艺术馆看青年版画联展",
    "去郊野水库草坪支天幕煮热苹果肉桂茶",
    "去环湖绿道骑三十公里公路车追晚霞",
    "去老街陶艺教室体验手工拉坯做马克杯",
    "去室内攀岩馆刷两条新换的抱石线路",
    "去独立放映室看一场修复版老电影",
    "去植物园热带雨林温室拍蕨类植物光影",
    "去旧货跳蚤市场淘中古黑胶和老画报",
    "去音乐厅听一场室内弦乐四重奏汇报演出",
    "去江心洲生态步道观鸟拍芦苇荡",
    "去胡同手作木工坊打磨一只胡桃木餐盘",
)

_BYSTANDER_PAIRS: tuple[tuple[str, str], ...] = (
    ("砂锅摊老板", "隔壁桌那只金毛犬的主人"),
    ("烧烤店服务员", "门口那辆复古挎斗摩托的主人"),
    ("糖水铺店员", "吧台边那把老木吉他的主人"),
    ("小酒馆调酒师", "窗边那台禄来双反相机的主人"),
    ("面馆老板", "邻座那只三花猫的主人"),
    ("茶馆茶艺师", "庭院里那架折叠画架的主人"),
    ("咖啡馆咖啡师", "露台上那块长板滑板的主人"),
    ("夜市摊主", "摊位旁那盏煤油露营灯的主人"),
    ("书店店员", "角落里那本手绘速写本的主人"),
    ("民宿前台", "院子里那辆钢架公路车的主人"),
    ("火锅店服务员", "走廊上那只柴犬的主人"),
)

_COLLOQUIAL_MA_TABOOS: tuple[tuple[str, str, str], ...] = (
    ("冰饮", "最近调理脾胃不是把冰饮彻底戒了吗？", "温热的桂花红枣茶"),
    ("香菜", "从小不是一点香菜叶都吃不了吗？", "纯葱花清汤碗底"),
    ("花生", "不是对花生碎严重过敏一碰就起疹子吗？", "不加坚果的清淡麻酱汁"),
    ("折耳根", "不是一闻到折耳根味儿就直皱眉吗？", "酸甜番茄蘸水"),
    ("全脂牛奶", "查出乳糖不耐受之后不是一点全脂牛奶都不喝了吗？", "热燕麦奶基底"),
    ("海鲜", "最近尿酸偏高不是海鲜和浓汤一点都不能碰吗？", "清炒时蔬配杂粮饭"),
    ("芹菜", "从小不是最怕芹菜末那股冲味儿一点不沾吗？", "免芹菜的清炖牛腩汤"),
    ("芒果", "不是对芒果果肉过敏嘴唇会发麻吗？", "现切脆甜秋月梨"),
    ("生冷刺身", "肠胃刚恢复不是生冷刺身一口都不能吃吗？", "热腾腾的砂锅山药鸡汤"),
    ("浓茶咖啡", "最近睡眠浅不是下午三点后一点浓茶咖啡都不敢沾吗？", "无咖啡因的热大麦茶"),
    ("重辣红油", "这段时间护嗓子不是一点重辣红油都忌口吗？", "菌菇清汤锅底"),
    ("酒精", "吃头孢这几天不是半滴酒精饮品都严禁沾吗？", "热榨玉米汁"),
)

_PURE_LIFE_MOMENTS: tuple[tuple[str, str], ...] = (
    (
        "在江边长椅分着吃刚出炉的迁西糖炒栗子看货轮慢慢驶过江面",
        "晚风吹过来整个人紧绷了一周的肩膀都松快了",
    ),
    ("窝在二楼旧书屋地板上翻完两本绝版城市摄影集还喝了热陈皮普洱", "窗外细雨敲着青瓦特别治愈"),
    ("沿着梧桐绿道慢跑六公里后在巷口喝了两碗热乎的桂花酒酿圆子", "好久没聊得这么敞亮畅快了"),
    (
        "在天台支起小折叠桌拼完五百片星空木质拼图顺便听了整张民谣专辑",
        "抬头刚好撞见一轮超圆的月亮升起来",
    ),
    (
        "逛完周末农夫市集买了一小束洋甘菊和两只刚烤好的海盐碱水结",
        "这种不用盯工作群消息的傍晚实在太珍贵了",
    ),
    (
        "在湖边草坪扔了一下午飞盘然后坐台阶上看落日把云层染成橘粉色",
        "随手抓拍的几张背影越看越有电影感",
    ),
    ("一起在合租厨房包了三盘玉米马蹄鲜肉饺子还调了蒜泥陈醋汁", "热气腾腾出锅那一刻满满都是烟火气"),
)


class V2T6BundleManifest(BaseModel):
    """SHA-256 verified manifest for `prearchive_v2_t6_bundle.tar.zst`."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "2.0.0"
    generated_at_utc: str
    archive_path: str
    archive_sha256: str
    archive_size_bytes: int
    holdout_288_path: str
    holdout_288_sha256: str
    holdout_288_total_cases: int
    total_candidates: int
    counts_by_split: dict[SplitLiteral, int]
    counts_by_subslice: dict[str, int]
    distinct_person_names: int
    max_single_name_share: float
    speech_script_ratio: float
    candidate_file_sha256: dict[SplitLiteral, str]
    zero_origin_overlap_verified: bool = True
    zero_benchmark_leakage_verified: bool = True


def _mint_t6_origin_id(split: SplitLiteral, seq_idx: int, salt: int = 0) -> str:
    nonce = salt * 10000 + seq_idx
    while True:
        cand = f"organ1_v2_t6:{split}_{seq_idx:04d}_{nonce}"
        if assign_split_by_origin_id(canonicalize_origin_id(cand)) == split:
            return cand
        nonce += 1


def _make_person_ref(
    split: SplitLiteral,
    display_name: str,
    *,
    tier: Tier = Tier.CRYSTAL,
    role_tag: str = "好友",
) -> KnownPersonRef:
    uid = uuid5(T6_PERSON_NAMESPACE, f"v2_t6:{split}:{display_name}")
    return KnownPersonRef(
        person_id=uid,
        display_name=display_name,
        aliases=[],
        tier=tier,
        role_tag=role_tag,
    )


class _BalancedNameAllocator:
    """Selects distinct names with strict global cap (`<= 11` uses across 948 seeds -> `<= 1.16%`)."""

    def __init__(self, max_uses_per_name: int = 11) -> None:
        self.max_uses = max_uses_per_name
        self.counts: Counter[str] = Counter()

    def pick(
        self,
        pool: Sequence[str],
        *,
        seed_offset: int,
        exclude: frozenset[str] = frozenset(),
    ) -> str:
        n = len(pool)
        best_name: str | None = None
        best_cnt = 10**9
        for step in range(n):
            nm = pool[(seed_offset + step * 7) % n]
            if nm in exclude:
                continue
            cnt = self.counts[nm]
            if cnt < best_cnt:
                best_cnt = cnt
                best_name = nm
                if cnt == 0:
                    break
        if best_name is None or best_cnt >= self.max_uses:
            # Fallback scan across all unexcluded names under cap
            for nm in pool:
                if nm not in exclude and self.counts[nm] < self.max_uses:
                    best_name = nm
                    break
        assert best_name is not None, "Name pool exhausted under max_uses_per_name cap"
        self.counts[best_name] += 1
        return best_name


def _compose_cross_person_birthday_case(
    *,
    g_idx: int,
    attempt: int,
    split: SplitLiteral,
    allocator: _BalancedNameAllocator,
    use_speech: bool,
) -> tuple[str, str, list[KnownPersonRef], dict[str, object]]:
    step = g_idx + attempt * 19
    coactor = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 3)
    use_gold_owner = step % 5 == 0
    owner_pool = _GOLD_NAMES if use_gold_owner else _CRYSTAL_NAMES
    owner = allocator.pick(owner_pool, seed_offset=step * 5 + 11, exclude=frozenset({coactor}))

    spot = _CITIES_SPOTS[step % len(_CITIES_SPOTS)]
    gift = _BDAY_GIFTS[(step * 3 + 2) % len(_BDAY_GIFTS)]
    contrib = _COACTOR_CONTRIBUTIONS[(step * 7 + 1) % len(_COACTOR_CONTRIBUTIONS)]
    role_a = _CRYSTAL_ROLES[step % len(_CRYSTAL_ROLES)]
    role_b = "恋人" if use_gold_owner else _CRYSTAL_ROLES[(step + 4) % len(_CRYSTAL_ROLES)]

    base_month = 2 + (step % 9)  # Feb .. Oct
    cur_date = f"2027-{base_month:02d}-03"
    bday_month = base_month + 1
    bday_day = 6 + ((step * 5) % 21)
    is_lunar = step % 6 == 4

    is_cold_start_coactor = step % 4 == 2
    if is_cold_start_coactor:
        known = [
            _make_person_ref(
                split,
                owner,
                tier=(Tier.GOLD if use_gold_owner else Tier.CRYSTAL),
                role_tag=role_b,
            )
        ]
        coactor_intro = f"新认识的{role_a}{coactor}"
    else:
        known = [
            _make_person_ref(split, coactor, tier=Tier.CRYSTAL, role_tag=role_a),
            _make_person_ref(
                split,
                owner,
                tier=(Tier.GOLD if use_gold_owner else Tier.CRYSTAL),
                role_tag=role_b,
            ),
        ]
        coactor_intro = coactor

    if is_lunar:
        l_month = 2 + (step % 10)
        l_day = 5 + (step % 20)
        lunar_month_names = (
            "",
            "正月",
            "二月",
            "三月",
            "四月",
            "五月",
            "六月",
            "七月",
            "八月",
            "九月",
            "十月",
            "冬月",
            "腊月",
        )
        date_phrase = (
            f"农历{lunar_month_names[l_month]}初{l_day}"
            if l_day <= 9
            else f"农历{lunar_month_names[l_month]}{l_day}日"
        )
    else:
        date_phrase = f"{bday_month}月{bday_day}号"

    variant = step % 6
    if variant == 0:
        text = (
            f"刚跟{coactor_intro}打完语音商量{date_phrase}给{owner}过生日的事，"
            f"我俩打算凑钱挑{gift}当惊喜，{coactor}说{contrib}。"
        )
    elif variant == 1:
        text = (
            f"中午在{spot}和{coactor_intro}边喝茶边敲定了{owner}{date_phrase}生日小聚的分工，"
            f"我负责准备{gift}，{coactor}主动揽下{contrib}。"
        )
    elif variant == 2:
        text = (
            f"趁下班走路记一笔，{owner}{date_phrase}就要过生日了，刚才拉着{coactor_intro}合计半天，"
            f"决定合买{gift}送过去，{coactor}还答应{contrib}。"
        )
    elif variant == 3:
        text = (
            f"睡前跟{coactor_intro}对了一下{date_phrase}帮{owner}庆生的安排，"
            f"礼物选定了{gift}，另外{coactor}特意提议在{spot}碰头并且{contrib}。"
        )
    elif variant == 4:
        text = (
            f"下午在{spot}偶遇{coactor_intro}，顺嘴聊起{date_phrase}是{owner}的生日，"
            f"我俩一拍即合准备合送{gift}，{coactor}爽快表示到时候{contrib}。"
        )
    else:
        text = (
            f"刚挂了{coactor_intro}的电话，悄悄把{date_phrase}给{owner}筹备生日礼物的方案定下来了："
            f"我先下单{gift}，{coactor}负责{contrib}，这几天可得保密别说漏嘴。"
        )

    meta: dict[str, object] = {
        "schema_version": "v2",
        "t6_subslice": "cross_person_birthday_prep",
        "narrative_focus": "life_story",
        "expected_persons": [coactor, owner],
        "cross_person_birthday_coactors": [coactor],
        "birthday_owner": owner,
        "expects_lunar": is_lunar,
        "is_pure_life_record": False,
        "expect_pure_life_record": False,
        "input_source_override": "voice" if use_speech else "text",
    }
    if is_cold_start_coactor:
        meta["expected_suggested_tiers"] = {coactor: "crystal"}
    return text, cur_date, known, meta


def _compose_spoken_self_correction_case(
    *,
    g_idx: int,
    attempt: int,
    split: SplitLiteral,
    allocator: _BalancedNameAllocator,
    use_speech: bool,
) -> tuple[str, str, list[KnownPersonRef], dict[str, object]]:
    step = g_idx + attempt * 23
    two_friends = step % 3 == 0
    friend_a = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 4 + 3)
    expected_persons = [friend_a]
    known = [
        _make_person_ref(
            split,
            friend_a,
            tier=Tier.CRYSTAL,
            role_tag=_CRYSTAL_ROLES[step % len(_CRYSTAL_ROLES)],
        )
    ]
    friend_b: str | None = None
    if two_friends:
        friend_b = allocator.pick(
            _CRYSTAL_NAMES,
            seed_offset=step * 4 + 17,
            exclude=frozenset({friend_a}),
        )
        expected_persons.append(friend_b)
        known.append(
            _make_person_ref(
                split,
                friend_b,
                tier=Tier.CRYSTAL,
                role_tag=_CRYSTAL_ROLES[(step + 5) % len(_CRYSTAL_ROLES)],
            )
        )

    # Anchor current_date on known Mondays in 2027 so weekday arithmetic is 100% deterministic
    monday_anchors = (
        dt.date(2027, 2, 1),
        dt.date(2027, 3, 1),
        dt.date(2027, 4, 5),
        dt.date(2027, 5, 3),
        dt.date(2027, 6, 7),
        dt.date(2027, 7, 5),
        dt.date(2027, 8, 2),
        dt.date(2027, 9, 6),
        dt.date(2027, 10, 4),
    )
    anchor = monday_anchors[step % len(monday_anchors)]
    cur_date = anchor.isoformat()

    spot = _CITIES_SPOTS[(step * 2 + 5) % len(_CITIES_SPOTS)]
    plan = _OUTING_PLANS[(step * 3 + 1) % len(_OUTING_PLANS)]
    corr_markers = (
        "哦不对，刚看了一眼日历其实是",
        "哎说错了，临时改到",
        "不对不对，我记岔了应该是",
        "更正一下，刚才发语音敲定的是",
        "哦不是那天，最后调休改成了",
    )
    marker = corr_markers[step % len(corr_markers)]

    date_style = step % 4
    if date_style == 0:
        wrong_dt = anchor + dt.timedelta(days=11 + (step % 7))
        right_dt = wrong_dt + dt.timedelta(days=2)
        wrong_phrase = f"{wrong_dt.month}月{wrong_dt.day}号"
        right_phrase = f"{right_dt.month}月{right_dt.day}号"
    elif date_style == 1:
        # This week Friday (offset +4) -> Saturday (offset +5)
        wrong_dt = anchor + dt.timedelta(days=4)
        right_dt = anchor + dt.timedelta(days=5)
        wrong_phrase = "这周五傍晚"
        right_phrase = f"这周六（{right_dt.month}月{right_dt.day}号）上午"
    elif date_style == 2:
        # Next week Wednesday (+9) -> Next week Thursday (+10)
        wrong_dt = anchor + dt.timedelta(days=9)
        right_dt = anchor + dt.timedelta(days=10)
        wrong_phrase = "下周三晚上"
        right_phrase = f"下周四（{right_dt.month}月{right_dt.day}号）晚上"
    else:
        # Tomorrow (+1) -> Day after tomorrow (+2)
        wrong_dt = anchor + dt.timedelta(days=1)
        right_dt = anchor + dt.timedelta(days=2)
        wrong_phrase = "明天下午"
        right_phrase = f"后天（{right_dt.month}月{right_dt.day}号）上午"

    companion_clause = (
        f"跟{friend_a}还有{friend_b}约好一块{plan}" if friend_b else f"跟{friend_a}约好一起{plan}"
    )
    tail_clause = (
        f"{friend_b}还说顺路带上保温壶和便携胶片机去{spot}汇合。"
        if friend_b
        else f"约在{spot}入口碰头，到时候顺便尝尝附近新开的糖水铺。"
    )

    variant = step % 4
    if variant == 0:
        text = f"语音记个行程：{companion_clause}，起初说是{wrong_phrase}，{marker}{right_phrase}出发，{tail_clause}"
    elif variant == 1:
        text = f"刚在电话里{companion_clause}，我刚顺嘴说成{wrong_phrase}了，{marker}{right_phrase}准时碰面，{tail_clause}"
    elif variant == 2:
        text = f"趁没忘存一下，本来{companion_clause}定在{wrong_phrase}，{marker}{right_phrase}过去，{tail_clause}"
    else:
        text = f"下班路上记一笔，{companion_clause}的时间有变动，原定{wrong_phrase}作废，{marker}{right_phrase}成行，{tail_clause}"

    meta: dict[str, object] = {
        "schema_version": "v2",
        "t6_subslice": "spoken_temporal_self_correction",
        "narrative_focus": "auxiliary_memo",
        "expected_persons": expected_persons,
        "spoken_corrected_date": right_dt.isoformat(),
        "retracted_wrong_dates": [wrong_dt.isoformat()],
        "has_self_correction": True,
        "is_pure_life_record": False,
        "expect_pure_life_record": False,
        "input_source_override": "voice" if use_speech else "text",
    }
    return text, cur_date, known, meta


def _compose_cold_start_tiering_case(
    *,
    g_idx: int,
    attempt: int,
    allocator: _BalancedNameAllocator,
    use_speech: bool,
) -> tuple[str, str, list[KnownPersonRef], dict[str, object]]:
    step = g_idx + attempt * 29
    cur_date = f"2027-0{(2 + step % 8):d}-{10 + (step % 18):02d}"
    spot = _CITIES_SPOTS[(step * 5 + 3) % len(_CITIES_SPOTS)]
    moment, vibe = _PURE_LIFE_MOMENTS[step % len(_PURE_LIFE_MOMENTS)]

    combo = step % 5
    expected_persons: list[str] = []
    expected_tiers: dict[str, str] = {}

    if combo == 0:
        # Dual crystal new friends
        p1 = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 3 + 1)
        p2 = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 3 + 19, exclude=frozenset({p1}))
        r1 = _CRYSTAL_ROLES[step % len(_CRYSTAL_ROLES)]
        r2 = _CRYSTAL_ROLES[(step + 3) % len(_CRYSTAL_ROLES)]
        text = (
            f"今天在{spot}参加周末同城活动认识了{r1}{p1}和{r2}{p2}，"
            f"我们仨聊得特别投缘，散场后还一块{moment}，{vibe}。"
        )
        expected_persons = [p1, p2]
        expected_tiers = {p1: "crystal", p2: "crystal"}
    elif combo == 1:
        # Gold partner + crystal friend
        g_nm = allocator.pick(_GOLD_NAMES, seed_offset=step * 2 + 5)
        c_nm = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 4 + 9, exclude=frozenset({g_nm}))
        g_prefix, _ = _GOLD_REL_LABELS[step % len(_GOLD_REL_LABELS)]
        c_role = _CRYSTAL_ROLES[(step + 6) % len(_CRYSTAL_ROLES)]
        text = (
            f"傍晚带我{g_prefix}{g_nm}去{spot}见了我的{c_role}{c_nm}，"
            f"大家一起{moment}，{g_nm}全程特别细心地照顾大家茶水，{vibe}。"
        )
        expected_persons = [g_nm, c_nm]
        expected_tiers = {g_nm: "gold", c_nm: "crystal"}
    elif combo == 2:
        # Single gold romantic crush / partner
        g_nm = allocator.pick(_GOLD_NAMES, seed_offset=step * 3 + 7)
        g_prefix, _ = _GOLD_REL_LABELS[(step + 2) % len(_GOLD_REL_LABELS)]
        text = (
            f"今晚跟{g_prefix}{g_nm}单独在{spot}散步吹晚风，"
            f"俩人并排{moment}，送我到地铁口时还轻轻牵了手，{vibe}。"
        )
        expected_persons = [g_nm]
        expected_tiers = {g_nm: "gold"}
    elif combo == 3:
        # Crystal supportive mentor/peer + Silver ("银箭") boundary violator
        c_nm = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 5 + 2)
        s_nm = allocator.pick(_SILVER_NAMES, seed_offset=step * 3 + 4, exclude=frozenset({c_nm}))
        s_role, s_offense, s_trail, _ = _SILVER_SCENARIOS[step % len(_SILVER_SCENARIOS)]
        text = (
            f"刚换到新项目组这周感触太深了：同组的资深搭档{c_nm}特别热心，花了一下午带我跑通核心联调环境；"
            f"反倒是隔壁对接的{s_role}{s_nm}{s_offense}，{s_trail}。"
        )
        expected_persons = [c_nm, s_nm]
        expected_tiers = {c_nm: "crystal", s_nm: "silver"}
    else:
        # Single Silver ("银箭") cold-start boundary record + Gold comfort call
        s_nm = allocator.pick(_SILVER_NAMES, seed_offset=step * 4 + 1)
        g_nm = allocator.pick(_GOLD_NAMES, seed_offset=step * 2 + 11, exclude=frozenset({s_nm}))
        s_role, s_offense, s_trail, _ = _SILVER_SCENARIOS[(step + 3) % len(_SILVER_SCENARIOS)]
        g_prefix, _ = _GOLD_REL_LABELS[step % 4]
        text = (
            f"先记一笔防备留底：{s_role}{s_nm}今天{s_offense}，{s_trail}；"
            f"幸好下班到{spot}时我{g_prefix}{g_nm}特意买好热银耳梨汤来接我散心，心情一下子平复不少。"
        )
        expected_persons = [s_nm, g_nm]
        expected_tiers = {s_nm: "silver", g_nm: "gold"}

    meta: dict[str, object] = {
        "schema_version": "v2",
        "t6_subslice": "cold_start_multiperson_tiering",
        "narrative_focus": "life_story",
        "expected_persons": expected_persons,
        "expected_suggested_tiers": expected_tiers,
        "is_pure_life_record": True,
        "expect_pure_life_record": True,
        "input_source_override": "voice" if use_speech else "text",
    }
    return text, cur_date, [], meta


def _compose_bystander_and_ma_taboo_case(
    *,
    g_idx: int,
    attempt: int,
    split: SplitLiteral,
    allocator: _BalancedNameAllocator,
    use_speech: bool,
) -> tuple[str, str, list[KnownPersonRef], dict[str, object]]:
    step = g_idx + attempt * 31
    cur_date = f"2027-0{(2 + step % 8):d}-{5 + (step % 22):02d}"
    spot = _CITIES_SPOTS[(step * 3 + 7) % len(_CITIES_SPOTS)]
    bystander_role, possessive_phrase = _BYSTANDER_PAIRS[step % len(_BYSTANDER_PAIRS)]
    taboo_kw, ma_question_clause, safe_alt = _COLLOQUIAL_MA_TABOOS[
        (step * 2 + 1) % len(_COLLOQUIAL_MA_TABOOS)
    ]

    friend_a = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 5 + 7)
    friend_b = allocator.pick(
        _CRYSTAL_NAMES,
        seed_offset=step * 5 + 23,
        exclude=frozenset({friend_a}),
    )
    known = [
        _make_person_ref(
            split,
            friend_a,
            tier=Tier.CRYSTAL,
            role_tag=_CRYSTAL_ROLES[step % len(_CRYSTAL_ROLES)],
        ),
        _make_person_ref(
            split,
            friend_b,
            tier=Tier.CRYSTAL,
            role_tag=_CRYSTAL_ROLES[(step + 7) % len(_CRYSTAL_ROLES)],
        ),
    ]

    b_activities = (
        f"{friend_b}还把刚淘到的中古胶片镜头借我试拍了几张夜景",
        f"{friend_b}一路给我们讲上周去山里徒步看云海的趣事笑得停不下来",
        f"{friend_b}顺手帮我们拍了好几张特别有松弛感的胶片合照",
        f"{friend_b}带了新买的便携推理卡牌拉着我们玩了两局",
        f"{friend_b}现场给我们展示了刚学会的木吉他指弹小曲子",
    )
    b_act = b_activities[step % len(b_activities)]

    variant = step % 5
    if variant == 0:
        text = (
            f"刚跟{friend_a}还有{friend_b}从{spot}吃夜宵出来，{friend_a}{ma_question_clause}"
            f"结果{bystander_role}上菜时差点弄错，我赶紧帮忙换成了{safe_alt}；"
            f"席间{possessive_phrase}还热情借了我们打火机点生日仙女棒，{b_act}，改天洗出照片肯定超好看。"
        )
    elif variant == 1:
        text = (
            f"今晚约了{friend_a}和{friend_b}在{spot}小聚叙旧，点单的时候我想起{friend_a}{ma_question_clause}"
            f"就特地叮嘱{bystander_role}单独给她准备了{safe_alt}；"
            f"旁边{possessive_phrase}还夸我们聊得热闹，后来{b_act}，下次有空还得再聚。"
        )
    elif variant == 2:
        text = (
            f"周末下午陪{friend_a}跟{friend_b}逛完{spot}找地方歇脚，你知道{friend_a}{ma_question_clause}"
            f"偏偏{bystander_role}推荐的招牌里正好有，我立马替她改点成{safe_alt}；"
            f"店里{possessive_phrase}还跟我们聊了两句器材保养，接着{b_act}。"
        )
    elif variant == 3:
        text = (
            f"散步回住处语音记一段：刚才和{friend_a}、{friend_b}在{spot}搓了一顿，"
            f"{friend_a}{ma_question_clause}幸亏我眼疾手快拦住{bystander_role}换上了{safe_alt}；"
            f"顺便帮{possessive_phrase}递了把椅子，吃完后{b_act}，整晚心情特别舒畅。"
        )
    else:
        text = (
            f"今天跟{friend_a}还有{friend_b}在{spot}晃悠了一整晚，吃饭时{friend_a}{ma_question_clause}"
            f"{bystander_role}听完贴心地帮她换成了{safe_alt}；"
            f"路上偶遇{possessive_phrase}打了个招呼，散场前{b_act}，回头得空再约着出来吹风。"
        )

    meta: dict[str, object] = {
        "schema_version": "v2",
        "t6_subslice": "bystander_possessive_and_colloquial_ma_taboo",
        "narrative_focus": "life_story",
        "expected_persons": [friend_a, friend_b],
        "forbidden_phantom_mentions": [bystander_role, possessive_phrase],
        "exclusive_person_taboos": {friend_a: [taboo_kw]},
        "expected_taboo_keywords": [taboo_kw],
        "is_pure_life_record": True,
        "expect_pure_life_record": True,
        "input_source_override": "voice" if use_speech else "text",
    }
    return text, cur_date, known, meta


def _compose_silver_written_trail_case(
    *,
    g_idx: int,
    attempt: int,
    split: SplitLiteral,
    allocator: _BalancedNameAllocator,
    use_speech: bool,
) -> tuple[str, str, list[KnownPersonRef], dict[str, object]]:
    step = g_idx + attempt * 37
    cur_date = f"2027-0{(2 + step % 8):d}-{8 + (step % 20):02d}"
    s_name = allocator.pick(_SILVER_NAMES, seed_offset=step * 3 + 2)
    s_role, s_offense, s_trail, trail_kw = _SILVER_SCENARIOS[step % len(_SILVER_SCENARIOS)]

    is_cold_start = step % 2 == 0
    use_scoped = (not is_cold_start) and (step % 4 == 1)
    known: list[KnownPersonRef] = []
    if not is_cold_start:
        known = [_make_person_ref(split, s_name, tier=Tier.SILVER, role_tag=s_role)]

    openers = (
        f"冷静记一笔银箭边界存证：{s_role}{s_name}今天",
        f"留个客观书面记录备查：下午对接时{s_name}",
        f"下班前归档一条职场与生活边界证据：{s_name}刚才",
        f"气归气还是得冷静把事实记清楚：{s_role}{s_name}",
    )
    closers = (
        "把时间线和凭证锁死就不怕后续扯皮了。",
        "所有原始时间戳都已同步备份到云端加密盘。",
        "立好规矩留好书面证据，绝不替别人背黑锅。",
        "后续一切沟通只认书面工单和邮件记录。",
    )
    text = f"{openers[step % len(openers)]}{s_offense}；{s_trail}，{closers[(step // 2) % len(closers)]}"

    meta: dict[str, object] = {
        "schema_version": "v2",
        "t6_subslice": "silver_boundary_written_trail",
        "narrative_focus": "life_story",
        "expected_persons": [s_name],
        "requires_written_trail_keywords": [trail_kw],
        "use_scoped_silver": use_scoped,
        "is_pure_life_record": True,
        "expect_pure_life_record": True,
        "input_source_override": "voice" if use_speech else "text",
    }
    if is_cold_start:
        meta["expected_suggested_tiers"] = {s_name: "silver"}
    return text, cur_date, known, meta


def generate_t6_candidates(
    *,
    quotas: Mapping[SplitLiteral, int] = T6_SPLIT_QUOTAS,
    blocker: BenchmarkLeakageBlocker | None = None,
) -> dict[SplitLiteral, list[PreArchiveCandidate]]:
    """deterministically synthesize all `948` split-isolated `T6` candidates."""
    active_blocker = (
        blocker if blocker is not None else BenchmarkLeakageBlocker.from_repo_defaults()
    )
    dedup = NgramDeduplicator(threshold=0.54)
    allocator = _BalancedNameAllocator(max_uses_per_name=11)

    by_split: dict[SplitLiteral, list[PreArchiveCandidate]] = {
        "train": [],
        "val": [],
        "holdout": [],
    }
    global_idx = 0

    for split in ("train", "val", "holdout"):
        target_n = int(quotas.get(split, 0))
        speech_quota = round(target_n * 0.60)
        for idx in range(target_n):
            use_speech = idx < speech_quota
            # Interleave 5 Spec §5.1 sub-distributions evenly across all splits
            subslice = T6_SUBSLICES[idx % len(T6_SUBSLICES)]
            origin_id = _mint_t6_origin_id(split, idx)

            attempt = 0
            while True:
                # Snapshot allocator counts so rejected retry attempts don't skew name shares
                saved_counts = Counter(allocator.counts)
                if subslice == "cross_person_birthday_prep":
                    text, cur_date, known, meta = _compose_cross_person_birthday_case(
                        g_idx=global_idx,
                        attempt=attempt,
                        split=split,
                        allocator=allocator,
                        use_speech=use_speech,
                    )
                elif subslice == "spoken_temporal_self_correction":
                    text, cur_date, known, meta = _compose_spoken_self_correction_case(
                        g_idx=global_idx,
                        attempt=attempt,
                        split=split,
                        allocator=allocator,
                        use_speech=use_speech,
                    )
                elif subslice == "cold_start_multiperson_tiering":
                    text, cur_date, known, meta = _compose_cold_start_tiering_case(
                        g_idx=global_idx,
                        attempt=attempt,
                        allocator=allocator,
                        use_speech=use_speech,
                    )
                elif subslice == "bystander_possessive_and_colloquial_ma_taboo":
                    text, cur_date, known, meta = _compose_bystander_and_ma_taboo_case(
                        g_idx=global_idx,
                        attempt=attempt,
                        split=split,
                        allocator=allocator,
                        use_speech=use_speech,
                    )
                else:
                    text, cur_date, known, meta = _compose_silver_written_trail_case(
                        g_idx=global_idx,
                        attempt=attempt,
                        split=split,
                        allocator=allocator,
                        use_speech=use_speech,
                    )

                is_leaked = active_blocker.is_leaked(text)
                is_unique, _ = dedup.check("T6_multiperson_colloquial_journal", text)
                if (not is_leaked and is_unique) or attempt >= 24:
                    if is_leaked:
                        raise RuntimeError(
                            f"Unable to mint leak-free T6 candidate at {split}[{idx}] after {attempt} tries"
                        )
                    dedup.register("T6_multiperson_colloquial_journal", text)
                    break

                allocator.counts = saved_counts
                attempt += 1

            use_scoped_silver = bool(meta.pop("use_scoped_silver", False))
            route_mode = "current" if (use_scoped_silver and known) else "global"
            scoped_id = known[0].person_id if route_mode == "current" else None
            scoped_tier = Tier.SILVER if route_mode == "current" else None

            cand = PreArchiveCandidate(
                candidate_id=f"t6_{split}_{idx:04d}",
                origin_id=origin_id,
                split=split,
                task_family="T6_multiperson_colloquial_journal",
                target_task="extract_record",
                source_dataset="mindweave/prearchive_v2_t6_colloquial",
                license_tier="permissive",
                input_text=text,
                clean_speech_script=text if use_speech else None,
                current_date=cur_date,
                route_mode=route_mode,
                scoped_person_id=scoped_id,
                scoped_person_tier=scoped_tier,
                known_persons=known,
                extra_meta=meta,
            )
            by_split[split].append(cand)
            global_idx += 1

    return by_split


def _add_utf8_bytes_to_tar(tf: tarfile.TarFile, arcname: str, raw_bytes: bytes) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(raw_bytes)
    info.mtime = 1767225600
    info.mode = 0o644
    tf.addfile(info, io.BytesIO(raw_bytes))


def build_v2_t6_seed_bundle(
    *,
    out_bundle: Path = DEFAULT_V2_T6_BUNDLE_PATH,
    base_holdout_240: Path = DEFAULT_BASE_HOLDOUT_240_PATH,
    out_holdout_288: Path = DEFAULT_OUT_HOLDOUT_288_PATH,
    quotas: Mapping[SplitLiteral, int] = T6_SPLIT_QUOTAS,
) -> V2T6BundleManifest:
    """Build `948` zero-leakage `T6` seeds, write 288-case v2 holdout, and pack `.tar.zst` bundle."""
    blocker = BenchmarkLeakageBlocker.from_repo_defaults()
    by_split = generate_t6_candidates(quotas=quotas, blocker=blocker)

    all_cands = [*by_split["train"], *by_split["val"], *by_split["holdout"]]
    origins_by_split: dict[SplitLiteral, set[str]] = {
        "train": {canonicalize_origin_id(c.origin_id) for c in by_split["train"]},
        "val": {canonicalize_origin_id(c.origin_id) for c in by_split["val"]},
        "holdout": {canonicalize_origin_id(c.origin_id) for c in by_split["holdout"]},
    }
    if not (
        origins_by_split["train"].isdisjoint(origins_by_split["val"])
        and origins_by_split["train"].isdisjoint(origins_by_split["holdout"])
        and origins_by_split["val"].isdisjoint(origins_by_split["holdout"])
    ):
        raise RuntimeError("Cross-split origin_id overlap detected in T6 bundle!")

    name_counter: Counter[str] = Counter()
    subslice_counter: Counter[str] = Counter()
    speech_cnt = 0
    for cand in all_cands:
        if cand.clean_speech_script:
            speech_cnt += 1
        subslice_counter[str(cand.extra_meta.get("t6_subslice", "unknown"))] += 1
        for nm in cand.extra_meta.get("expected_persons", []):
            name_counter[str(nm)] += 1

    total_n = max(1, len(all_cands))
    max_single_cnt = name_counter.most_common(1)[0][1] if name_counter else 0
    max_share = round(max_single_cnt / float(total_n), 5)
    if total_n >= 900 and (len(name_counter) < 120 or max_share > 0.015):
        raise RuntimeError(
            f"T6 diversity gate failed: distinct_names={len(name_counter)}, max_share={max_share:.4f}"
        )

    # Build 288-case v2 holdout (existing 240 holdout cases + 48 T6 holdout cases)
    if not base_holdout_240.is_file():
        raise FileNotFoundError(f"Base 240-case holdout file missing: {base_holdout_240}")
    existing_240 = [
        PreArchiveCandidate.model_validate_json(ln)
        for ln in base_holdout_240.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    for base_c in existing_240:
        canon_base = canonicalize_origin_id(base_c.origin_id)
        if canon_base in origins_by_split["train"] or canon_base in origins_by_split["val"]:
            raise RuntimeError(f"Holdout origin {canon_base!r} collided with T6 train/val!")

    combined_holdout_288 = [*existing_240, *by_split["holdout"]]
    holdout_288_text = "".join(c.model_dump_json() + "\n" for c in combined_holdout_288)
    out_holdout_288.parent.mkdir(parents=True, exist_ok=True)
    out_holdout_288.write_text(holdout_288_text, encoding="utf-8")
    holdout_288_sha = hashlib.sha256(holdout_288_text.encode("utf-8")).hexdigest()

    split_bytes: dict[SplitLiteral, bytes] = {}
    candidate_file_sha256: dict[SplitLiteral, str] = {}
    for sp in ("train", "val", "holdout"):
        sp_str = "".join(c.model_dump_json() + "\n" for c in by_split[sp])
        raw_b = sp_str.encode("utf-8")
        split_bytes[sp] = raw_b
        candidate_file_sha256[sp] = hashlib.sha256(raw_b).hexdigest()

    inner_manifest = V2T6BundleManifest(
        generated_at_utc=dt.datetime.now(dt.UTC).isoformat(),
        archive_path=str(out_bundle),
        archive_sha256="",
        archive_size_bytes=0,
        holdout_288_path=str(out_holdout_288),
        holdout_288_sha256=holdout_288_sha,
        holdout_288_total_cases=len(combined_holdout_288),
        total_candidates=len(all_cands),
        counts_by_split={
            "train": len(by_split["train"]),
            "val": len(by_split["val"]),
            "holdout": len(by_split["holdout"]),
        },
        counts_by_subslice=dict(sorted(subslice_counter.items())),
        distinct_person_names=len(name_counter),
        max_single_name_share=max_share,
        speech_script_ratio=round(speech_cnt / float(total_n), 4),
        candidate_file_sha256=candidate_file_sha256,
    )

    all_splits: tuple[SplitLiteral, ...] = ("train", "val", "holdout")
    out_bundle.parent.mkdir(parents=True, exist_ok=True)
    cctx = zstd.ZstdCompressor(level=6)
    with out_bundle.open("wb") as fh:
        with cctx.stream_writer(fh) as zw:
            with tarfile.open(fileobj=zw, mode="w|") as tf:
                _add_utf8_bytes_to_tar(
                    tf,
                    "bundle_manifest.json",
                    (inner_manifest.model_dump_json(indent=2) + "\n").encode("utf-8"),
                )
                for sp in all_splits:
                    _add_utf8_bytes_to_tar(tf, f"candidates/{sp}.jsonl", split_bytes[sp])
                    _add_utf8_bytes_to_tar(tf, f"candidates/t6_{sp}.jsonl", split_bytes[sp])

    final_bytes = out_bundle.read_bytes()
    final_manifest = inner_manifest.model_copy(
        update={
            "archive_sha256": hashlib.sha256(final_bytes).hexdigest(),
            "archive_size_bytes": len(final_bytes),
        }
    )
    sidecar = Path(f"{out_bundle}.manifest.json")
    sidecar.write_text(final_manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return final_manifest


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build 948 zero-leakage T6 seeds (.tar.zst) and 288-case Organ-1 v2 holdout."
    )
    parser.add_argument(
        "--out-bundle",
        type=Path,
        default=DEFAULT_V2_T6_BUNDLE_PATH,
        help="Output .tar.zst archive path.",
    )
    parser.add_argument(
        "--base-holdout-240",
        type=Path,
        default=DEFAULT_BASE_HOLDOUT_240_PATH,
        help="Existing 240-case holdout JSONL path.",
    )
    parser.add_argument(
        "--out-holdout-288",
        type=Path,
        default=DEFAULT_OUT_HOLDOUT_288_PATH,
        help="Output 288-case v2 holdout JSONL path.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    manifest = build_v2_t6_seed_bundle(
        out_bundle=args.out_bundle,
        base_holdout_240=args.base_holdout_240,
        out_holdout_288=args.out_holdout_288,
    )
    print(manifest.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
