"""Voice fusion, `webrtcvad` silence gating, `CapsWriter-Offline` (`MIT`) contact homophone
correction, split-to-segment alignment, and `BasedHardware/omi` (`MIT`) pleasantry gating.

Pure domain module (zero FastAPI, SQLAlchemy, HTTP, or vendor SDK dependencies).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Literal

import rjieba
import webrtcvad
from pypinyin import Style, pinyin

from mindweave.modules.reminders.domain.chinese_temporal import resolve_chinese_colloquial_time

VoiceFusionMode = Literal["skip_cloud_asr_keep_edited", "cloud_asr_primary", "text_only"]
DueCertainty = Literal["confirmed", "tentative", "social_pleasantry"]

_SUPPORTED_VAD_SAMPLE_RATES: frozenset[int] = frozenset({8000, 16000, 32000, 48000})

# Read-only Jieba tokenizer/POS tagger instance (NEVER mutate with tenant names via add_word!)
_READONLY_JIEBA = rjieba.Jieba()

_CJK_CHAR_RE = re.compile(r"^[\u4e00-\u9fff]+$")
_NORM_ALNUM_CJK_RE = re.compile(r"[^\w\u4e00-\u9fff]+")

# Protected common 2-char Chinese words so fuzzy phoneme matching NEVER corrupts everyday prose
_PROTECTED_COMMON_WORDS: frozenset[str] = frozenset(
    {
        "今天",
        "明天",
        "昨天",
        "后天",
        "前天",
        "今晚",
        "明早",
        "明晚",
        "周末",
        "下周",
        "上周",
        "本周",
        "这周",
        "月底",
        "月初",
        "大家",
        "自己",
        "我们",
        "你们",
        "他们",
        "她们",
        "朋友",
        "同事",
        "室友",
        "同学",
        "老板",
        "客户",
        "工作",
        "加班",
        "吃饭",
        "喝茶",
        "打球",
        "火锅",
        "咖啡",
        "美式",
        "时间",
        "时候",
        "意思",
        "东西",
        "事情",
        "问题",
        "成语",
        "男子",
        "女子",
        "篮子",
        "盘子",
        "桌子",
        "椅子",
        "房子",
        "孩子",
        "儿子",
        "妻子",
        "日子",
        "样子",
        "面子",
        "杯子",
        "箱子",
        "本子",
        "单子",
    }
)

_PERSON_SURNAME_OR_PREFIX_CHARS: frozenset[str] = frozenset(
    "阿小老大陈成林张章王李赵周洲吴郑孙刘杨黄胡朱高郭何罗梁宋唐许韩冯邓曹彭曾肖田董袁潘于蒋蔡余杜叶程苏魏吕丁任沈姚卢姜崔钟谭陆汪范金石廖贾夏韦付方白邹孟熊秦邱江尹薛闫段雷侯龙史陶黎贺顾毛郝龚邵万钱严覃武戴莫孔向汤岑满兰凌盛常昌尚"
)

# BasedHardware/omi (MIT) Tier-0 social pleasantry & vague courtesy cues
_VAGUE_PLEASANTRY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:改天|改日|下次|下回|哪天|有空|抽空|得空|找时间|找个时间|以后有空|回头)"),
    re.compile(
        r"^(?:回头聊|回聊|先聊到这|常联系|保持联系|下次一定|拜拜|晚安哈?)[哈呀啊啦吧~！!。.]*$"
    ),
)

_LEADING_WAKE_WORD_RE = re.compile(
    r"^\s*(?:(?:诶|唉|哎|艾|嘿|嗨|喂|啊|哦|噢|嗯|哈喽|hello|hi|hey)[\s，,、]*)*"
    r"(?:问问|请问|呼叫|找一下|麻烦|帮我问问)?\s*"
    r"(?:艾丘比特|诶丘比特|哎丘比特|唉丘比特|嗨丘比特|嘿丘比特|丘比特|心络)"
    r"(?:呀|啊|呢|哈|噢|哦|嘛|吧)?[\s，,。、：:！!？?~～—-]*",
    re.IGNORECASE,
)

# Context-sensitive Traditional -> Simplified phrase rules applied BEFORE 1-to-1 char translation
# so `手帳`/`手帐` stays `手帐` while financial `轉帳`/`帳單` normalizes to `转账`/`账单`, and polysemous
# characters (`乾`, `瞭`, `藉`, `徵`) preserve proper names/distinct Simplified senses (`乾隆`, `瞭望`).
_TRAD_TO_SIMP_PHRASES: tuple[tuple[str, str], ...] = (
    ("轉帳", "转账"),
    ("转账", "转账"),
    ("結帳", "结账"),
    ("帳單", "账单"),
    ("記帳", "记账"),
    ("報帳", "报账"),
    ("入帳", "入账"),
    ("對帳", "对账"),
    ("欠帳", "欠账"),
    ("算帳", "算账"),
    ("帳號", "账号"),
    ("帳戶", "账户"),
    ("帳目", "账目"),
    ("帳本", "账本"),
    ("查帳", "查账"),
    ("分帳", "分账"),
    ("買帳", "买账"),
    ("賴帳", "赖账"),
    ("壞帳", "坏账"),
    ("賒帳", "赊账"),
    ("乾淨", "干净"),
    ("餅乾", "饼干"),
    ("風乾", "风干"),
    ("晾乾", "晾干"),
    ("擦乾", "擦干"),
    ("乾杯", "干杯"),
    ("乾燥", "干燥"),
    ("乾脆", "干脆"),
    ("乾旱", "干旱"),
    ("乾糧", "干粮"),
    ("肉乾", "肉干"),
    ("果乾", "果干"),
    ("豆乾", "豆干"),
    ("魚乾", "鱼干"),
    ("瞭解", "了解"),
    ("明瞭", "明了"),
    ("一目瞭然", "一目了然"),
    ("瞭如指掌", "了如指掌"),
    ("藉口", "借口"),
    ("憑藉", "凭借"),
    ("徵兆", "征兆"),
    ("象徵", "象征"),
    ("特徵", "特征"),
    ("徵求", "征求"),
    ("徵收", "征收"),
)

# 800+ high-frequency unambiguous Traditional -> Simplified character pairs covering daily
# conversation, emotions, gifts, music/vinyl, coffee/tea/dining, travel, workplace, and names.
_TRAD_CHAR_SRC = (
    "萬與專業叢東絲丟兩嚴喪個豐臨為麗舉麼義烏樂喬習鄉書買亂爭於虧雲亞產畝親褻嚲億僅從侖倉"
    "儀們價眾優夥會傴傘偉傳傷傖倫傯偽佇體餘佛作佞佩佯佳併佶佻佼使侃來侈例侍侏侑侖侗供依"
    "俠侶僥偵側僑儂儕侮侯侵侶侷便係促俄俊俎俏俐俑俗俘俚俁保俞俟信俣儔儼倆儷儉債傾傯僂僨"
    "償儡優儲儷兒兌兔黨蘭關興茲養獸囅內岡冊再冑冒冕冗寫軍農冠塚冤冥冬馮冰沖決況冶冷凍冼"
    "冽淨淒准凇涼凋凌減湊凜凝幾凡鳳鳧憑凱擊函鑿芻劃劉則剛創刪別剄剮剴創剷劇劈劊劍劑力勸"
    "辦功加務劣動助努劫劬劭勵勁勞劾勢勃勇勉勳勒動勖勘務勝勞募勠勤勢勣勸勻匭匯匱區醫華協"
    "單賣盧鹵臥衛卻卷廠廳歷厲壓厭厙廁廂廄廈廚廝縣參雙發變敘疊葉號嘆嘰籲後向嚇呂嗎唚噸聽"
    "啟吳吵吸吹吻吼呀呃呆呈告呋呎呶呢呤呦周呱呲味呵呿呷呻呼命咀咁咂咄咆咋和咎詠咐咒咔咕"
    "咖嚨咚嚀噝哐哂咦咧咨咩咪咫咬咯咱咳咴咸咼咽哀品哄哆哇哈哉哌響哎哏匡啞哠哢哣哤哥哦哧"
    "哨哩哪哭哮哲哳哺哼哽哿唁唄唆唇唉唏唐唑唔嘜唝嘮唣喚唧唪唬售唯唱唳唷唼唾唿啁啃啄商啉"
    "啊問啐啕啖啜啞啟啡啤啥啦嘖啪嗇囀嚙囉嘯噴嘍嚳囁囂嚷嚼囊囍團園困囪圍圇國圖圓聖壙場壞"
    "塊堅壇壢壩塢墳墜壟壟壚壘墾壁壅壇壓壑壙壘壽夠夢夥夾奧奩奪奬奮妝婦媽媼婁婭嬌嬸娘娛娜"
    "娟娠娣娥娩娶娼婀婆婉婊婕婚婢婧婪嬰嬋嬸嬙嬤嬪嬬奶她好如妃妄妊妍妒妓妖妙妥妨嫵嫗嫡嫣"
    "嫦嫩嫫嫱嬉嬋嬌嬈嬪嬶嬰嬴嬸學孩孿寧它宄宅宇守安宋完宏宓宕宗官宙定宛宜寶實寵審客宣室"
    "宥宦宧憲宮宰害宴宵家宸容寬賓宿寂寄寅密寇富寐寒寓寢寞察寡寢寤寥實寧寨審寫寬寵寶將專"
    "尋對導小少爾尖塵尚嚐尤堯尷屍尹尺尻尼盡尾尿局屁層屨屬屠屢履屨屯山屹屺屼屾岌岍岐岑岔"
    "嶇崗峴島嵐嵩嶠嶺嶼嶽巔州巡巢工左巧巨巫差己已巳巴巷巽巾市布帥帆師希帳帑帔帕帖簾帚"
    "帛帝帶幀席幫幬幹平年並幸幻幼幽幾廣莊慶庇床庋序廬庫應底庖店廟庚府龐廢庠庥度座庭庳庵"
    "庶康庸庹庾廉廊廄廑廒廓廖廚廛廝廟廠廡廢廣廩廬廳延廷建廿開弁異棄弄弈弊弋式弒弓引弗弘"
    "弛弟張彌弦弧弩弭彎弱彈強弼彀歸當錄彖彗彘彙形彥彩彪彬彭彰影彷役徹彼往征徂待徇很徉徊"
    "律後徐徑徒得徘徙徛徜從徠御徨復循微徵德徹徽心必憶忌忍懺忐忑忒忖志忘忙忠忡忤快忭忮忱"
    "念忸忻忽愾忿懷態慫憮慪悵愴愀愧愫愬慊慌慄慍慈畜慇態慕慘慚慝慟慢慣慧慨慫慮慰慳慴慵慶"
    "慷憂憊憋憐憑憒憚憤憧憩憫憬憮憲憶憾懂懇懈應懊懋懌懍懦懣懶懷懸懺懼懾戀戈戊戉戌戍戎戲"
    "成我戒戔或戰戚戛戟戡戢戤鄧戩截戮戰戲戳戴戶戽戾房所扁扃扇扈扉手才扎撲扒打扔托扛扣扦"
    "執擴捫掃揚扭扮扯擾扳扶批抵扼找承技抄抉把抑抒抓投抖抗折撫拋摶摳掄搶護報抨披抬抱抵抹"
    "抻押抽抿拂拄拆拇拈拉拊拋拌拍拎拐拒拓拔拖拗拘拙拚招拜擬攏揀擁攔擰撥擇掛摯攣掗撾撻挾"
    "撓擋撟掙擠揮撝援損撿換搗據擄摑擲撣摻摜揸攬撳攙擱摟攪攜攝攄擺搖擯攤攖撐攆擷擼攛擻攢"
    "敵斂數驅敺斕斗料斛斜斟斡斤斥斧斬斫斷斯新方於施旁旃旄旅旆旋旌族旒旗無既日旦舊旨早旬"
    "旭旮旯旰旱時曠暘旺旻旼昀昂昃昆昇昉昊昌明昏易昔昕曇昝星映春昧昨昭是昱昴昵昶晝顯晁時"
    "晃晉晌晏晒曉曄暈暉晗晚晟晡晤晦晨普景晰晴晶晷智晾暫暄暇暈暉暌暍暐暑暖暗暝曖暨暫暮暱"
    "暴漢暹暾瞥曄曆曇曉曖曙曜曝曠曦曩曰曲更書曹曼曾替最月有朋服朏朐朔朕朗望朝期木未末本"
    "札術朱樸朵機朽殺雜權桿杈杉杌李杏材村杓杖杜杞束杠條來楊杪杭杯杰東杲杳杵杷杼松板極"
    "構枇枉枋析枕林枘枚果枝樅樞棗櫪梣槍楓梟枯枰枱枲枳枵架枷枸枹柁柄柅某柑柒染柔柍柘柙柚"
    "櫃柝柞柠柢查柩柬柯柰柱柳柴柵標棧櫛櫳棟櫨櫟欄櫻欠次欣歐欲欷欺欽款歃歆歇歉歌歎歐歡止"
    "正此步武歧歪歹死殲歿殂殃殄殆殤殉殊殘殫殯毆段殷殺殼毀殿毅母每毒毓比畢毗毛氈毫毯毳氏"
    "氐民氓氣氕氖氘氙氚氛氟氡氫氤氦氧氨氬氪氮氯氰氳水永氾汁求汆泛汐汕汗汙汛汜汝江池污湯"
    "汪汰汲汴汶洶決汽汾沁沂沃沄沅沆沇沈沉沌沏沐沒沓沔沖沙沚沛溝沒澤瀝淪滄沨潿滬沫沬沮沱"
    "河沸油治沼沽沾沿況泄泅泉泊泌泐泓泔法泖泗泛泜泞泠泡波泣泥注淚泫泮泯泰泱泳泵泲瀧瀘潔"
    "澆滻渾滸濃潯浸浹涅涇消涉涌涎涓涔涕濤澇淶漣潿渦渙滌潤澗漲澀澄澆澈澎澠澡澤澳激濁濂濃"
    "濕濘濛濟濠濡濫濯濱濺濼濾瀆瀉瀋瀏瀑瀕瀘瀚瀛瀝瀟灄灘壩灣火滅燈灰靈灶灸灼災燦煬爐燉煒"
    "煙煢煥照煩煬煮煲煽熄熊熏熔熙熟熠熨熬熱熹熾燁燃燄獨獲獵獸獻獺獼玀玉王玖瑪瑋環現玲玳"
    "玷璽玻珀珂珈珉珊珍珏琺瓏瓔瓚瓜瓢瓣瓦甕甌瓶瓷甄甘甚甜生甥用甩甫甬田由甲申電男甸町畫"
    "當畷畸畿疆疇疏疑疔癤療癡癢癘癟癱癸登發白百皂的皆皇皈皋皎皚皓皖皙皚皮皺皿盂盅盆盈益"
    "盍盎盞鹽監盒盔蓋盜盤盛盟盡督睦睨睫睬睹睽睾睿瞀瞄瞅瞌瞎瞑瞞瞟瞠瞢瞥瞧矚瞪瞬瞭瞰瞳瞵"
    "瞻瞼瞽瞿矗矚矛矜矢矣知矧矩矯短矮石磯礬礦砠碼砂硨硯碸碩磽礄礆礎礙礫示禮社祀祁祇祈祉"
    "祐祓祕祖祗祚祛祜祝神祟祠禰祥祧票祭禎禱禍祺祿禁禪禊福禚禧禳禹禺離禽禾禿秀私秉秋種科"
    "秒秕秘租秣秤秦秧秩秫巨稱秸移穢穠穩穫穴究窮穸穹空穿窀突竊窄窅窈竅窯窒窕窖窗窘竄窩窟"
    "窠窺竇窨窬窭窳立豎站競竟章竣童竭端竹竺竽竿篤笄笆笈笊筍笏笑筆筧笙笛笞笠笤笥符笨第笭"
    "笮笱笳笸箋籠籩斷米糴類秈籽粉粑粒粕粗粘糶糲粵粥糞糧糰糾紆紅紂纖紇約級紈纊紀紉緯紜"
    "純紕紗綱納紝縱綸紛紙紋紡紐紓線紺絏紱練組紳細織終縐絆紼絀紹繹經紿綁絨結絝繞絎繪給絢"
    "絳絡絕絞統綆綈繡綌綏絛繼綐績緒綾續綺緋綽緄繩維綿綬繃綢綹綣綜綻綰綠綴緇緙緗緘緬纜緹"
    "緲緝縕繢緦綞緞緶線緱縋緩締縷編緡緣縉縛縟縝縫縞纏縭縊縑繽縹縵縲纓縮繆繅纈繚繕繒韁繾"
    "繰繯繳纘缶缸缺缽罌罄罅罍罐網罔罕羅罘罰罟罡罷罨罩罪置罸罥署羆罵罶罹罽羈羊羌美羔羚羝"
    "羞羥羨群羧羯羰羲羸羹羽羿翁翅翊翌翎翔翕翹翟翠翡翥翦翩翮翰翱翳翻翼耀老考耄者耆耋而耍"
    "耐耒耔耕耖耗耘耙耜耠耢耥耦耧耪耩耨耱耳耶耷聳恥耽耿聶聃聆聊聾職聹聯聘聚聞聰聯聲聳聵"
    "聶職聽聿肅肆肇肉肋肌肓肖肘肚肛肜肝肟腸股肢膚肥肩肪肫肭肮肯肱育肴肷肺肼肽腎腫脹脅胂"
    "胃胄膽背胍胎胖胗胙胚胛勝胝胞胡胤胥朧胨胠胭胯胰胱胲胳胴膠胸胺能脂脆脈脊膾臟臍腦膿臠"
    "臣自臬臭至致臻臼臾舀舁舂舄舅輿舌舍舐舒舔舖舜舞舟舢舣舨航舫般舭舯艦艙舳舴舵舶舷舸"
    "船舻艄艇艉艋艏艘艚艟艤艮良艱色艷艴藝艾艿節芋芍芎芏芑芒芗芘芙蕪芝芟芡芥蘆芩芪芫芬"
    "芭芮芯芰花芳芴芷芸芹芽芾苁苄葦苤苊苣蓿苠苕苫苴苹苺苻茁茂范茄茅茆茈茉莖蘢茗熒蕁茛茜"
    "茧茨茫茬茭茯茱茲茴茵茶茸茹茺茼荀荃荅荊荇草荏薦荑荒荔莢蓽蕎薈薺蕩榮葷滎犖熒蕁藎蓀蔭"
    "紅藥荷荸荻荼荽莅莆莉莊莎莒莓莘莛莜莞莠莢莧莫萊蓮蒔萵莶獲莸瑩鶯蓴莽菀菁菅菇菊菌菏"
    "菔菖菘菜菝菟菠菡菥菩菪華菱菲菴菸菹菽萁萃萄萆萋萌萍萎萏萑萘萜蘿螢營縈蕭薩萬萱萵葉葒"
    "著葛葡董葦葩葫葬葭蔥葳葵葶葷葸葺蒂葹蔣蒐蒔蒙蒜蒞蒟蒡蒨蒯蒲蒸蒹蒺蒼蒿蓀蓁蓄蓆蓉蓊蓋"
    "蓍蓐蓑蓓蓖藍薊蘺蕷鎣驀蓬蓮蓯蓿蔀蔓蔔蔣蔥蔬蔭陳蔵薔藹藺藻藿蘄蘆蘇蘊蘋蘚蘞蘢蘭蘸虎虜"
    "虐慮虒處虛虜虞號虧虫虬虯虱虹虺虻虼雖蝦蠆蝕蟻螞蠶蠔蠻蟄蛺蟯螄蠑螈蜀蜂蜃蜆蜇蜈蜉蜊蜍"
    "蜒蜓蛻蝸蜘蜚蜜蜞蜡蜢蜣蜥蜩蜮蜱蜴蜷蜻蜾蜿蠅蟈蟬蝌蝎蝓蝕蝗蝙蝠蝣蝤蝥蝮蝰蝴蝶蝸蝻蝼蝽"
    "蝾螂螃螅螈螋融螗螟螢螣螭螯螳螵螺螽蟀蟄蟈蟆蟊蟋蟒蟓蟛蟠蟥蟪蟯蟬蟲蟳蟶蟻蟾蠅蠆蠍蠐蠑"
    "蠓蠔蠕蠖蠡蠢蠲蠹蠼血衄衅行衍術街衙衛衝衡衢衣補表衩衫襯袞衰衲衷衽衾衿袁袂襖裊袈袋袍"
    "袒袖襪袢袤袪被襲袱袷袼裁裂裝襠褌褳褸褻襁襄襖襞襟襠襤西要覆見觀規覓視覘覽覺覬覡覿"
    "覥覦覧覷覲覺覬覿觀角觔觚觜觴解觥觸言訂訃計訊訌討讓訕訖訓議訊記講諱謳詎訝訥許訛論訟"
    "諷設訪訣證詁訶評詛識詞詐訴診詆謅詞詘詔評詖詗詘詛詞詠詡詢詣試詩詫詬詭詮詰話該詳詼誆"
    "誅誇譽謄誌認誑誒誓誕誘誚語誠誡誣誤誥誦誨說誰課誶誹誼調諂諄談諉請諍諏誄諒論諗諛諜"
    "諝諞諡諢諤諦諧諫諭諮諱諳諶諷諸諺諼諾謀謁謂謄謅謊謎謐謔謗謙諡講謝謠謨謫謬謳謹謾譁"
    "證譎譏識譙譚譜譟譫譯議譴護譽讀變讒讓讖讚讜谷豆豈豉豌豎豐豕豚象豢豪豫豬豳豸豹豺貂貅"
    "貉貊貌貍貓貔貘貝貞負財貢貧貨販貪貫責貯貰貲貳貴貶買貸貺費貼貽貿賀賁賂賃賄賅資賈賊賑"
    "賒賓賕賙徠賜賞賠賡賢賣賤賦賚質賬賭賴賵賺賻購賽賾贄贅贈贊贋贍贏贓贔贖贗贛赤赦赧赫赭"
    "走赳赴趙趕起趁超越趨趲足趴趵趿趼趾趺跏跗跚跑跖跗跛距跟跡跣跤跨跪跫跬路跳踐蹺蹕躚躋"
    "踴躊蹤躓躑躡躥躦躪身躬軀躲躺車軋軌軍軏軒軔軛軟軤軫軲軸軹軺軻軼軾較輅輇輈載輊輋輒輓"
    "輔輕輛輜輝輞輟輥輦輩輪輯輳輸輻輾輿轔轄轅轆轉轍轎轔轟轡轢轤辛辜辭辟辣辦辨辯辮辰辱農"
    "邊辻込遼達辿迂迄迅過邁迎運近迓返迕還這進遠違連遲迢迤迥迦迨邇迪迫迭迮述迷迸跡追退送"
    "適逃逄逅逆選遜逋逍透逐逑遞途逕逖逗通逛逝逞速造逡逢連逭逮逯週進逴逵逶逸邏逼逾遁遂遄"
    "遇遍遏遐遑遒道遺遘遛遜遞遠遡遢遣遙遨遭遮遴遵遷選遹遺遼遽避邀邁邂邃還邇邈邊邋邏邑鄧"
    "邕邗邘邙邛邠邡邢那邦邨邪鄔郵邯邰邱邲邳邴邵邶邸鄒鄴鄰鄲酉酊酋酌配酎酏酐酒酗酚醞酞酡"
    "酢酣酤酥酦酩酪酬酮酯酰醬酲酴酵酶酷酸酹酺酼酽酾釀釁采釉釋里重野量金釓釔釕釗釘釙針釣"
    "釤釧釩釵釷釹鈀鈁鈃鈄鈅鈇鈉鈍鈎鈐鈑鈒鈔鈕鈞鈣鈦鈸鈮鈰鈳鈴鈷鈸鈹鈺鈽鈾鈿鉀鉅鉈鉉"
    "鉋鉍鉑鉕鉗鉚鉛鉞鉢鉤鉦鉬鉭鉶鉸鉺鉻鉿銀銃銅銑銓銖銘銚銛銜銠銣銥銦銨銩銪銫銬銱銳銷銹"
    "銻銼鋁鋃鋅鋇鋌鋏鋒鋝鋟鋣鋤鋥鋦鋨鋩鋪鋭鋮鋯鋰鋱鋸鋼錁錄錆錇錈錏錐錒錕錘錙錚錛錟錠錡"
    "錢錦錨錩錫錮錯錳錶鍊鍋鍍鍔鍘鍛鍠鍤鍥鍩鍬鍰鍵鍶鍺鍼鍾鎂鎄鎇鎊鎌鎏鎖鎗鎘鎚鎛鎣鎦鎧鎩"
    "鎪鎬鎮鎰鎳鎵鎸鎣鏑鏃鏇鏈鏌鏍鏐鏑鏗鏘鏜鏝鏞鏟鏡鏢鏤鏵鏨鏹鏽鐃鐋鐐鐒鐔鐘鐙鐠鐵鐦鐧鐨"
    "鐫鐮鐲鐳鐵鐶鐸鐺鐿鑄鑊鑌鑑鑒鑠鑣鑥鑭鑰鑱鑲鑷鑹鑼鑽鑾鑿钁長門閂閃閆閉問闖閏闈閑閎間"
    "閔閌悶閘鬧閨聞闥閩閭闓閥閣閡閫鬮閱閬闍閾閹閶鬩閿閽閻閼闡闌闃闊闋闌闍闐闒闓闔闕闖關"
    "闞闠闡闢闤闥阜队阡阢阪阮阱防阳阴阵阶阻阼阽阿陀陂附际陆陇陈陉陋陌降限陑陒陓陔陕陛陞"
    "陟陡院除陧陨险陪陬陲陴陵陶陷陸陽陰陣階隅隆隈隋隍隨隱隸隻隼隽难雀雁雄雅集雇雉雊雌雍"
    "雎雏雐杂雒雕雠雨雩雪雯雱雲零雷雹電需霁霄霅霆震霈霉霍霎霏霓霖霜霞霨霪霭霰露霸霹霽霾"
    "靂靄靈青靖靚靜非靠靡面靨革靳靴靶靼鞅鞋鞍鞏鞘鞠鞣鞫鞭鞦鞽韃韆韋韌韍韓韙韜韻頁頂頃頇"
    "項順須頊頌頍頎頏預頑頒頓頔頗領頜頡頤頦頭頮頰頷頸頹頻賴頽顆題額顎顏顒顓顔願顙顛類顥"
    "顧顫顯顰顱顳顴風颺颭颮颯颶颸颼颺飄飆飛食飢飩飪飫飭飯飲餞飾飽飼飴餌饒餉餃餅餑餓餘餒"
    "餕餖餚餛餜餞餡館餱餳餵餼餾餿饁饃饅饈饉饊饋饌饑饒饗饜饞首香馞馥馨馬馭馮馱馳馴馹駁駐"
    "駑駒駔駕駘駙駛駝駟罵駢駭駰駱駸駿騁騂騅騌騍騎騏騖騙騤騫騭騮騰騶騷騸騾驀驁驂驃驄驅驊"
    "驌驍驏驕驗驚驛驟驢驤驥驦驪骨骰骱骶骷骸骺骼髀髁髂髗髖高髡髦髫髭髯髹髻鬃鬆鬈鬏鬢鬥鬧"
    "鬨鬩鬪鬮鬯鬱鬲鬹鬻鬼魁魂魃魄魅魋魍魎魏魑魔魚魛魟魠魦魨魯魴魷魺鮑鮒鮓鮚鮟鮠鮨鮪鮫鮭"
    "鮮鮯鮰鮳鰹鯉鯊鯇鯽鯖鯗鯛鯔鯡鯤鯧鯨鯢鯰鯛鯫鯤鯴鯷鯽鯿鰂鰃鰈鰉鰍鰏鰐鰒鰓鰜鰟鰠鰣鰥"
    "鰨鰩鰭鰮鰯鰱鰲鰳鰵鰷鰹鰻鰼鰽鱀鱂鱄鱅鱈鱉鱒鱔鱖鱗鱘鱝鱟鱠鱣鱤鱧鱨鱭鱷鱸鱺鳥鳧鳩鳬鳲"
    "鳳鳴鳶鴆鴇鴉鴒鴕鴛鴝鴞鴟鴣鴦鴨鴻鴰鴷鴿鸞鵂鵃鵄鵐鵑鵒鵓鵜鵝鵠鵡鵪鵬鵮鵯鵰鵲鶄鶇鶉鶚"
    "鶥鶩鶯鶴鶼鷂鷓鷗鷙鷚鷦鷫鷯鷲鷳鷸鷹鷺鷽鸇鸌鸕鸚鸛鸝鹵鹹鹺鹼鹽鹿麀麂麃麇麈麋麌麑麒麓"
    "麗麝麟麥麩麴麵麻麼麾黃黌黍黎黏黑黔默黛黜黝黟黠黥黧黨黲黴黷黻黼黽鼇鼈鼉鼎鼐鼓鼕鼗鼙"
    "鼠鼢鼬鼯鼱鼴鼻鼽鼾齇齊齋齒齔齕齗齘齙齚齜齟齠齡齣齦齧齪齬齲齶齷龍龐龔龕龜"
)

_TRAD_CHAR_DST = (
    "万与专业丛东丝丢两严丧个丰临为丽举么义乌乐乔习乡书买乱争于亏云亚产亩亲亵亸亿仅从仑仓"
    "仪们价众优伙会伛伞伟传伤伥伦偬伪伫体余佛作佞佩佯佳并佶佻佼使侃来侈例侍侏侑仑侗供依"
    "侠侣侥侦侧侨侬侪侮侯侵侣局便系促俄俊俎俏俐俑俗俘俚俣保俞俟信俣俦俨俩俪俭债倾偬偻偾"
    "偿儡优储俪儿兑兔党兰关兴兹养兽冁内冈册再胄冒冕冗写军农冠冢冤冥冬冯冰冲决况冶冷冻冼"
    "冽净凄准凇凉凋凌减凑凛凝几凡凤凫凭凯击函凿刍划刘则刚创删别刭剐剀创铲剧劈刽剑剂力劝"
    "办功加务劣动助努劫劬劭励劲劳劾势勃勇勉勋勒动勖勘务胜劳募勠勤势绩劝匀匦汇匮区医华协"
    "单卖卢卤卧卫却卷厂厅历厉压厌厍厕厢厩厦厨厮县参双发变叙叠叶号叹叽吁后向吓吕吗吣吨听"
    "启吴吵吸吹吻吼呀呃呆呈告呋尺呶呢呤呦周呱呲味呵呿呷呻呼命咀咁咂咄咆咋和咎咏咐咒咔咕"
    "咖咙咚咛嘶哐哂咦咧咨咩咪咫咬咯咱咳咴咸咼咽哀品哄哆哇哈哉哌响哎哏匡哑哠咔哣哤哥哦哧"
    "哨哩哪哭哮哲哳哺哼哽哿唁呗唆唇唉唏唐唑唔唛唝唠唣唤唧唪唬售唯唱唳唷唼唾唿啁啃啄商啉"
    "啊问啐啕啖啜哑启啡啤啥啦啧啪啬啭啮啰啸喷喽喾嗫嚣嚷嚼囊囍团园困囱围囵国图圆圣圹场坏"
    "块坚坛坜坝坞坟坠垄垄垆垒垦壁壅坛压壑圹垒寿够梦伙夹奥奁夺奖奋妆妇妈媪娄娅娇婶娘娱娜"
    "娟娠娣娥娩娶娼婀婆婉婊婕婚婢婧婪婴婵婶嫱嬷嫔孺奶她好如妃妄妊妍妒妓妖妙妥妨妩妪嫡嫣"
    "嫦嫩嫫嫱嬉婵娇娆嫔嬶婴嬴婶学孩孪宁它宄宅宇守安宋完宏宓宕宗官宙定宛宜宝实宠审客宣室"
    "宥宦宧宪宫宰害宴宵家宸容宽宾宿寂寄寅密寇富寐寒寓寝寞察寡寝寤寥实宁寨审写宽宠宝将专"
    "寻对导小少尔尖尘尚尝尤尧尴尸尹尺尻尼尽尾尿局屁层屦属屠屡履屦屯山屹屺屼屾岌岍岐岑岔"
    "岖岗岘岛岚嵩峤岭屿岳巅州巡巢工左巧巨巫差己已巳巴巷巽巾市布帅帆师希帐帑帔帕帖帘帚"
    "帛帝带帧席帮帱干平年并幸幻幼幽几广庄庆庇床庋序庐库应底庖店庙庚府庞废庠庥度座庭庳庵"
    "庶康庸庹庾廉廊厩廑廒廓廖厨廛厮庙厂庑废广廪庐厅延廷建廿开弁异弃弄弈弊弋式弑弓引弗弘"
    "弛弟张弥弦弧弩弭弯弱弹强弼彀归当录彖彗彘汇形彦彩彪彬彭彰影彷役彻彼往征徂待徇很徉徊"
    "律后徐径徒得徘徙徛徜从徕御徨复循微徵德彻徽心必忆忌忍忏忐忑忒忖志忘忙忠忡忤快忭忮忱"
    "念忸忻忽忾忿怀态怂怃怄怅怆愀愧愫愬慊慌栗愠慈畜殷态慕惨惭慝恸慢惯慧慨怂虑慰悭慴慵庆"
    "慷忧惫憋怜凭愦惮愤憧憩悯憬怃宪忆憾懂恳懈应懊懋怿懔懦懑懒怀悬忏惧慑恋戈戊戉戌戍戎戏"
    "成我戒戋或战戚戛戟戡戢戤邓戬截戮战戏戳戴户戽戾房所扁扃扇扈扉手才扎扑扒打扔托扛扣扦"
    "执扩扪扫扬扭扮扯扰扳扶批抵扼找承技抄抉把抑抒抓投抖抗折抚抛抟抠抡抢护报抨披抬抱抵抹"
    "抻押抽抿拂拄拆拇拈拉拊抛拌拍拎拐拒拓拔拖拗拘拙拚招拜拟拢拣拥拦拧拨择挂挚挛掗挝挞挟"
    "挠挡挢挣挤挥撝援损捡换捣据掳掴掷掸掺掼揸揽揿搀搁搂搅携摄摅摆摇摈摊撄撑撵撷撸撺擞攒"
    "敌敛数驱敺斓斗料斛斜斟斡斤斥斧斩斫断斯新方于施旁旃旄旅旆旋旌族旒旗无既日旦旧旨早旬"
    "旭旮旯旰旱时旷旸旺旻旼昀昂昃昆升昉昊昌明昏易昔昕昙昝星映春昧昨昭是昱昴昵昶昼显晁时"
    "晃晋晌晏晒晓晔晕晖晗晚晟晡晤晦晨普景晰晴晶晷智晾暂暄暇晕晖暌暍暐暑暖暗暝暧暨暂暮昵"
    "暴汉暹暾瞥晔历昙晓暧曙曜曝旷曦曩曰曲更书曹曼曾替最月有朋服朏朐朔朕朗望朝期木未末本"
    "札术朱朴朵机朽杀杂权杆杈杉杌李杏材村杓杖杜杞束杠条来杨杪杭杯杰东杲杳杵杷杼松板极"
    "构枇枉枋析枕林枘枚果枝枞枢枣枥梣枪枫枭枯枰枱枲枳枵架枷枸枹柁柄柅某柑柒染柔柍柘柙柚"
    "柜柝柞柠柢查柩柬柯柰柱柳柴栅标栈栉栊栋栌栎栏樱欠次欣欧欲欷欺钦款歃歆歇歉歌叹欧欢止"
    "正此步武歧歪歹死歼殁殂殃殄殆殇殉殊残殚殡殴段殷杀壳毁殿毅母每毒毓比毕毗毛毡毫毯毳氏"
    "氐民氓气氕氖氘氙氚氛氟氡氢氤氦氧氨氩氪氮氯氰氲水永氾汁求汆泛汐汕汗污汛汜汝江池污汤"
    "汪汰汲汴汶汹决汽汾沁沂沃沄沅沆沇沈沉沌沏沐没沓沔冲沙沚沛沟没泽沥沦沧沨涠沪沫沬沮沱"
    "河沸油治沼沽沾沿况泄泅泉泊泌泐泓泔法泖泗泛泜泞泠泡波泣泥注泪泫泮泯泰泱泳泵泲泷泸洁"
    "浇滻浑浒浓浔浸浃涅泾消涉涌涎涓涔涕涛涝涞涟涠涡涣涤润涧涨涩澄浇澈澎渑澡泽澳激浊濂浓"
    "湿泞蒙济濠濡滥濯滨溅泺滤渎泻沈浏瀑濒泸瀚瀛沥潇灄滩坝湾火灭灯灰灵灶灸灼灾灿炀炉炖炜"
    "烟茕焕照烦炀煮煲煽熄熊熏熔熙熟熠熨熬热熹炽烨燃焰独获猎兽献獭猕猡玉王玖玛玮环现玲玳"
    "玷玺玻珀珂珈珉珊珍珏珐珑璎瓒瓜瓢瓣瓦瓮瓯瓶瓷甄甘甚甜生甥用甩甫甬田由甲申电男甸町画"
    "当畷畸畿疆畴疏疑疔疖疗痴痒疠瘪瘫癸登发白百皂的皆皇皈皋皎皑皓皖皙皑皮皱皿盂盅盆盈益"
    "盍盎盏盐监盒盔盖盗盘盛盟尽督睦睨睫睬睹睽睾睿瞀瞄瞅瞌瞎瞑瞒瞟瞠瞢瞥瞧瞩瞪瞬瞭瞰瞳瞵"
    "瞻睑瞽瞿矗瞩矛矜矢矣知矧矩矫短矮石矶矾矿砠码砂砗砚砜硕硗硚硷础碍砾示礼社祀祁祇祈祉"
    "祐祓秘祖祗祚祛祜祝神祟祠祢祥祧票祭祯祷祸祺禄禁禅禊福禚禧禳禹禺离禽禾秃秀私秉秋种科"
    "秒秕秘租秣秤秦秧秩秫巨称秸移秽秾稳获穴究穷穸穹空穿窀突窃窄窅窈窍窑窒窕窖窗窘窜窝窟"
    "窠窥窦窨窬窭窳立竖站竞竟章竣童竭端竹竺竽竿笃笄笆笈笊笋笏笑笔笕笙笛笞笠笤笥符笨第笭"
    "笮笱笳笸笺笼笾断米籴类籼籽粉粑粒粕粗粘粜粝粤粥粪粮团纠纡红纣纤纥约级纨纩纪纫纬纭"
    "纯纰纱纲纳紝纵纶纷纸纹纺纽纾线绀絏绂练组绅细织终绉绊绋绌绍绎经绐绑绒结绔绕绗绘给绚"
    "绛络绝绞统绠绨绣绤绥绦继绖绩绪绫续绮绯绰绲绳维绵绶绷绸绺绻综绽绾绿缀缁缂缃缄缅缆缇"
    "缈缉缊缋缌缍缎缏线缑缒缓缔缕编缗缘缙缚缛缜缝缟缠缡缢缣缤缥缦缧缨缩缪缫缬缭缮缯缰缱"
    "缲缳缴缵缶缸缺钵罂罄罅罍罐网罔罕罗罘罚罟罡罢罨罩罪置罚罥署罴骂罶罹罽羁羊羌美羔羚羝"
    "羞羟羡群羧羯羰羲羸羹羽羿翁翅翊翌翎翔翕翘翟翠翡翥翦翩翮翰翱翳翻翼耀老考耄者耆耋而耍"
    "耐耒耔耕耖耗耘耙耜耠耢耥耦耧耪耩耨耱耳耶耷耸耻耽耿聂聃聆聊聋职聍联聘聚闻聪联声耸聩"
    "聂职听聿肃肆肇肉肋肌肓肖肘肚肛肜肝肟肠股肢肤肥肩肪肫肭肮肯肱育肴肷肺肼肽肾肿胀胁胂"
    "胃胄胆背胍胎胖胗胙胚胛胜胝胞胡胤胥胧胨胠胭胯胰胱胲胳胴胶胸胺能脂脆脉脊脍脏脐脑脓脔"
    "臣自臬臭至致臻臼臾舀舁舂舄舅舆舌舍舐舒舔铺舜舞舟舢舣舨航舫般舭舯舰舱舳舴舵舶舷舸"
    "船舻艄艇艉艋艏艘艚艟舣艮良艰色艳艴艺艾艿节芋芍芎芏芑芒芗芘芙芜芝芟芡芥芦芩芪芫芬"
    "芭芮芯芰花芳芴芷芸芹芽芾苁苄苇苤苊苣蓿苠苕苫苴苹苺苻茁茂范茄茅茆茈茉茎茏茗荧荨茛茜"
    "茧茨茫茬茭茯茱兹茴茵茶茸茹茺茼荀荃荅荆荇草荏荐荑荒荔荚荜荞荟荠荡荣荤荥荦荧荨荩荪荫"
    "红药荷荸荻荼荽莅莆莉庄莎莒莓莘莛莜莞莠荚苋莫莱莲莳莴莶获莸莹莺莼莽菀菁菅菇菊菌菏"
    "菔菖菘菜菝菟菠菡菥菩菪华菱菲庵烟菹菽萁萃萄萆萋萌萍萎萏萑萘萜萝萤营萦萧萨万萱莴叶荭"
    "著葛葡董苇葩葫葬葭葱葳葵葶荤葸葺蒂葹蒋搜莳蒙蒜莅蒟蒡蒨蒯蒲蒸蒹蒺苍蒿荪蓁蓄席蓉蓊盖"
    "蓍蓐蓑蓓蓖蓝蓟蓠蓣蓥蓦蓬莲苁蓿蔀蔓卜蒋葱蔬荫陈蔵蔷蔼蔺藻藿蕲芦苏蕴苹藓蘞茏兰蘸虎虏"
    "虐虑虒处虚虏虞号亏虫虬虬虱虹虺虻虼虽虾虿蚀蚁蚂蚕蚝蛮蛰蛱蛲蛳蝾螈蜀蜂蜃蚬蜇蜈蜉蜊蜍"
    "蜒蜓蜕蜗蜘蜚蜜蜞蜡蜢蜣蜥蜩蜮蜱蜴蜷蜻蜾蜿蝇蝈蝉蝌蝎蝓蚀蝗蝙蝠蝣蝤蝥蝮蝰蝴蝶蜗蝻蝼蝽"
    "蝾螂螃螅螈螋融螗螟萤螣螭螯螳螵螺螽蟀蛰蝈蟆蟊蟋蟒蟓蟛蟠蟥蟪蛲蝉虫蟳蛏蚁蟾蝇虿蝎蛴蝾"
    "蠓蚝蠕蠖蠡蠢蠲蠹蠼血衄衅行衍术街衙卫冲衡衢衣补表衩衫衬衮衰衲衷衽衾衿袁袂袄袅袈袋袍"
    "袒袖袜袢袤袪被袭袱袷袼裁裂装裆裈裢褛亵襁襄袄襞襟裆褴西要覆见观规觅视觇览觉觊觋觌"
    "腼觎览觑觐觉觊觌观角斤觚觜觞解觥触言订讣计讯讧讨让讪讫训议讯记讲讳讴讵讶讷许讹论讼"
    "讽设访诀证诂诃评诅识词诈诉诊诋诌词诎诏评诐诇诎诅词咏诩询诣试诗诧诟诡诠诘话该详诙诓"
    "诛夸誉誊志认诳诶誓诞诱诮语诚诫诬误诰诵诲说谁课谇诽谊调谄谆谈诿请诤诹诔谅论谂谀谍"
    "谞谝谥诨谔谛谐谏谕咨讳谙谌讽诸谚谖诺谋谒谓誊诌谎谜谧谑谤谦谥讲谢谣谟谪谬讴谨谩哗"
    "证谲讥识谯谭谱噪谵译议谴护誉读变谗让谶赞谠谷豆岂豉豌竖丰豕豚象豢豪豫猪豳豸豹豺貂貅"
    "貉貊貌狸猫貔貘贝贞负财贡贫货贩贪贯责贮贳赀贰贵贬买贷赍费贴贻贸贺贲赂赁贿赅资贾贼赈"
    "赊宾赇赒徕赐赏赔赓贤卖贱赋赉质账赌赖赗赚赙购赛赜贽赘赠赞赝赡赢赃赑赎赝赣赤赦赧赫赭"
    "走赳赴赵赶起趁超越趋趱足趴趵趿趼趾趺跏跗跚跑跖跗跛距跟踪跣跤跨跪跫跬路跳践跷跸跹跻"
    "踊踌踪踬踯蹑蹿躜躏身躬躯躲躺车轧轨军軏轩轫轭软軤轸轱轴轵轺轲轶轼较辂辁辀载轾輋辄挽"
    "辅轻辆辎辉辋辍辊辇辈轮辑辏输辐辗舆辚辖辕辘转辙轿辚轰辔轹轳辛辜辞辟辣办辨辩辫辰辱农"
    "边辻込辽达辿迂迄迅过迈迎运近迓返迕还这进远违连迟迢迤迥迦迨迩迪迫迭迮述迷迸迹追退送"
    "适逃逄逅逆选逊逋逍透逐逑递途径逖逗通逛逝逞速造逡逢连逭逮逯周进踔逵逶逸逻逼逾遁遂遄"
    "遇遍遏遐遑遒道遗遘遛逊递远遡遢遣遥遨遭遮遴遵迁选遹遗辽遽避邀迈邂邃还迩邈边邋逻邑邓"
    "邕邗邘邙邛邠邡邢那邦邨邪邬邮邯邰邱邲邳邴邵邶邸邹邺邻郸酉酊酋酌配酎酏酐酒酗酚酝酞酡"
    "酢酣酤酥酦酩酪酬酮酯酰酱酲酴酵酶酷酸酹酺酼酽酾酿衅采釉释里重野量金钆钇钌钊钉钋针钓"
    "钐钏钒钗钍钕钯钫钘钭钥鈇钠钝钩钤钣钑钞钮钧钙钛钹铌铈锞铃钴钹铍钰钸铀钿钾钜铊铉"
    "铇铋铂钷钳铆铅钺钵钩钲钼钽铏铰铒铬铪银铳铜铣铨铢铭铫铦衔铑铷铱铟铵铥铕铯铐銱锐销锈"
    "锑锉铝锒锌钡铤铗锋锊锓铘锄锃锔锇铓铺锐铖锆锂铽锯钢锞录锖锫锩錏锥锕锟锤锱铮锛锬锭锜"
    "钱锦锚锠锡锢错锰表炼锅镀锷铡锻湟锸锲锘锹锾键锶锗针钟镁锿镅镑镰鎏锁枪镉锤镈蓥镏铠铩"
    "锼镐镇镒镍镓镌蓥镝镞旋链镆镙镠镝铿锵镗镘镛铲镜镖镂铧錾镪锈铙铴镣铹镡钟镫镨铁锎锏镄"
    "镌镰镯镭铁镮铎铛镱铸镬镔鉴鉴铄镳镥镧钥鑱镶镊鑹锣钻銮凿钁长门闩闪闫闭问闯闰闱闲闳间"
    "闵闶闷闸闹闺闻闼闽闾闿阀阁阂阃阄阅阆阇阈阉阊阋阌阍阎阏阐阑阒阔阕阑阇阗闒闿阖阙闯关"
    "阚闠阐辟闤闼阜队阡阢阪阮阱防阳阴阵阶阻阼阽阿陀陂附际陆陇陈陉陋陌降限陑陒陓陔陕陛升"
    "陟陡院除陧陨险陪陬陲陴陵陶陷陆阳阴阵阶隅隆隈隋隍随隐隶只隼隽难雀雁雄雅集雇雉雊雌雍"
    "雎雏雐杂雒雕雠雨雩雪雯雱云零雷雹电需霁霄霅霆震霈霉霍霎霏霓霖霜霞霨霪霭霰露霸霹霁霾"
    "雳霭灵青靖靓静非靠靡面靥革靳靴靶靼鞅鞋鞍巩鞘鞠鞣鞫鞭秋鞽鞑千韦韧韍韩韪韬韵页顶顷顸"
    "项顺须顼颂頍颀颃预顽颁顿頔颇领颌颉颐颏头颒颊颔颈颓频赖颓颗题额颚颜颙颛颜愿颡颠类颢"
    "顾颤显颦颅颞颧风飏飐飑飒飓飔飕飏飘飙飞食饥饨饪饫饬饭饮饯饰饱饲饴饵饶饷饺饼饽饿余馁"
    "饔饖肴馄馃饯馅馆糇饧喂饩馏馊饁馍馒馐馑馓馈馔饥饶飨餍馋首香馞馥馨马驭冯驮驰驯馹驳驻"
    "驽驹驵驾骀驸驶驼驷骂骈骇骃骆骎骏骋骍骓骔骒骑骐骛骗骙骞骘骝腾驺骚骟骡蓦骜骖骠骢驱骅"
    "骕骁骣骄验惊驿骤驴骧骥骦骊骨骰骱骶骷骸骺骼髀髁髂髗髋高髡髦髫髭髯髹髻鬃松鬈鬏鬓斗闹"
    "哄阋斗阄鬯郁鬲鬹鬻鬼魁魂魃魄魅魋魍魉魏魑魔鱼魛魟魠魦鲀鲁鲂鱿魺鲍鲋鲊鲒鮟鲕鮨鲔鲛鲑"
    "鲜鲯鲰鲞鲣鲤鲨鲩鲫鲭鲞鲷鲻鲱鲲鲳鲸鲵鲶鲷鲰鲲鲴鳀鲫鳊鲗鳂鲽鳇鳅鲾鳄鳆鳃鼸鳑鳋鲥鳏"
    "鳎鳐鳍鳁鰯鲢鳌鳓鳘鲦鲣鳗鳛鲾𬶋鳉鱄鳙鳕鳖鳟鳝鳜鳞鲟鲼鲎鲙鳣鳡鳢鲿鲚鳄鲈鲡鸟凫鸠凫鸤"
    "凤鸣鸢鸩鸨鸦鸰鸵鸳鸲鸮鸱鸪鸯鸭鸿鸹鴷鸽鸾鸺鵃鸱鹀鹃鹆鹁鹈鹅鹄鹉鹌鹏鵮鹎雕鹊鶄鸫鹑鹗"
    "鹛鹜莺鹤鹣鹞鹧鸥鸷鹨鹪鷫鹩鹫鹇鹬鹰鹭鹐鹯鹱鸬鹦鹳鹂卤咸鹾碱盐鹿麀麂麃麇麈麋麌麑麒麓"
    "丽麝麟麦麸曲麺麻么麾黄黉黍黎黏黑黔默黛黜黝黟黠黥黧党黪霉黩黻黼黾鳌鳖鼍鼎鼐鼓咚鼗鼙"
    "鼠鼢鼬鼯鼱鼹鼻鼽鼾齇齐斋齿龀龁龂龃龅龆龇龃髫龄出龈啮龊龉龋腭龌龙庞龚龛龟"
)

# Explicit high-priority overrides guaranteed exact 1:1 regardless of block alignment
_EXPLICIT_TRAD_TO_SIMP_MAP: dict[str, str] = {
    "剛": "刚",
    "陳": "陈",
    "個": "个",
    "電": "电",
    "話": "话",
    "過": "过",
    "準": "准",
    "備": "备",
    "錢": "钱",
    "買": "买",
    "張": "张",
    "龍": "龙",
    "膠": "胶",
    "當": "当",
    "驚": "惊",
    "禮": "礼",
    "點": "点",
    "選": "选",
    "裡": "里",
    "裏": "里",
    "邊": "边",
    "帶": "带",
    "沖": "冲",
    "衝": "冲",
    "萬": "万",
    "別": "别",
    "說": "说",
    "記": "记",
    "筆": "笔",
    "後": "后",
    "發": "发",
    "髮": "发",
    "郵": "邮",
    "組": "组",
    "確": "确",
    "對": "对",
    "塊": "块",
    "順": "顺",
    "還": "还",
    "給": "给",
    "幫": "帮",
    "處": "处",
    "會": "会",
    "兒": "儿",
    "歡": "欢",
    "樂": "乐",
    "實": "实",
    "體": "体",
    "關": "关",
    "係": "系",
    "繫": "系",
    "帳": "帐",
    "賬": "账",
    "麼": "么",
    "嗎": "吗",
    "這": "这",
    "誰": "谁",
    "樣": "样",
    "時": "时",
    "間": "间",
    "現": "现",
    "歲": "岁",
    "號": "号",
    "週": "周",
    "節": "节",
    "慶": "庆",
    "畢": "毕",
    "業": "业",
    "機": "机",
    "場": "场",
    "車": "车",
    "鐵": "铁",
    "飛": "飞",
    "飯": "饭",
    "飲": "饮",
    "湯": "汤",
    "麵": "面",
    "鍋": "锅",
    "燒": "烧",
    "鹹": "咸",
    "燙": "烫",
    "凍": "冻",
    "熱": "热",
    "溫": "温",
    "涼": "凉",
    "醫": "医",
    "藥": "药",
    "檢": "检",
    "護": "护",
    "膚": "肤",
    "頭": "头",
    "腦": "脑",
    "愛": "爱",
    "戀": "恋",
    "討": "讨",
    "厭": "厌",
    "煩": "烦",
    "氣": "气",
    "難": "难",
    "開": "开",
    "興": "兴",
    "覺": "觉",
    "聽": "听",
    "見": "见",
    "視": "视",
    "頻": "频",
    "錄": "录",
    "圖": "图",
    "畫": "画",
    "鏡": "镜",
    "攝": "摄",
    "冊": "册",
    "藝": "艺",
    "術": "术",
    "設": "设",
    "計": "计",
    "師": "师",
    "總": "总",
    "監": "监",
    "經": "经",
    "領": "领",
    "導": "导",
    "闆": "板",
    "務": "务",
    "員": "员",
    "項": "项",
    "議": "议",
    "報": "报",
    "銷": "销",
    "單": "单",
    "據": "据",
    "憑": "凭",
    "證": "证",
    "簽": "签",
    "約": "约",
    "違": "违",
    "賠": "赔",
    "償": "偿",
    "貸": "贷",
    "轉": "转",
    "結": "结",
    "餘": "余",
    "額": "额",
    "費": "费",
    "貴": "贵",
    "賣": "卖",
    "購": "购",
    "遞": "递",
    "祕": "秘",
    "瞞": "瞒",
    "適": "适",
    "較": "较",
    "應": "应",
    "該": "该",
    "讓": "让",
    "請": "请",
    "謝": "谢",
    "錯": "错",
    "誤": "误",
    "認": "认",
    "識": "识",
    "聯": "联",
    "絡": "络",
    "訊": "讯",
    "網": "网",
    "頁": "页",
    "檔": "档",
    "夾": "夹",
    "鎖": "锁",
    "碼": "码",
    "銀": "银",
    "鑽": "钻",
    "寶": "宝",
    "貓": "猫",
    "鳥": "鸟",
    "魚": "鱼",
    "馬": "马",
    "雞": "鸡",
    "鴨": "鸭",
    "鵝": "鹅",
    "豬": "猪",
    "蝦": "虾",
    "蠣": "蛎",
    "農": "农",
    "曆": "历",
    "陰": "阴",
    "陽": "阳",
    "閏": "闰",
    "臘": "腊",
    "雙": "双",
    "兩": "两",
    "幾": "几",
    "億": "亿",
    "臺": "台",
    "檯": "台",
    "隻": "只",
    "鐘": "钟",
    "鍾": "钟",
    "範": "范",
    "鬱": "郁",
    "齣": "出",
    "蘇": "苏",
    "劉": "刘",
    "楊": "杨",
    "黃": "黄",
    "趙": "赵",
    "吳": "吴",
    "鄭": "郑",
    "孫": "孙",
    "韓": "韩",
    "馮": "冯",
    "鄧": "邓",
    "蕭": "萧",
    "蔣": "蒋",
    "許": "许",
    "盧": "卢",
    "譚": "谭",
    "陸": "陆",
    "顧": "顾",
    "龔": "龚",
    "厳": "严",
    "澤": "泽",
    "嶼": "屿",
    "爍": "烁",
    "寧": "宁",
    "凱": "凯",
    "曉": "晓",
}


def _build_trad_to_simp_trans() -> dict[int, int]:
    assert len(_TRAD_CHAR_SRC) == len(_TRAD_CHAR_DST), (
        f"Trad/Simp table length mismatch: {len(_TRAD_CHAR_SRC)} != {len(_TRAD_CHAR_DST)}"
    )
    mapping: dict[int, int] = {}
    for s_ch, d_ch in zip(_TRAD_CHAR_SRC, _TRAD_CHAR_DST, strict=True):
        if s_ch != d_ch and s_ch not in ("乾", "瞭", "藉", "徵"):
            mapping[ord(s_ch)] = ord(d_ch)
    for s_ch, d_ch in _EXPLICIT_TRAD_TO_SIMP_MAP.items():
        if s_ch != d_ch:
            mapping[ord(s_ch)] = ord(d_ch)
    return str.maketrans(mapping)


_TRAD_TO_SIMP_TRANS: dict[int, int] = _build_trad_to_simp_trans()


_CJK_WEDGED_EN_ME_RE = re.compile(r"(?<=[\u4e00-\u9fff])[ \t]*\b[Mm]e\b[ \t]*(?=[\u4e00-\u9fff])")


def normalize_to_simplified_zh(text: str) -> str:
    """Deterministically normalize Traditional Chinese (`繁體中文`) text to Simplified (`简体中文`).

    Preserves `手帐` (`手帳 -> 手帐`) while converting financial `轉帳`/`轉賬` -> `转账` and
    `帳單`/`賬單` -> `账单`, and repairs ASR mixed-language pronoun slipups (`借 me 玩` -> `借我玩`).
    """
    if not text:
        return text
    out = _CJK_WEDGED_EN_ME_RE.sub("我", text)
    for trad_phrase, simp_phrase in _TRAD_TO_SIMP_PHRASES:
        if trad_phrase in out:
            out = out.replace(trad_phrase, simp_phrase)
    return out.translate(_TRAD_TO_SIMP_TRANS)


def strip_leading_wake_word(text: str) -> str:
    """Strip leading wake-word salutations and ASR wake-word typos (`艾丘比特，`, `诶丘比特，`)."""
    if not text:
        return text
    cleaned = text.strip()
    stripped = _LEADING_WAKE_WORD_RE.sub("", cleaned, count=1).strip()
    return stripped if stripped else cleaned


def gate_dead_silence_pcm(
    pcm16_16khz: bytes,
    *,
    aggressiveness: int = 2,
    sample_rate: int = 16000,
) -> bool:
    """Return `True` if 16-bit mono PCM audio is dead silence across 20ms frames (`<0.2 ms`).

    Instantiates a fresh `webrtcvad.Vad` per call to guarantee zero cross-utterance GMM hangover.
    """
    effective_rate = sample_rate if sample_rate in _SUPPORTED_VAD_SAMPLE_RATES else 16000
    frame_bytes = (effective_rate * 20 // 1000) * 2  # 640 bytes for 20ms @ 16kHz PCM16
    if len(pcm16_16khz) < frame_bytes:
        return True

    clamped_mode = min(3, max(0, int(aggressiveness)))
    vad = webrtcvad.Vad(clamped_mode)

    total_frames = len(pcm16_16khz) // frame_bytes
    speech_frames = 0
    min_required_speech = max(1, total_frames // 50)  # >= 2% voiced frames (1 frame under 1s)

    for idx in range(total_frames):
        offset = idx * frame_bytes
        frame = pcm16_16khz[offset : offset + frame_bytes]
        if vad.is_speech(frame, effective_rate):
            speech_frames += 1
            if speech_frames >= min_required_speech:
                return False
    return True


def decide_voice_fusion_mode(
    *,
    client_transcript: str | None,
    user_edited_transcript: bool,
    has_audio_bytes: bool,
) -> VoiceFusionMode:
    """Decide whether to preserve user-edited text without cloud ASR, run cloud ASR, or use text."""
    has_non_empty_text = bool(client_transcript and client_transcript.strip())
    if user_edited_transcript and has_non_empty_text:
        return "skip_cloud_asr_keep_edited"
    if has_audio_bytes:
        return "cloud_asr_primary"
    return "text_only"


def _split_tone3(syllable: str) -> tuple[str, str]:
    s = syllable.strip().lower()
    if s and s[-1].isdigit():
        return s[:-1], s[-1]
    return s, "0"


def _fuzzy_southern_syllable(base: str) -> str:
    """Normalize southern-accent Mandarin initial/final confusions (`zh/z, ch/c, sh/s, n/l, in/ing, en/eng, an/ang`)."""
    s = base
    if s.startswith("zh"):
        s = "z" + s[2:]
    elif s.startswith("ch"):
        s = "c" + s[2:]
    elif s.startswith("sh"):
        s = "s" + s[2:]
    elif s.startswith("n") and len(s) > 1 and s[1] in "aeiouüv":
        s = "l" + s[1:]

    if s.endswith("ing"):
        s = s[:-3] + "in"
    elif s.endswith("eng"):
        s = s[:-3] + "en"
    elif s.endswith("ang"):
        s = s[:-3] + "an"
    return s


def _phrase_syllables(phrase: str) -> list[tuple[str, str, str]]:
    """Return `[(raw_base, fuzzy_base, tone), ...]` aligned 1:1 with `phrase` characters."""
    py_list = pinyin(phrase, style=Style.TONE3, errors="default")
    result: list[tuple[str, str, str]] = []
    for idx, ch in enumerate(phrase):
        raw_py = py_list[idx][0] if idx < len(py_list) and py_list[idx] else ch
        base, tone = _split_tone3(raw_py)
        result.append((base, _fuzzy_southern_syllable(base), tone))
    return result


def _syllable_edit_cost(
    src: tuple[str, str, str],
    dst: tuple[str, str, str],
) -> float:
    src_base, src_fuzzy, src_tone = src
    dst_base, dst_fuzzy, dst_tone = dst
    if src_fuzzy != dst_fuzzy:
        return 1.0
    tone_penalty = 0.0 if src_tone == dst_tone else (0.05 if "0" in (src_tone, dst_tone) else 0.15)
    fuzzy_penalty = 0.0 if src_base == dst_base else 0.20
    return fuzzy_penalty + tone_penalty


def correct_contact_homophones(text: str, roster_names: Sequence[str]) -> str:
    """Clean-room `CapsWriter-Offline` (`MIT`) `PhonemeCorrector` for ASR contact names.

    Replaces homophone/southern-accent misrecognitions (`"陈宇" -> "陈屿"`, `"蛮子" -> "满子"`)
    while protecting standard Chinese multi-char vocabulary via read-only `rjieba.tag()`.
    """
    if not text or not roster_names:
        return text

    unique_names: list[str] = []
    seen: set[str] = set()
    for raw_name in roster_names:
        cleaned = (raw_name or "").strip()
        if 2 <= len(cleaned) <= 4 and _CJK_CHAR_RE.match(cleaned) and cleaned not in seen:
            seen.add(cleaned)
            unique_names.append(cleaned)

    if not unique_names:
        return text

    roster_set = set(unique_names)
    roster_phonemes: list[tuple[str, list[tuple[str, str, str]]]] = [
        (name, _phrase_syllables(name)) for name in sorted(unique_names, key=len, reverse=True)
    ]

    # Build read-only POS & boundary map so we never slice inside >=3-char common idioms/words
    tagged_tokens = _READONLY_JIEBA.tag(text)
    pos_by_span: dict[tuple[int, int], str] = {}
    protected_interior_indices: set[int] = set()
    cursor = 0
    for word, pos in tagged_tokens:
        start = cursor
        end = cursor + len(word)
        cursor = end
        pos_by_span[(start, end)] = pos
        if len(word) >= 3 and not pos.startswith("nr"):
            for interior_idx in range(start + 1, end):
                protected_interior_indices.add(interior_idx)

    text_syllables = _phrase_syllables(text)
    n_chars = len(text)
    out_parts: list[str] = []
    i = 0

    while i < n_chars:
        replaced = False
        for target_len in (4, 3, 2):
            end_i = i + target_len
            if end_i > n_chars:
                continue
            if i in protected_interior_indices or (
                end_i < n_chars and end_i in protected_interior_indices
            ):
                continue

            span_str = text[i:end_i]
            if not _CJK_CHAR_RE.match(span_str):
                continue
            if span_str in roster_set:
                out_parts.append(span_str)
                i = end_i
                replaced = True
                break
            if span_str in _PROTECTED_COMMON_WORDS:
                continue

            span_pos = pos_by_span.get((i, end_i), "")
            is_person_pos = span_pos.startswith("nr")

            best_name: str | None = None
            best_score = 1.0
            tie_conflict = False

            for cand_name, cand_phonemes in roster_phonemes:
                if len(cand_name) != target_len:
                    continue
                costs = [
                    _syllable_edit_cost(text_syllables[i + k], cand_phonemes[k])
                    for k in range(target_len)
                ]
                if any(c >= 1.0 for c in costs):
                    continue
                avg_cost = sum(costs) / target_len
                if avg_cost > 0.28:
                    continue

                char_overlap = sum(1 for a, b in zip(span_str, cand_name, strict=True) if a == b)
                has_name_anchor = (
                    is_person_pos
                    or char_overlap >= 1
                    or span_str[0] in _PERSON_SURNAME_OR_PREFIX_CHARS
                )
                if not has_name_anchor:
                    continue

                if (
                    abs(avg_cost - best_score) < 1e-6
                    and best_name is not None
                    and best_name != cand_name
                ):
                    tie_conflict = True
                elif avg_cost < best_score:
                    best_score = avg_cost
                    best_name = cand_name
                    tie_conflict = False

            if best_name is not None and not tie_conflict:
                out_parts.append(best_name)
                i = end_i
                replaced = True
                break

        if not replaced:
            out_parts.append(text[i])
            i += 1

    return "".join(out_parts)


def _norm_for_overlap(s: str) -> str:
    return _NORM_ALNUM_CJK_RE.sub("", (s or "").lower())


def _char_bigrams(s: str) -> set[str]:
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def align_splits_to_audio_segments(
    split_texts: Sequence[str],
    segments: Sequence[tuple[int, int, str]],
) -> list[tuple[int, int]]:
    """Map split sub-record texts to `(audio_start_ms, audio_end_ms)` spans."""
    if not split_texts:
        return []
    if not segments:
        return [(0, 0) for _ in split_texts]

    norm_segments: list[tuple[int, int, str, set[str]]] = []
    for raw_start, raw_end, seg_text in segments:
        s_ms = max(0, int(raw_start))
        e_ms = max(s_ms, int(raw_end))
        n_txt = _norm_for_overlap(seg_text)
        norm_segments.append((s_ms, e_ms, n_txt, _char_bigrams(n_txt)))

    total_start = norm_segments[0][0]
    total_end = max(s[1] for s in norm_segments)
    total_dur = max(0, total_end - total_start)

    aligned: list[tuple[int, int]] = []
    n_splits = len(split_texts)

    for idx, split_text in enumerate(split_texts):
        clauses = [
            _norm_for_overlap(part)
            for part in re.split(r"[；;。！？!?\n]+", split_text or "")
            if _norm_for_overlap(part)
        ]
        matched_spans: list[tuple[int, int]] = []
        best_single: tuple[float, int, int] = (0.0, 0, 0)

        for s_ms, e_ms, seg_norm, seg_bigrams in norm_segments:
            if not seg_norm:
                continue
            strong_hit = False
            max_clause_score = 0.0
            for cl in clauses:
                if len(cl) >= 2 and (cl in seg_norm or seg_norm in cl):
                    strong_hit = True
                    max_clause_score = 1.0
                    break
                cl_bigrams = _char_bigrams(cl)
                if cl_bigrams and seg_bigrams:
                    recall = len(cl_bigrams & seg_bigrams) / len(cl_bigrams)
                    if recall >= 0.50:
                        strong_hit = True
                    if recall > max_clause_score:
                        max_clause_score = recall
            if strong_hit:
                matched_spans.append((s_ms, e_ms))
            if max_clause_score > best_single[0]:
                best_single = (max_clause_score, s_ms, e_ms)

        if matched_spans:
            aligned.append((min(sp[0] for sp in matched_spans), max(sp[1] for sp in matched_spans)))
        elif best_single[0] > 0.0:
            aligned.append((best_single[1], best_single[2]))
        else:
            p_start = total_start + (total_dur * idx) // n_splits
            p_end = total_start + (total_dur * (idx + 1)) // n_splits
            aligned.append((p_start, max(p_start, p_end)))

    return aligned


def classify_due_certainty(
    text: str,
    *,
    parsed_due_at: datetime | None,
    pleasantry_prob: float = 0.0,
) -> DueCertainty:
    """Clean-room `BasedHardware/omi` (`MIT`) `due_certainty` classifier."""
    cleaned = (text or "").strip()
    if not cleaned:
        return "social_pleasantry"

    has_vague_cue = any(pat.search(cleaned) is not None for pat in _VAGUE_PLEASANTRY_PATTERNS)
    if parsed_due_at is None:
        return "social_pleasantry" if (has_vague_cue or pleasantry_prob >= 0.50) else "tentative"

    if pleasantry_prob >= 0.85 and has_vague_cue:
        return "social_pleasantry"

    # Guard against upstream LLM hallucinating a fallback tomorrow date on pure `"改天请你吃饭哈"`
    if has_vague_cue:
        re_verified = resolve_chinese_colloquial_time(cleaned, reference_now=parsed_due_at)
        has_explicit_digits = bool(re.search(r"\d{1,2}[-/.月]\d{1,2}|(?:农历|阴历)", cleaned))
        if re_verified is None and not has_explicit_digits:
            return "social_pleasantry"

    return "confirmed"


def is_actionable_commitment(
    text: str,
    *,
    parsed_due_at: datetime | None,
    pleasantry_prob: float = 0.0,
) -> bool:
    """Return `True` iff commitment has a concrete temporal anchor and is not a social pleasantry."""
    if parsed_due_at is None:
        return False
    return (
        classify_due_certainty(
            text,
            parsed_due_at=parsed_due_at,
            pleasantry_prob=pleasantry_prob,
        )
        == "confirmed"
    )
