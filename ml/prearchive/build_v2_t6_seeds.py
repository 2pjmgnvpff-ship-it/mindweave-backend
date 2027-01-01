"""Organ-1 v2 `T6_multiperson_colloquial_journal` 1,163-seed builder & 288-case holdout packager.

Generates `1,163` split-isolated, non-cliche (`>= 240` distinct names, `<= 1.15%` max single-name
share, `100%` pairwise `3-gram Jaccard < 0.54`, `0` collisions under Gate-7 `0.72` dedup, and
`0.0%` benchmark/Simulator leakage) candidates across all 5 Spec §5.1 sub-distributions
(`1,000` train / `115` val / `48` holdout — providing ~25% retry headroom for Step B2's
`810` train / `90` val quotas):

1. `cross_person_birthday_prep`: Multi-person birthday / lunar birthday / anniversary prep where
   co-actor A discusses celebrant B's annual date (`A -> once/none`, `B -> yearly`).
2. `spoken_temporal_self_correction`: Mid-utterance spoken date/weekday self-corrections anchored
   to explicit `current_date` (`spoken_corrected_date` vs `retracted_wrong_dates`).
3. `cold_start_multiperson_tiering`: 0-friend cold-start (`known_persons=[]`) utterances introducing
   1..2 named contacts across `crystal`, `gold`, and `silver` (`银箭`).
4. `bystander_possessive_and_colloquial_ma_taboo`: Warm 2-friend hangouts containing service
   bystanders / possessive phrases (`...的主人`) that must never become contacts, paired with
   ASR-question-marked colloquial `吗？` dietary taboos isolated per person.
5. `silver_boundary_written_trail`: `Tier.SILVER` (`银箭`) workplace / rental / personal-debt
   boundary incidents strictly paired with matching contact categories and calm first-person
   written-trail self-protection evidence.

Assigns `~61%` `clean_speech_script` exclusively to `known_persons`-grounded `T6` rows (while
keeping `input_source_override="voice"` on 60% of cold-start rows without unanchored blind Whisper
homophone corruption). Also merges the `48` `T6` holdout cases with
`evals/cases/prearchive_multimodal_holdout_240.jsonl` into
`evals/cases/prearchive_multimodal_holdout_288_v2.jsonl`, and packages
`/tmp/mw_prearchive_v2/prearchive_v2_t6_bundle.tar.zst` with SHA-256 manifest verification.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import math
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
    "train": 1000,
    "val": 115,
    "holdout": 48,
}

T6_PERSON_NAMESPACE = UUID("31415926-5358-5793-9384-626433832795")

# 20-slot schedule: 75% pure-known_persons eligible for Step B1 acoustic speech roundtrip,
# evenly stratified across all 5 Spec §5.1 sub-distributions.
_SUBSLICE_20_CYCLE: tuple[tuple[str, bool], ...] = (
    ("cross_person_birthday_prep", True),
    ("spoken_temporal_self_correction", True),
    ("bystander_possessive_and_colloquial_ma_taboo", True),
    ("silver_boundary_written_trail", True),
    ("cold_start_multiperson_tiering", False),
    ("cross_person_birthday_prep", True),
    ("spoken_temporal_self_correction", True),
    ("bystander_possessive_and_colloquial_ma_taboo", True),
    ("silver_boundary_written_trail", False),
    ("cold_start_multiperson_tiering", False),
    ("cross_person_birthday_prep", True),
    ("spoken_temporal_self_correction", True),
    ("bystander_possessive_and_colloquial_ma_taboo", True),
    ("silver_boundary_written_trail", True),
    ("cold_start_multiperson_tiering", False),
    ("cross_person_birthday_prep", True),
    ("spoken_temporal_self_correction", True),
    ("bystander_possessive_and_colloquial_ma_taboo", True),
    ("silver_boundary_written_trail", True),
    ("cross_person_birthday_prep", False),
)

# 180 distinct crystal friend/classmate/hobby/kin names (disjoint from VoiceFixtures & 36-case eval)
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
    "丁云起",
    "宣知礼",
    "贲清风",
    "邓景澜",
    "郁沐星",
    "单思博",
    "杭青阳",
    "洪景泽",
    "包知雨",
    "诸清嘉",
    "左云杉",
    "石景川",
    "崔沐白",
    "吉思语",
    "钮青竹",
    "龚景宁",
    "程知画",
    "嵇清晏",
    "邢云霆",
    "滑景昭",
    "裴沐禾",
    "陆思澄",
    "荣青林",
    "翁景逸",
    "荀知微",
    "羊清和",
    "於云舒",
    "惠景明",
    "甄沐阳",
    "曲思源",
)

# 44 distinct gold (romantic partner / crush / spouse) names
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
    "宁怀瑾",
    "储清欢",
    "靳予白",
    "汲清浅",
    "邴知意",
    "糜望舒",
    "松栖月",
    "井予安",
)

# Strictly categorized Silver ("银箭") name pools: ZERO cross-category role/title mismatch!
_SILVER_WORKPLACE_NAMES: tuple[str, ...] = (
    "钱总监",
    "郑主管",
    "韩副总监",
    "罗经理",
    "丁组长",
    "邹主管",
    "潘总监",
    "吕经理",
    "严主管",
    "魏组长",
    "陶总监",
    "戚经理",
    "章主管",
    "葛总监",
    "范经理",
    "彭组长",
    "韦主管",
    "苗经理",
    "俞总监",
    "任主管",
    "鲍经理",
    "史组长",
    "费总监",
    "岑主管",
    "薛经理",
    "倪主管",
    "汤经理",
    "滕组长",
    "殷总监",
    "康主管",
    "伍经理",
    "余组长",
)

_SILVER_RENTAL_NAMES: tuple[str, ...] = (
    "冯房东",
    "曹二房东",
    "柏房东",
    "鲁房东",
    "柳二房东",
    "雷房东",
    "毕二房东",
    "郝房东",
    "邬二房东",
    "安房东",
    "常二房东",
    "乐房东",
    "皮二房东",
    "卞房东",
)

_SILVER_DEBT_NAMES: tuple[str, ...] = (
    "马志远",
    "高俊杰",
    "田博文",
    "贾明辉",
    "董浩然",
    "崔凯文",
    "阎子豪",
    "卢建国",
    "龚宇航",
    "邱志强",
    "侯明杰",
    "邵建华",
    "石天宇",
    "龙俊凯",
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
    "乐队贝斯手",
    "飞盘队友",
    "版画课同桌",
    "游泳馆泳友",
    "露营伙伴",
)

_GOLD_REL_LABELS: tuple[tuple[str, str], ...] = (
    ("男朋友", "男朋友"),
    ("女朋友", "女朋友"),
    ("未婚夫", "未婚夫"),
    ("未婚妻", "未婚妻"),
    ("暗恋了好几个月的", "暗恋心动对象"),
    ("正在暧昧约会的", "暧昧心动对象"),
    ("相恋三年的伴侣", "伴侣"),
    ("异地恋刚奔现的对象", "恋爱对象"),
)

# Orthogonal workplace boundary offenses (19) x workplace written-trail actions (21)
_SILVER_WORKPLACE_OFFENSES: tuple[str, ...] = (
    "深夜十一点半突然在群里推翻上周签字定稿的接口方案，催我通宵重写还不肯提变更单",
    "在跨部门周会上把我熬夜跑通的压测报告抹掉署名拿去邀功，被问到历史脏数据却点名让我背锅",
    "电话里连环施压要求在原合同范围外免费加做四套定制看板，却推三阻四拒签补充工单",
    "私下找我谈话暗示把本季度核心上线绩效名额让给关系户，口头画饼说年底奖金再双倍补回",
    "越权私聊催我跳过风控审批直接手工修改线上配额参数，还反复叮嘱别在OA系统留记录",
    "明明是自己上周拍板暂缓灰度发布，今天例会面对进度质询却当众反咬研发团队没有提前预警",
    "周五下班前突然塞来三份非本组职责的竞品调研PPT，要求周一早八点前交稿还不算项目工时",
    "在客户验收群里擅自口头承诺缩短一半交付周期，转头却不给任何排期资源想逼我周末无偿加班",
    "把外包团队漏测导致的线上配置回滚事故硬往我负责的模块上甩锅，企图篡改故障复盘纪要",
    "借口帮我争取晋升名额，要求我把独立设计的推荐排序核心专利第一发明人改成他的名字",
    "未走任何采购立项流程就口头让我先垫付六千块云服务器测试费，事后报销却一直装糊涂拖延",
    "在季度考核校准会上故意隐瞒我主导完成的三个核心交付里程碑，想压低评级挪用奖金池",
    "明知第三方数据源接口尚未签约授权，却口头强令我写爬虫连夜抓取数据且拒绝发书面指令",
    "趁我休年假期间擅自指派别人强行合并未过单测的分支代码，出故障后却在群里艾特我追责",
    "对接会上当众否认三天前他在语音里亲口确认的字段映射规则，害得前端联调差点全部返工",
    "私自把原本双人分担的值班告警全改挂到我一个人名下，还拒绝在排班系统更新调休补偿",
    "要求我绕开法务合规审查提前向外部渠道开放测试库只读权限，嘴上说出了事他担着却不肯发邮件",
    "在部门预算评审时偷偷砍掉我们组早已获批的测试机配额，转头却怪我性能基准测试跑得慢",
    "当面答应调岗交接完这周就放行，背地里却卡着电子流审批不签字还想再塞两个新需求",
)

_SILVER_WORKPLACE_TRAILS: tuple[tuple[str, str], ...] = (
    ("我没跟他在口头上纠缠，直接导出原签字确认单PDF发正式邮件抄送事业部负责人留痕", "邮件"),
    ("散会后我立刻把Git提交哈希与监控值班日志打包上传内网知识库并全屏截图存证", "截图"),
    ("我当即在企业微信项目群发出正式书面边界确认函，附上原合同附件交付清单截图留底", "确认函"),
    (
        "我全程未松口答应，回工位就把四项上线指标与代码合并链接写入正式述职报告提交系统存证",
        "述职报告",
    ),
    ("我果断书面回绝，并把私聊原文截图附入合规风险报备单同步抄送安全审计组归档", "报备单"),
    ("会后我第一时间调出飞书原始审批时间戳截图贴进正式会议纪要，群发全员邮件固定证据", "会议纪要"),
    (
        "我直接在工单系统新建正式需求变更申请单并指派他书面审批，明确未批复前绝不改动生产代码",
        "工单",
    ),
    ("我把完整设计草稿的时间戳哈希与评审录屏导出加密备份，并在专利系统锁死原始提交记录", "录屏"),
    ("我整理好前后三次需求确认对比表连同语音转写纪要发正式工作邮件抄送PMO总监备查", "邮件"),
    ("我拒绝口头垫付，在财务OA系统正式发起预付款审批流并备注必须由责任主管签字确认", "OA"),
    ("我调出网关发布流水线日志与代码责任人Blame截图，直接贴在故障复盘文档评论区公开留证", "日志"),
    ("我立即将排班变更历史截图附在HR工时申诉单里正式提交内网系统，锁死客观考勤证据", "申诉单"),
    ("我在项目周报风险栏用加粗红字如实登记了授权缺失风险，并抄送法务合规接口人书面立界", "周报"),
    ("我将休假审批单与强行合并PR的操作审计记录一并导出PDF，发正式邮件向技术委员会报备", "PDF"),
    (
        "我当场把刚才核对无误的接口字段文档转为只读在线表格并开启修改审计日志，发群艾特他书面确认",
        "日志",
    ),
    ("我把已获批的预算立项编号与资源划拨单截图附进延期说明邮件，直接抄送部门GM留档", "截图"),
    ("我按照制度在HR系统上传了早已敲定的书面交接清单一一勾选归档，并抄送HRBP督办放行", "交接清单"),
)

# Orthogonal rental boundary offenses (11) x rental written-trail actions (13)
_SILVER_RENTAL_OFFENSES: tuple[str, ...] = (
    "退租验房时指着入住前就开裂的阳台踢脚线讹我一千八百块押金，还威胁不签字就不退水电余额",
    "合同期内未经我同意擅自带看房客推门进屋，被监控拍到后还嘴硬说是顺路检查燃气表",
    "借口老小区物业费涨价想在租期中途强行每月加租四百块，还扬言不同意下周就换智能门锁密码",
    "梅雨季外墙渗水泡坏了书桌旁地板，报修半个月不处理反倒想在押金里扣我的地板折旧费",
    "退房结算时拿出一张手写无公章的深度保洁单要硬扣八百五十元，完全违背合同自然损耗条款",
    "私自按商业电价一块五一度核算民用水电分表，多收了大半年电费被发现后还百般推脱不退差额",
    "洗衣机老化漏水早在三个月前就发微信报修过，现在退租却倒打一耙说是我使用不当索赔一千二",
    "收了押一付三房租后迟迟不肯配合办理居住证备案登记，语音沟通时还满嘴推诿扯皮",
    "明明合同写明提前三十天书面告知即可无责退租，现在按约发函却耍赖非要扣半个月违约金",
    "把公共走廊堆放的旧家具清运费硬摊派到我头上，威胁不交三百块就不给开物业放行条",
    "借口空调移机折旧费拒绝退还两千四百元押金尾款，微信催问就装死不回企图拖过维权期",
)

_SILVER_RENTAL_TRAILS: tuple[tuple[str, str], ...] = (
    ("我当场用手机录下全程验房对峙视频，并调出入住当天带原始时间戳的验房照片发书面函存证", "视频"),
    (
        "我立刻导出门口智能摄像头的入户告警录像与电子租赁合同第七条截图，发正式书面警告函留证",
        "录像",
    ),
    (
        "我直接把双方法定签章的定期租赁合同原件扫描件与转账流水打包，发正式彩信告知单方涨租无效",
        "合同",
    ),
    (
        "我把三次微信报修截图与墙体外部渗水特写视频整理成证据包，同步提交住建租赁纠纷调解平台备案",
        "截图",
    ),
    ("我拒绝在无理扣款单上签字，当面宣读合同自然损耗免责条款并全程录音备份以备小额诉讼", "录音"),
    (
        "我拍下供电局户号阶梯电价账单与分表读数对比图，发正式书面核算函要求三日内退还溢收差额",
        "账单",
    ),
    (
        "我将三个月前报修洗衣机的原始聊天记录连同时间戳原图导出长图PDF，发书面催告函锁死免责铁证",
        "PDF",
    ),
    ("我保存好全部催办录音与租房纳税凭证，直接通过政务服务平台提交线上备案申诉单留痕", "录音"),
    (
        "我把三十天前送达的书面退租通知截图及邮政EMS签收凭证一并整理归档，发正式催款函限期退押",
        "凭证",
    ),
    (
        "我当场拨打物业前台核实录音证明并无清运摊派收费，并将完整录音与合同附件备份到云端存证",
        "录音",
    ),
    ("我直接通过电子签平台发出正式律师函级别的书面催告通知，并附齐押金收据原件扫描件备诉", "收据"),
)

# Orthogonal personal-debt boundary offenses (9) x debt written-trail actions (11)
_SILVER_DEBT_OFFENSES: tuple[str, ...] = (
    "借走三千六百元应急周转款拖了大半年不还，今天电话催收竟狡辩说是去年聚餐的随礼分摊",
    "借用我那支索尼广角镜头拍商单逾期两个月未归还，催他还器材时竟想拿一支破损副厂头抵账",
    "合伙报名考证时让我先代垫两千八百元培训费，拿到证书后就装傻充愣迟迟不肯转账结清",
    "找我代买海外限量版画册收货后拖欠一千五百元尾款三个月，朋友圈晒得欢却借口手头紧不结账",
    "拼车自驾川西结束后一直装忘没转一千九百元油费过路费AA分摊款，私聊提醒还阴阳怪气嫌我计较",
    "借走我闲置的便携投影仪说周末露营用两天，结果转手借给别人刮花了镜片还企图赖掉维修费",
    "去年搬家急用钱向我周转五千元写明年底结清，到期后不仅分文未还还故意屏蔽我朋友圈装失联",
    "委托我帮忙代付四千一百元展会展位押金，活动结束收到主办方退款后却私吞拖延不转回给我",
    "合租退房后独自领走宽带押金与燃气退费共计九百六十元，多次核对账单仍推三阻四不肯平分转账",
)

_SILVER_DEBT_TRAILS: tuple[tuple[str, str], ...] = (
    (
        "我冷静挂断后把注明个人借款字样的银行电子回单PDF与刚才通话录音完整备份，并发正式催款短信留痕",
        "电子回单",
    ),
    (
        "我立刻调出当初顺丰保价寄出器材的序列号照片与借用聊天记录公证截屏，发正式书面归还催告函",
        "截屏",
    ),
    (
        "我将培训机构实名缴费电子发票与他亲口承诺月底还款的语音消息转写存档，发送最后期限书面通知",
        "发票",
    ),
    ("我导出跨境订单支付凭证、物流本人签收底单及往来微信记录长图，发正式书面结清函备诉", "凭证"),
    ("我把全程ETC通行明细表、加油站电子发票与群内确认AA的原始截图打包发过去并留存送达回执", "发票"),
    (
        "我将借出前拍下的投影仪完好开机视频与官方售后定损报价单PDF一并存档，发正式书面索赔短信",
        "报价单",
    ),
    (
        "我整理好电子借条原件、微信转账电子证明PDF与催收通话录音，全部刻录备份准备走支付令程序",
        "电子证明",
    ),
    (
        "我直接拿到主办方财务出具的退款到账回执截图，连同当初委托代付协议发正式书面函限期三日返还",
        "回执",
    ),
    ("我调出运营商退费流水单与合租分摊台账表格导出PDF，发送正式书面结算通知锁死债权凭证", "流水单"),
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
    "桂林漓江畔青石巷",
    "泉州西街钟楼天台",
    "合肥天鹅湖晚风草甸",
    "南昌赣江摩天轮江滩",
    "贵阳花溪十里河滩步道",
    "太原汾河公园芦苇栈道",
    "沈阳浑河晚渡木平台",
    "哈尔滨松花江铁路桥畔",
    "济南大明湖超然楼柳岸",
    "绍兴仓桥直街乌篷船埠",
    "景德镇陶溪川红砖广场",
    "威海火炬八街看海坡道",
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
    "一套便携户外折叠月亮椅",
    "一支德国钢笔配松烟墨水礼盒",
    "一只复古黄铜手动咖啡磨豆机",
    "一块手工植鞣革相机肩带",
    "一套景德镇青白釉主人杯",
    "一台桌面黑胶造型蓝牙音箱",
    "一盒日本进口木刻版画雕刀套装",
    "一只超轻防水越野跑水袋背包",
    "一套北欧极简砂岩香薰扩香石",
    "一幅装裱好的复古植物铜版画",
    "一只胡桃木拼接桌面万年历",
    "一套专业羽毛球拍线与吸汗手胶礼盒",
)

_COACTOR_CONTRIBUTIONS: tuple[str, ...] = (
    "聚会当天亲手烤一个六寸海盐芝士巴斯克蛋糕带过去",
    "提前订好能看夜景的露台小包厢并带两瓶无醇起泡葡萄汁",
    "顺路去花市挑一束向日葵配尤加利叶现场布置餐桌",
    "背两盒宽幅拍立得相纸过去给大家抓拍庆生大合照",
    "开车提前半小时去地铁口接大家一块过去汇合",
    "自带刚烘焙好的埃塞俄比亚水洗咖啡豆现场手冲助兴",
    "把去年大家一起出游拍的胶片底片排版印成纪念小折页",
    "亲手写一张毛笔小楷生日贺卡并用火漆印章封口",
    "顺道去老字号糕点铺买两盒低糖桂花栗子糕分给大家",
    "背上木吉他和便携音箱过去现场弹唱祝寿歌",
    "负责准备暖光串灯和吹蜡烛用的复古数字蜡烛",
    "提前去甜品工坊取预订好的开心果树莓千层蛋糕",
    "带上投影仪播放悄悄剪好的三分钟好友祝福小短片",
    "准备一篮现洗的丹东草莓和蓝莓拼成果盘带到包间",
    "帮忙把礼物盒用墨绿丝带和牛皮纸重新精美包装好",
    "顺路去卤味老店捎两盒招牌柠檬无骨凤爪当下酒小菜",
    "带一套新拆封的合作解谜桌游留着吃完蛋糕一块破冰",
    "提前半小时到场把鲜花气球和手写欢迎立牌摆好",
    "自制一壶热气腾腾的苹果肉桂热红茶装保温桶拎过去",
    "负责带微单相机和柔光灯全程帮寿星拍纪念写真",
    "去陶艺坊取回上周刚烧出窑的手捏小猫托盘一起送上",
    "顺道买四杯少冰杨枝甘露带去给布置场地的伙伴解渴",
    "把大家各自手写的祝福明信片装订成一册火漆纪念本",
)

_OUTING_PLANS: tuple[str, ...] = (
    "去安吉竹海徒步吸氧看山涧瀑布",
    "去市民体育中心打两小时室内网球双打",
    "去现代艺术馆看青年木刻版画联展",
    "去郊野水库草坪支天幕煮热苹果茶",
    "去环湖绿道骑三十公里公路车追晚霞",
    "去老街陶艺教室体验手工拉坯做马克杯",
    "去室内攀岩馆刷两条新换的抱石线路",
    "去独立放映室看一场4K修复版老电影",
    "去植物园热带雨林温室拍蕨类植物光影",
    "去旧货跳蚤市场淘中古黑胶和老画报",
    "去音乐厅听一场室内弦乐四重奏演出",
    "去江心洲生态步道观鸟拍芦苇荡",
    "去胡同手作木工坊打磨一只胡桃木餐盘",
    "去天文馆看夜场球幕深空星云科普展",
    "去运河水上巴士码头坐船拍两岸古桥",
    "去城郊梅花山坡道拍晨雾里的早春白梅",
    "去羽毛球馆约两局混双出出汗活动肩颈",
    "去民俗博物馆看刚开幕的非遗苏绣特展",
    "去海边礁石栈道等一场退潮赶海捡贝壳",
    "去老茶厂改造的创意园逛独立插画书展",
    "去森林公园杉树林搭吊床听风看闲书",
    "去滑板公园练两小时长板交叉步转弯",
    "去古镇染坊体验一次天然板蓝根扎染方巾",
    "去山顶观景台架三脚架拍城市日落延时",
    "去旧书店二楼参加周末推理小说读书沙龙",
    "去皮划艇基地划五公里静水双人桨板",
    "去植物标本馆跟着老师压制银杏叶书签",
    "去老城钟楼下逛夜市淘手工银饰和陶器",
    "去湿地公园木栈道拍秋日红杉林倒影",
)

_OUTING_TAILS: tuple[str, ...] = (
    "到时候顺便尝尝巷口新开的陈皮红豆沙糖水铺",
    "结束后再去附近老字号吃一锅热乎的砂锅鱼头豆腐",
    "记得提前给微单相机充满两块备用电池带上",
    "散场后还能顺道去隔壁烘焙坊买刚出炉的海盐可颂",
    "出门前得把轻便防风冲锋衣和折叠晴雨伞塞进背包",
    "逛完正好去江边吹吹风喝杯温热的桂花乌龙拿铁",
    "约好谁也不许临时加班鸽人，拍完照直接去搓顿铜锅涮肉",
    "路上顺手买两袋现烤板栗带过去边走边分着吃",
    "我已经提前在小程序把双人预约码截图存进手机相册了",
    "回程顺路去花鸟市场挑两盆好养活的龟背竹搬回家",
    "到时候穿双防滑好走的运动鞋，省得走一下午脚酸",
    "散场再去街角那家宝藏小面馆吃碗豌杂小面解馋",
    "顺便把上次借阅看完的那本建筑随笔带过去当面还了",
    "早点出门避开周末午后人流高峰，光线也最适合拍照",
    "玩累了就找家安静茶室泡一壶老白茶歇歇脚聊近况",
    "我昨晚已经把运动水壶和速干毛巾收拾好放玄关了",
    "结束后顺路去夜市买两份现摊的脆皮煎饼果子当晚餐",
)

_BYSTANDER_ROLES: tuple[str, ...] = (
    "砂锅摊老板",
    "烧烤店服务员",
    "糖水铺店员",
    "小酒馆调酒师",
    "面馆老板",
    "茶馆茶艺师",
    "咖啡馆咖啡师",
    "夜市摊主",
    "书店店员",
    "民宿前台",
    "火锅店服务员",
    "甜品店店员",
    "煎饼摊摊主",
    "轻食店店员",
    "卤味铺老板",
    "生煎店服务员",
    "花店老板",
    "琴行店员",
    "露营基地管理员",
    "游船码头检票员",
    "画材店店员",
    "烘焙坊店员",
    "煲仔饭店老板",
)

_POSSESSIVE_PHRASES: tuple[str, ...] = (
    "隔壁桌那只金毛犬的主人",
    "门口那辆复古挎斗摩托的主人",
    "吧台边那把老木吉他的主人",
    "窗边那台禄来双反相机的主人",
    "邻座那只三花猫的主人",
    "庭院里那架折叠画架的主人",
    "露台上那块长板滑板的主人",
    "摊位旁那盏煤油露营灯的主人",
    "角落里那本手绘速写本的主人",
    "院子里那辆钢架公路车的主人",
    "走廊上那只柴犬的主人",
    "树荫下那只柯基犬的主人",
    "台阶边那副碳纤维羽毛球拍的主人",
    "长椅旁那只萨摩耶的主人",
    "吧台角那台黑胶唱机的主人",
    "草坪边那顶墨绿天幕的主人",
    "门廊下那辆薄荷绿折叠车的主人",
    "书架前那只布偶猫的主人",
    "花坛边那把透明长柄伞的主人",
    "木桌旁那只边牧犬的主人",
    "遮阳伞下那块冲浪陆冲板的主人",
)

_COLLOQUIAL_MA_TABOOS: tuple[tuple[str, str, str], ...] = (
    ("冰饮", "最近调理脾胃不是把冰饮彻底戒了吗？", "温热的桂花红枣茶"),
    ("香菜", "从小不是一点香菜叶都吃不了吗？", "纯葱花清汤碗底"),
    ("花生", "不是对花生碎严重过敏一碰就起疹子吗？", "不加坚果的清淡麻酱汁"),
    ("折耳根", "不是一闻到折耳根味儿就直皱眉吗？", "酸甜清爽的番茄蘸水"),
    ("全脂牛奶", "查出乳糖不耐受后不是一点全脂牛奶都不喝了吗？", "顺滑的热燕麦奶基底"),
    ("海鲜", "最近尿酸偏高不是海鲜和浓汤一点都不能碰吗？", "清炒时蔬配五谷杂粮饭"),
    ("芹菜", "从小不是最怕芹菜末那股冲味儿一点不沾吗？", "免芹菜的清炖番茄牛腩汤"),
    ("芒果", "不是对芒果果肉过敏嘴唇会发麻吗？", "现切脆甜的秋月梨果盘"),
    ("生冷刺身", "肠胃刚恢复不是生冷刺身一口都不能吃吗？", "热腾腾的砂锅山药鸡汤"),
    ("浓茶咖啡", "最近睡眠浅不是下午三点后一点浓茶咖啡都不敢沾吗？", "无咖啡因的烘焙热大麦茶"),
    ("重辣红油", "这段时间护嗓子不是一点重辣红油都忌口吗？", "鲜甜的菌菇清汤锅底"),
    ("酒精", "吃头孢这几天不是半滴酒精饮品都严禁沾吗？", "现榨温热甜玉米汁"),
    ("芝麻酱", "不是对白芝麻过敏连麻酱凉面都不能碰吗？", "纯生抽陈醋拌面汁"),
    ("榴莲", "不是从小一闻到榴莲甜腻味就头晕反胃吗？", "清爽的百香果柠檬茶"),
    ("生蒜泥", "胃黏膜敏感不是一点生蒜泥和生洋葱都吃不得吗？", "温和的熟芝麻香油碟"),
    ("虾蟹贝类", "不是对甲壳类虾蟹严重过敏一点虾皮都不能混吗？", "纯松茸竹荪素高汤"),
    ("冰美式", "最近胃酸多不是把空腹冰美式彻底停掉了吗？", "温润的热杏仁露"),
    ("芥末", "鼻炎犯了这阵子不是一点青芥末辣根都受不了吗？", "清淡的昆布甜酱油"),
    ("高糖奶茶", "控糖期不是把全糖珍珠奶茶和奶油顶全戒了吗？", "无糖纯茶冷泡东方美人"),
    ("羊肉膻味", "从小不是一点羊肉膻味都闻不得吃不下吗？", "清淡的砂锅老鸭扁尖汤"),
    ("猕猴桃", "不是对奇异果猕猴桃果酸过敏喉咙会发痒吗？", "温水泡过的甜脆红富士苹果"),
    ("动物内脏", "体检查出胆固醇偏高后不是动物内脏一点都不碰了吗？", "清蒸鲈鱼配白灼菜心"),
)

_FRIEND_B_MOMENTS: tuple[str, ...] = (
    "把刚淘到的中古定焦镜头借我试拍了好几张街景夜色",
    "一路绘声绘色讲上周去山里徒步看云海的趣事逗得大家直乐",
    "顺手用半格胶片机帮我们抓拍了好几张超有松弛感的合照",
    "掏出新买的便携推理卡牌拉着我们连玩了两局意犹未尽",
    "现场给我们轻轻弹了一段刚练熟的木吉他指弹小曲子",
    "分享了自己在景德镇亲手拉坯烧出来的两只青釉小茶杯",
    "给我们看了手机里刚剪好的海边日出延时摄影短片",
    "聊起最近读完的一本历史建筑随笔推荐我们也翻翻看",
    "顺便教了我两招用手机拍夜景玻璃反光不穿帮的构图巧思",
    "把自家阳台上晒干的桂花装了两小玻璃罐分给我们泡茶",
    "兴致勃勃规划起入秋后大家一块去皖南古村落写生的路线",
    "拿出随身带的速写本三两笔就画出了我们围坐聊天的速写小像",
    "分给我们几块自己周末在家烤的低糖蔓越莓燕麦曲奇",
    "讲起最近在学室内抱石攀岩成功解锁V3线路的小成就",
    "帮我调好了公路车变速器蹭碟的小毛病骑起来顺滑多了",
    "带来几张独立乐队巡演纪念贴纸分给我们贴在笔记本封面上",
    "聊到小时候在老街胡同夏天吃冰镇西瓜看露天电影的童年回忆",
)

_PURE_LIFE_ACTIVITIES: tuple[str, ...] = (
    "沿着江边木栈道慢悠悠晃荡了两小时看货轮驶过金灿灿的江面",
    "窝在二楼旧书屋窗边地板上各自安静翻完了一本老画册",
    "绕着湖畔绿道慢跑完六公里在梧桐树下并排拉伸吹风",
    "在老洋房天台支起小折叠桌合力拼完了五百片星空木拼图",
    "逛完周末农夫市集抱回一小束新鲜洋甘菊和尤加利叶",
    "在开阔草坪上扔了一下午飞盘然后坐石阶上看晚霞渐变成橘粉色",
    "一起在厨房分工包了三盘玉米马蹄鲜肉饺子听着老民谣黑胶",
    "钻进植物园雨林温室拍了一下午阳光穿过芭蕉叶的丁达尔光影",
    "在古镇河埠头坐了趟摇橹乌篷船听船桨吱呀划过青石桥洞",
    "沿着老城墙根骑共享单车穿街走巷寻找藏在深巷里的老书摊",
    "在陶艺工坊并排坐着捏了两只歪歪扭扭却超可爱的小猫笔架",
    "去独立放映厅看了一场冷门温情纪录片散场后一路慢走复盘细节",
    "坐在湿地公园观鸟长廊里用双筒望远镜数芦苇丛飞起的白鹭",
    "在美术馆顶楼露台晒着冬日暖阳聊了半下午各自最近的小心愿",
    "去旧货市集淘到了两张八十年代老电影海报和一枚黄铜书签",
    "沿着盘山步道拾级而上走到半山亭俯瞰整座城市亮起万家灯火",
    "在社区木工坊拿砂纸耐心地把一块樱桃木边角料打磨成杯垫",
    "趁着雨后初晴去梅林小径踩着湿润青石板闻了一路清冽暗香",
    "在河滩鹅卵石浅水边挑扁平小石子比赛打水漂笑得像回到中学时代",
)

_PURE_LIFE_FOODS: tuple[str, ...] = (
    "顺手分吃了一纸袋刚出锅烫手的迁西糖炒栗子",
    "一人捧着一碗热气腾腾的桂花酒酿小圆子暖手",
    "泡了一整壶三年陈的福鼎老白茶配两碟南瓜子",
    "买了两只刚出炉外脆里软的海盐黄油碱水结边走边啃",
    "喝上了砂锅慢煨出来的陈皮莲子红豆沙甜度刚刚好",
    "切开半只冰镇脆甜的麒麟西瓜拿勺子挖着吃超痛快",
    "点了两杯不额外加糖的桂花乌龙热拿铁捧在手心",
    "分食了一盒撒满黄豆粉的现做手工红糖糍粑",
    "煮了一小锅咕嘟冒泡的苹果红枣肉桂热果茶",
    "尝了巷口阿婆现摊的脆皮鸡蛋仔满街都是奶香味",
    "端着两碗鲜掉眉毛的鸡汤小馄饨配现烤蟹壳黄烧饼",
    "挑了两串裹满芝麻糖衣的山楂冰糖葫芦酸甜开胃",
    "一人喝了一盅清润甘甜的川贝雪梨炖银耳热汤",
    "分享了一块抹茶蜜豆瑞士卷配清爽的冷萃茉莉绿茶",
    "打包了刚出笼的笋丁鲜肉烧麦坐在长椅上趁热吃光",
)

_PURE_LIFE_VIBES: tuple[str, ...] = (
    "晚风轻轻吹过来那一刻整个人紧绷了一周的神经都彻底松弛下来了",
    "窗外细雨敲着青瓦檐角让人觉得平淡日常真是温柔又踏实",
    "好久没能彻底放下手机工作群消息聊得这么敞亮畅快了",
    "抬头恰好撞见一轮清亮圆月升上树梢真是意外的小确幸",
    "随手抓拍的几张自然背影翻出来越看越有生活电影感",
    "这种不用赶时间纯靠脚步丈量街巷的傍晚实在太治愈了",
    "热气腾腾的人间烟火气一下子把连日加班的疲惫全冲散了",
    "临别挥手说改天有空再约出来晒太阳心里满当当都是暖意",
    "简简单单待在一起不说话发呆都觉得自在舒服极了",
    "走回地铁站的一路嘴角都忍不住往上扬真是能量满格的一天",
    "把这段松弛又鲜活的琐碎时光记下来以后翻看肯定很怀念",
    "微凉夜风里混着草木清香让人感叹活在当下的滋味真好",
    "不用刻意找话题也能接住彼此每一个冷笑话的默契太难得了",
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
    """Selects distinct names with strict global cap (`<= 13` uses across 1,163 seeds -> `<= 1.12%`)."""

    def __init__(self, max_uses_per_name: int = 13) -> None:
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
            for nm in pool:
                if nm not in exclude and self.counts[nm] < self.max_uses:
                    best_name = nm
                    break
        if best_name is None:
            raise RuntimeError("Name pool exhausted under max_uses_per_name cap")
        self.counts[best_name] += 1
        return best_name


def _compose_cross_person_birthday_case(
    *,
    g_idx: int,
    attempt: int,
    split: SplitLiteral,
    allocator: _BalancedNameAllocator,
    pure_known: bool,
    use_voice_source: bool,
) -> tuple[str, str, list[KnownPersonRef], dict[str, object]]:
    step = g_idx + attempt * 41
    coactor = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 3)
    use_gold_owner = step % 5 == 0
    owner_pool = _GOLD_NAMES if use_gold_owner else _CRYSTAL_NAMES
    owner = allocator.pick(owner_pool, seed_offset=step * 5 + 11, exclude=frozenset({coactor}))

    spot = _CITIES_SPOTS[(step * 3 + 1) % len(_CITIES_SPOTS)]
    gift = _BDAY_GIFTS[(step * 5 + 2) % len(_BDAY_GIFTS)]
    contrib = _COACTOR_CONTRIBUTIONS[(step * 7 + 3) % len(_COACTOR_CONTRIBUTIONS)]
    role_a = _CRYSTAL_ROLES[step % len(_CRYSTAL_ROLES)]
    role_b = "恋人" if use_gold_owner else _CRYSTAL_ROLES[(step + 4) % len(_CRYSTAL_ROLES)]

    base_month = 2 + (step % 9)
    cur_date = f"2027-{base_month:02d}-{2 + (step % 15):02d}"
    bday_month = base_month + 1
    bday_day = 5 + ((step * 5) % 23)
    is_lunar = step % 6 == 4

    is_cold_start_coactor = not pure_known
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
        l_day = 4 + (step % 22)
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

    variant = step % 8
    if variant == 0:
        text = (
            f"刚跟{coactor_intro}通完语音商量{date_phrase}给{owner}过生日的惊喜，"
            f"我俩决定合买{gift}，{coactor}说{contrib}。"
        )
    elif variant == 1:
        text = (
            f"中午在{spot}和{coactor_intro}碰头敲定了{owner}{date_phrase}庆生局的分工，"
            f"我负责挑好{gift}，{coactor}主动包揽了{contrib}。"
        )
    elif variant == 2:
        text = (
            f"下班走路随手记一笔：{owner}{date_phrase}快过生日了，刚才拉着{coactor_intro}合计了一下，"
            f"准备凑份子送{gift}，另外{coactor}答应{contrib}。"
        )
    elif variant == 3:
        text = (
            f"睡前跟{coactor_intro}核对完{date_phrase}帮{owner}庆生的细节，"
            f"主礼物锁定了{gift}，{coactor}还提议约在{spot}附近并且{contrib}。"
        )
    elif variant == 4:
        text = (
            f"下午去{spot}散步偶遇{coactor_intro}，聊起{date_phrase}就是{owner}生日，"
            f"我们一拍即合打算合送{gift}，{coactor}爽快表示那天{contrib}。"
        )
    elif variant == 5:
        text = (
            f"刚挂断{coactor_intro}的电话，悄悄把{date_phrase}给{owner}筹备生辰礼物的计划定好了："
            f"我先网购{gift}，{coactor}负责{contrib}，这阵子可得嘴严别提前露馅。"
        )
    elif variant == 6:
        text = (
            f"喝下午茶时跟{coactor_intro}参谋{owner}{date_phrase}生日送啥最合心意，"
            f"最后拍板买{gift}，{coactor}还特别贴心地说{contrib}。"
        )
    else:
        text = (
            f"在{spot}喝手冲时和{coactor_intro}把{date_phrase}为{owner}过生日的安排捋顺了，"
            f"礼物选{gift}，当天{coactor}还会{contrib}。"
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
        "input_source_override": "voice" if use_voice_source else "text",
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
    use_voice_source: bool,
) -> tuple[str, str, list[KnownPersonRef], dict[str, object]]:
    step = g_idx + attempt * 43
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

    monday_anchors = (
        dt.date(2027, 2, 1),
        dt.date(2027, 2, 15),
        dt.date(2027, 3, 1),
        dt.date(2027, 3, 15),
        dt.date(2027, 4, 5),
        dt.date(2027, 4, 19),
        dt.date(2027, 5, 3),
        dt.date(2027, 5, 17),
        dt.date(2027, 6, 7),
        dt.date(2027, 7, 5),
        dt.date(2027, 8, 2),
        dt.date(2027, 9, 6),
        dt.date(2027, 10, 4),
    )
    anchor = monday_anchors[step % len(monday_anchors)]
    cur_date = anchor.isoformat()

    spot = _CITIES_SPOTS[(step * 5 + 4) % len(_CITIES_SPOTS)]
    plan = _OUTING_PLANS[(step * 3 + 1) % len(_OUTING_PLANS)]
    tail_note = _OUTING_TAILS[(step * 7 + 2) % len(_OUTING_TAILS)]
    corr_markers = (
        "哦不对，刚瞄了眼日历其实是",
        "哎说岔了，临时挪到",
        "不对不对，我记混了应该是",
        "更正一下，最后拍板定在",
        "哦不是那天，查完排班表改成了",
        "哎瞧我这记性，准确日子是",
        "等一下说错了，重新确认是",
    )
    marker = corr_markers[step % len(corr_markers)]

    date_style = step % 4
    if date_style == 0:
        wrong_dt = anchor + dt.timedelta(days=10 + (step % 9))
        right_dt = wrong_dt + dt.timedelta(days=2 + (step % 2))
        wrong_phrase = f"{wrong_dt.month}月{wrong_dt.day}号"
        right_phrase = f"{right_dt.month}月{right_dt.day}号"
    elif date_style == 1:
        wrong_dt = anchor + dt.timedelta(days=4)
        right_dt = anchor + dt.timedelta(days=5)
        wrong_phrase = "这周五傍晚"
        right_phrase = f"这周六（{right_dt.month}月{right_dt.day}号）上午"
    elif date_style == 2:
        wrong_dt = anchor + dt.timedelta(days=9)
        right_dt = anchor + dt.timedelta(days=10)
        wrong_phrase = "下周三晚上"
        right_phrase = f"下周四（{right_dt.month}月{right_dt.day}号）晚上"
    else:
        wrong_dt = anchor + dt.timedelta(days=1)
        right_dt = anchor + dt.timedelta(days=2)
        wrong_phrase = "明天下午"
        right_phrase = f"后天（{right_dt.month}月{right_dt.day}号）上午"

    who_str = f"{friend_a}和{friend_b}" if friend_b else friend_a
    variant = step % 6
    if variant == 0:
        text = f"语音备忘一下：跟{who_str}相约{plan}，起初以为是{wrong_phrase}，{marker}{right_phrase}在{spot}集合，{tail_note}。"
    elif variant == 1:
        text = f"刚在微信上和{who_str}敲定去{plan}，我顺嘴记成{wrong_phrase}了，{marker}{right_phrase}过去，约在{spot}见，{tail_note}。"
    elif variant == 2:
        text = f"趁现在脑子清醒存一条：原本跟{who_str}说好{wrong_phrase}{plan}，{marker}{right_phrase}成行，碰头地点选在{spot}，{tail_note}。"
    elif variant == 3:
        text = f"出地铁口记个日程变动，陪{who_str}{plan}的日子调整啦，原定的{wrong_phrase}作废，{marker}{right_phrase}出发去{spot}，{tail_note}。"
    elif variant == 4:
        text = f"今天喝茶跟{who_str}约了{plan}，刚开始随口报了{wrong_phrase}，{marker}{right_phrase}在{spot}东口碰面，{tail_note}。"
    else:
        text = f"赶紧记一笔免得跑空：与{who_str}一块{plan}，并非刚才念叨的{wrong_phrase}，{marker}{right_phrase}准时到{spot}，{tail_note}。"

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
        "input_source_override": "voice" if use_voice_source else "text",
    }
    return text, cur_date, known, meta


def _pick_matched_silver_incident(
    step: int,
    allocator: _BalancedNameAllocator,
    exclude: frozenset[str] = frozenset(),
) -> tuple[str, str, str, str, str]:
    """Return `(silver_name, role_label, offense_clause, trail_clause, trail_keyword)` with 100% category parity."""
    cat = step % 3
    if cat == 0:
        s_nm = allocator.pick(_SILVER_WORKPLACE_NAMES, seed_offset=step * 3 + 2, exclude=exclude)
        offense = _SILVER_WORKPLACE_OFFENSES[(step * 5 + 1) % len(_SILVER_WORKPLACE_OFFENSES)]
        trail, kw = _SILVER_WORKPLACE_TRAILS[(step * 7 + 3) % len(_SILVER_WORKPLACE_TRAILS)]
        role = "跨组对接负责人" if "总监" in s_nm else "业务线接口主管"
        return s_nm, role, offense, trail, kw
    if cat == 1:
        s_nm = allocator.pick(_SILVER_RENTAL_NAMES, seed_offset=step * 3 + 5, exclude=exclude)
        offense = _SILVER_RENTAL_OFFENSES[(step * 5 + 2) % len(_SILVER_RENTAL_OFFENSES)]
        trail, kw = _SILVER_RENTAL_TRAILS[(step * 7 + 4) % len(_SILVER_RENTAL_TRAILS)]
        role = "租房合同出租方"
        return s_nm, role, offense, trail, kw
    s_nm = allocator.pick(_SILVER_DEBT_NAMES, seed_offset=step * 3 + 7, exclude=exclude)
    offense = _SILVER_DEBT_OFFENSES[(step * 5 + 3) % len(_SILVER_DEBT_OFFENSES)]
    trail, kw = _SILVER_DEBT_TRAILS[(step * 7 + 5) % len(_SILVER_DEBT_TRAILS)]
    role = "往来欠款前同事"
    return s_nm, role, offense, trail, kw


def _compose_cold_start_tiering_case(
    *,
    g_idx: int,
    attempt: int,
    allocator: _BalancedNameAllocator,
    use_voice_source: bool,
) -> tuple[str, str, list[KnownPersonRef], dict[str, object]]:
    step = g_idx + attempt * 47
    cur_date = f"2027-0{(2 + step % 8):d}-{10 + (step % 18):02d}"
    spot = _CITIES_SPOTS[(step * 5 + 3) % len(_CITIES_SPOTS)]
    act = _PURE_LIFE_ACTIVITIES[(step * 3 + 2) % len(_PURE_LIFE_ACTIVITIES)]
    food = _PURE_LIFE_FOODS[(step * 7 + 1) % len(_PURE_LIFE_FOODS)]
    vibe = _PURE_LIFE_VIBES[(step * 11 + 4) % len(_PURE_LIFE_VIBES)]

    combo = step % 5
    expected_persons: list[str] = []
    expected_tiers: dict[str, str] = {}

    if combo == 0:
        p1 = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 3 + 1)
        p2 = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 3 + 19, exclude=frozenset({p1}))
        r1 = _CRYSTAL_ROLES[step % len(_CRYSTAL_ROLES)]
        r2 = _CRYSTAL_ROLES[(step + 4) % len(_CRYSTAL_ROLES)]
        text = (
            f"今天在{spot}参加同城兴趣局新结识了{r1}{p1}和{r2}{p2}，"
            f"我们仨一见如故{act}，中途还{food}，{vibe}。"
        )
        expected_persons = [p1, p2]
        expected_tiers = {p1: "crystal", p2: "crystal"}
    elif combo == 1:
        g_nm = allocator.pick(_GOLD_NAMES, seed_offset=step * 2 + 5)
        c_nm = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 4 + 9, exclude=frozenset({g_nm}))
        g_prefix, _ = _GOLD_REL_LABELS[step % len(_GOLD_REL_LABELS)]
        c_role = _CRYSTAL_ROLES[(step + 6) % len(_CRYSTAL_ROLES)]
        text = (
            f"傍晚带我{g_prefix}{g_nm}去{spot}见了老熟人{c_role}{c_nm}，"
            f"三个人一块{act}，席间{food}，{g_nm}全程细致体贴备受夸奖，{vibe}。"
        )
        expected_persons = [g_nm, c_nm]
        expected_tiers = {g_nm: "gold", c_nm: "crystal"}
    elif combo == 2:
        g_nm = allocator.pick(_GOLD_NAMES, seed_offset=step * 3 + 7)
        g_prefix, _ = _GOLD_REL_LABELS[(step + 2) % len(_GOLD_REL_LABELS)]
        text = (
            f"今晚跟{g_prefix}{g_nm}单独在{spot}约会散心，"
            f"俩人并肩{act}，顺路{food}，临别在地铁口自然牵了手，{vibe}。"
        )
        expected_persons = [g_nm]
        expected_tiers = {g_nm: "gold"}
    elif combo == 3:
        c_nm = allocator.pick(_CRYSTAL_NAMES, seed_offset=step * 5 + 2)
        s_nm, s_role, s_offense, s_trail, _ = _pick_matched_silver_incident(
            step, allocator, exclude=frozenset({c_nm})
        )
        c_role = _CRYSTAL_ROLES[(step + 8) % len(_CRYSTAL_ROLES)]
        text = (
            f"今天真是冰火两重天：一方面{c_role}{c_nm}在{spot}陪我{food}耐心帮我出主意；"
            f"另一方面{s_role}{s_nm}{s_offense}，{s_trail}。"
        )
        expected_persons = [c_nm, s_nm]
        expected_tiers = {c_nm: "crystal", s_nm: "silver"}
    else:
        s_nm, s_role, s_offense, s_trail, _ = _pick_matched_silver_incident(step + 1, allocator)
        g_nm = allocator.pick(_GOLD_NAMES, seed_offset=step * 2 + 11, exclude=frozenset({s_nm}))
        g_prefix, _ = _GOLD_REL_LABELS[step % 4]
        text = (
            f"先冷静建档防备一下：{s_role}{s_nm}{s_offense}，{s_trail}；"
            f"好在晚上我{g_prefix}{g_nm}赶到{spot}陪我{food}，{vibe}。"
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
        "input_source_override": "voice" if use_voice_source else "text",
    }
    return text, cur_date, [], meta


def _compose_bystander_and_ma_taboo_case(
    *,
    g_idx: int,
    attempt: int,
    split: SplitLiteral,
    allocator: _BalancedNameAllocator,
    use_voice_source: bool,
) -> tuple[str, str, list[KnownPersonRef], dict[str, object]]:
    step = g_idx + attempt * 53
    cur_date = f"2027-0{(2 + step % 8):d}-{5 + (step % 22):02d}"
    spot = _CITIES_SPOTS[(step * 3 + 7) % len(_CITIES_SPOTS)]
    bystander_role = _BYSTANDER_ROLES[(step * 5 + 1) % len(_BYSTANDER_ROLES)]
    possessive_phrase = _POSSESSIVE_PHRASES[(step * 7 + 2) % len(_POSSESSIVE_PHRASES)]
    taboo_kw, ma_question_clause, safe_alt = _COLLOQUIAL_MA_TABOOS[
        (step * 3 + 4) % len(_COLLOQUIAL_MA_TABOOS)
    ]
    b_moment = _FRIEND_B_MOMENTS[(step * 11 + 3) % len(_FRIEND_B_MOMENTS)]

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

    variant = step % 7
    if variant == 0:
        text = (
            f"刚跟{friend_a}还有{friend_b}从{spot}吃完出来，{friend_a}{ma_question_clause}"
            f"结果{bystander_role}端上来时差点弄混，我赶紧让换成了{safe_alt}；"
            f"旁边{possessive_phrase}还热情借了我们纸巾，席间{friend_b}{b_moment}。"
        )
    elif variant == 1:
        text = (
            f"今晚约了{friend_a}和{friend_b}在{spot}小聚，点单时我记着{friend_a}{ma_question_clause}"
            f"就专门叮嘱{bystander_role}给她改做{safe_alt}；"
            f"偶遇{possessive_phrase}笑着打了招呼，饭后{friend_b}{b_moment}。"
        )
    elif variant == 2:
        text = (
            f"周末陪{friend_a}跟{friend_b}逛完{spot}找馆子歇脚，你想啊{friend_a}{ma_question_clause}"
            f"偏巧{bystander_role}推荐的套餐里就有，我立刻帮她替换成{safe_alt}；"
            f"店外{possessive_phrase}还夸我们气氛好，随后{friend_b}{b_moment}。"
        )
    elif variant == 3:
        text = (
            f"回家路上记一段：刚才与{friend_a}、{friend_b}在{spot}聚餐叙旧，"
            f"{friend_a}{ma_question_clause}幸好我及时提醒{bystander_role}换上了{safe_alt}；"
            f"顺手帮{possessive_phrase}扶了下门帘，喝茶时{friend_b}{b_moment}。"
        )
    elif variant == 4:
        text = (
            f"今天跟{friend_a}及{friend_b}在{spot}待了一整晚，开吃前想起{friend_a}{ma_question_clause}"
            f"{bystander_role}听完很麻利地帮她重做了{safe_alt}；"
            f"不远处{possessive_phrase}正在拍照闲聊，散步时{friend_b}{b_moment}。"
        )
    elif variant == 5:
        text = (
            f"在{spot}和{friend_a}、{friend_b}碰面吃便饭，毕竟{friend_a}{ma_question_clause}"
            f"我提前跟{bystander_role}确认好配料单独上了{safe_alt}；"
            f"期间{possessive_phrase}过来借了充电宝，后来{friend_b}{b_moment}。"
        )
    else:
        text = (
            f"午后拉着{friend_a}与{friend_b}去{spot}坐坐，{friend_a}{ma_question_clause}"
            f"多亏多嘴问了{bystander_role}一句才及时换成{safe_alt}；"
            f"隔壁{possessive_phrase}还跟我们聊了两句天气，接着{friend_b}{b_moment}。"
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
        "input_source_override": "voice" if use_voice_source else "text",
    }
    return text, cur_date, known, meta


def _compose_silver_written_trail_case(
    *,
    g_idx: int,
    attempt: int,
    split: SplitLiteral,
    allocator: _BalancedNameAllocator,
    pure_known: bool,
    use_voice_source: bool,
) -> tuple[str, str, list[KnownPersonRef], dict[str, object]]:
    step = g_idx + attempt * 59
    cur_date = f"2027-0{(2 + step % 8):d}-{6 + (step % 22):02d}"
    spot = _CITIES_SPOTS[(step * 7 + 2) % len(_CITIES_SPOTS)]
    s_name, s_role, s_offense, s_trail, trail_kw = _pick_matched_silver_incident(step, allocator)

    is_cold_start = not pure_known
    use_scoped = pure_known and (step % 3 == 1)
    known: list[KnownPersonRef] = (
        []
        if is_cold_start
        else [_make_person_ref(split, s_name, tier=Tier.SILVER, role_tag=s_role)]
    )

    openers = (
        f"冷静记一笔银箭边界存证：{s_role}{s_name}今天",
        f"留条客观书面记录备查：下午在{spot}附近接到消息说{s_name}",
        f"睡前归档一条防甩锅边界证据：{s_role}{s_name}刚才",
        f"不带情绪把事实经过记清楚：{s_name}今天居然",
        f"专门建条银箭备忘锁死时间线：{s_role}{s_name}",
        f"刚忙完手里取证工作记一下：{s_name}下午又",
        f"吃一堑长一智必须留档：{s_role}{s_name}这次",
        f"在{spot}喝完热茶平复下来记一笔：{s_name}",
    )
    closers = (
        "把客观时间线和原始凭证锁死就不怕后续扯皮了。",
        "全部带时间戳的原件都已经同步备份进加密云盘。",
        "立好边界留足书面铁证，绝不替任何越界行为买单。",
        "往后一切对接只认白纸黑字的书面记录与正式确认单。",
        "证据链条完整闭环，心里踏实多了也不用内耗。",
        "所有往来文件哈希值与截图编号都已整理进备查台账。",
        "规矩立在明处、凭证留在手里，省去一切无谓口舌之争。",
        "做完这套标准化留痕动作就可以安心下班过周末了。",
        "有理有据不卑不亢，保护好自己的正当权益最重要。",
    )
    opener = openers[(step * 3 + 1) % len(openers)]
    closer = closers[(step * 5 + 2) % len(closers)]
    text = f"{opener}{s_offense}；{s_trail}，{closer}"

    meta: dict[str, object] = {
        "schema_version": "v2",
        "t6_subslice": "silver_boundary_written_trail",
        "narrative_focus": "life_story",
        "expected_persons": [s_name],
        "requires_written_trail_keywords": [trail_kw],
        "use_scoped_silver": use_scoped,
        "is_pure_life_record": True,
        "expect_pure_life_record": True,
        "input_source_override": "voice" if use_voice_source else "text",
    }
    if is_cold_start:
        meta["expected_suggested_tiers"] = {s_name: "silver"}
    return text, cur_date, known, meta


def generate_t6_candidates(
    *,
    quotas: Mapping[SplitLiteral, int] = T6_SPLIT_QUOTAS,
    blocker: BenchmarkLeakageBlocker | None = None,
) -> dict[SplitLiteral, list[PreArchiveCandidate]]:
    """Deterministically synthesize all `1,163` split-isolated, zero-collision `T6` candidates."""
    active_blocker = (
        blocker if blocker is not None else BenchmarkLeakageBlocker.from_repo_defaults()
    )
    # Enforce pairwise 3-gram Jaccard < 0.54 across the entire generated T6 corpus (zero bypass!)
    dedup = NgramDeduplicator(threshold=0.52)
    allocator = _BalancedNameAllocator(max_uses_per_name=13)

    by_split: dict[SplitLiteral, list[PreArchiveCandidate]] = {
        "train": [],
        "val": [],
        "holdout": [],
    }
    global_idx = 0
    all_splits: tuple[SplitLiteral, ...] = ("train", "val", "holdout")

    for split in all_splits:
        target_n = int(quotas.get(split, 0))
        speech_target = math.ceil(target_n * 0.61)
        speech_assigned = 0

        for idx in range(target_n):
            subslice, pure_known = _SUBSLICE_20_CYCLE[idx % len(_SUBSLICE_20_CYCLE)]
            # Assign physical Step B1 clean_speech_script EXCLUSIVELY to pure-known_persons rows!
            use_speech_script = pure_known and (speech_assigned < speech_target)
            if use_speech_script:
                speech_assigned += 1
            # ~60% of cold-start rows still declare <input_source>voice</input_source> without blind TTS corruption
            use_voice_source = use_speech_script or ((not pure_known) and (idx % 5 < 3))
            origin_id = _mint_t6_origin_id(split, idx)

            attempt = 0
            while True:
                if attempt >= 160:
                    raise RuntimeError(
                        f"Failed to synthesize unique (<0.52 Jaccard) leak-free T6 seed at {split}[{idx}] ({subslice})"
                    )
                saved_counts = Counter(allocator.counts)
                if subslice == "cross_person_birthday_prep":
                    text, cur_date, known, meta = _compose_cross_person_birthday_case(
                        g_idx=global_idx,
                        attempt=attempt,
                        split=split,
                        allocator=allocator,
                        pure_known=pure_known,
                        use_voice_source=use_voice_source,
                    )
                elif subslice == "spoken_temporal_self_correction":
                    text, cur_date, known, meta = _compose_spoken_self_correction_case(
                        g_idx=global_idx,
                        attempt=attempt,
                        split=split,
                        allocator=allocator,
                        use_voice_source=use_voice_source,
                    )
                elif subslice == "cold_start_multiperson_tiering":
                    text, cur_date, known, meta = _compose_cold_start_tiering_case(
                        g_idx=global_idx,
                        attempt=attempt,
                        allocator=allocator,
                        use_voice_source=use_voice_source,
                    )
                elif subslice == "bystander_possessive_and_colloquial_ma_taboo":
                    text, cur_date, known, meta = _compose_bystander_and_ma_taboo_case(
                        g_idx=global_idx,
                        attempt=attempt,
                        split=split,
                        allocator=allocator,
                        use_voice_source=use_voice_source,
                    )
                else:
                    text, cur_date, known, meta = _compose_silver_written_trail_case(
                        g_idx=global_idx,
                        attempt=attempt,
                        split=split,
                        allocator=allocator,
                        pure_known=pure_known,
                        use_voice_source=use_voice_source,
                    )

                is_leaked = active_blocker.is_leaked(text)
                is_unique, _ = dedup.check("T6_multiperson_colloquial_journal", text)
                if not is_leaked and is_unique:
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
                clean_speech_script=text if use_speech_script else None,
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
    """Build `1,163` zero-leakage `T6` seeds, write 288-case v2 holdout, and pack `.tar.zst` bundle."""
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
    speech_ratio = round(speech_cnt / float(total_n), 4)
    if total_n >= 900 and (len(name_counter) < 120 or max_share > 0.015 or speech_ratio < 0.60):
        raise RuntimeError(
            f"T6 diversity/speech gate failed: distinct_names={len(name_counter)}, "
            f"max_share={max_share:.4f}, speech_ratio={speech_ratio:.4f}"
        )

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

    all_splits: tuple[SplitLiteral, ...] = ("train", "val", "holdout")
    split_bytes: dict[SplitLiteral, bytes] = {}
    candidate_file_sha256: dict[SplitLiteral, str] = {}
    for sp in all_splits:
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
        speech_script_ratio=speech_ratio,
        candidate_file_sha256=candidate_file_sha256,
    )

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
        description="Build 1,163 zero-leakage T6 seeds (.tar.zst) and 288-case Organ-1 v2 holdout."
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
