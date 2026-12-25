"""Phase A Playwright multi-skin chat & documentary receipt renderer + portrait-free photo pairer.

Renders:
- `V1_chat_screenshot` (`880` WebP across `wechat_light`, `wechat_dark`, `xhs_dm`, `imessage`,
  single & 3-6 person group chats, `「引用」` reply blocks, `[转账]` transfer cards, and system
  noise pills) with 100% deterministic `ScreenshotParseOutput` ground truth;
- `V3_receipt_ticket` (`440` WebP across `transfer_receipt`, `utility_bill`,
  `allergy_delivery_slip`, `ticket_stub` composited with `cord-v2` paper crease/lighting/perspective
  jitter) with exact `RenderGroundTruth`;
- `V2_lifestyle_photo` (`660` WebP portrait-free lifestyle photos paired with Xiaohongshu/Qilin
  youth friendship back-notes: `70%` captioned, `30%` bare, `15%` `Tier.SILVER` negative targets).

Enforces the Life-Recording First directive (`>= 75-80%` authentic youth friendship life stories,
`<= 15-20%` auxiliary memos) and `Qwen3-VL` native resolution bounds (`16384 <= w*h <= 786432`).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import hashlib
import html
import io
import math
import os
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_DNS, UUID, uuid5

from ml.prearchive.schemas import (
    DEFAULT_RAW_SEEDS_DIR,
    LicenseTierLiteral,
    NormalizedSeedRecord,
    PreArchiveCandidate,
    RenderGroundTruth,
    SplitLiteral,
    TargetTaskLiteral,
)
from ml.prearchive.verifiers import (
    BenchmarkLeakageBlocker,
    NgramDeduplicator,
    assign_split_by_origin_id,
    validate_prearchive_source_provenance,
)
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter
from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright
from pydantic import BaseModel, ConfigDict

from mindweave.ai.schemas.contracts import (
    ImageKindLiteral,
    KnownPersonRef,
    ScreenshotBubble,
    ScreenshotParseOutput,
)
from mindweave.modules.capture.domain.screenshot_rules import (
    is_system_noise_bubble,
    strip_wechat_quoted_blocks,
)
from mindweave.shared.enums import SourceSpeaker, Tier

MIN_IMAGE_PIXELS = 16_384
MAX_IMAGE_PIXELS = 786_432

DEFAULT_RENDERED_ASSETS_DIR = Path(
    os.environ.get(
        "MW_PREARCHIVE_RENDER_DIR",
        str(DEFAULT_RAW_SEEDS_DIR.parent / "rendered_assets"),
    )
)

ChatSkinLiteral = Literal["wechat_light", "wechat_dark", "xhs_dm", "imessage"]
ReceiptKindLiteral = Literal[
    "transfer_receipt",
    "utility_bill",
    "allergy_delivery_slip",
    "ticket_stub",
]

CHAT_SKINS: tuple[ChatSkinLiteral, ...] = (
    "wechat_light",
    "wechat_dark",
    "xhs_dm",
    "imessage",
)
RECEIPT_KINDS: tuple[ReceiptKindLiteral, ...] = (
    "transfer_receipt",
    "utility_bill",
    "allergy_delivery_slip",
    "ticket_stub",
)

DEFAULT_V1_SPLIT_COUNTS: dict[SplitLiteral, int] = {
    "train": 720,
    "val": 80,
    "holdout": 80,
}
DEFAULT_V2_SPLIT_COUNTS: dict[SplitLiteral, int] = {
    "train": 540,
    "val": 60,
    "holdout": 60,
}
DEFAULT_V3_SPLIT_COUNTS: dict[SplitLiteral, int] = {
    "train": 360,
    "val": 40,
    "holdout": 40,
}

CJK_FONT_STACK_SANS = (
    '"Noto Sans CJK SC", "WenQuanYi Zen Hei", "PingFang SC", "Microsoft YaHei", sans-serif'
)
CJK_FONT_STACK_SERIF = '"Noto Serif CJK SC", "Noto Sans CJK SC", "WenQuanYi Zen Hei", serif'

# 120+ distinct young adult names (< 1.0% single-name frequency across 4,700 samples)
_SURNAMES: tuple[str, ...] = (
    "陈",
    "林",
    "苏",
    "周",
    "沈",
    "陆",
    "程",
    "许",
    "宋",
    "顾",
    "江",
    "温",
    "梁",
    "秦",
    "唐",
    "方",
    "叶",
    "赵",
    "韩",
    "贺",
    "孟",
    "谢",
    "黎",
    "裴",
)
_GIVEN_NAMES: tuple[str, ...] = (
    "屿",
    "知微",
    "予安",
    "清禾",
    "嘉树",
    "逾白",
)
YOUTH_CONTACT_NAMES: tuple[str, ...] = tuple(f"{s}{g}" for s in _SURNAMES for g in _GIVEN_NAMES)

_GROUP_CHAT_TITLES: tuple[str, ...] = (
    "周末Livehouse搭子",
    "402合租日常群",
    "川西看雪小分队",
    "夜骑亮马河分舵",
    "毕业旅行策划组",
    "胡同探店特种兵",
    "周五羽毛球局",
    "独立影展拼票群",
    "露营煮茶小队",
    "深夜食堂烧烤组",
)

_LIFE_VENUES: tuple[str, ...] = (
    "亮马河畔步道",
    "五道口胡同小馆",
    "成都东郊记忆剧场",
    "杭州满觉陇桂花坡",
    "上海新华路梧桐街",
    "重庆观音桥天台老店",
    "广州东山口红砖书屋",
    "深圳湾海风草坪",
    "南京颐和路露台",
    "武汉粮道街夜市摊",
    "苏州平江路评弹茶室",
    "厦门沙坡尾海边栈道",
    "西安南门城墙民谣吧",
    "长沙湘江边吹风台阶",
    "大理洱海生态廊道",
    "青岛小麦岛日落草坡",
    "昆明翠湖水杉小径",
    "天津五大道旧书摊",
    "福州烟台山江景平台",
    "珠海情侣路灯塔下",
    "沈阳浑河晚风市集",
    "贵阳青云市集小吃街",
    "宁波老外滩石板路",
)  # 23

_LIFE_ACTIVITIES: tuple[str, ...] = (
    "听完独立乐队巡演返场安可",
    "收拾完搬家纸箱摆好整排黑胶唱片",
    "骑共享单车追了半小时橘粉色晚霞",
    "蹲在路边分食刚出炉的糖炒栗子和烤红薯",
    "逛完复古胶片展顺便印了四格拍立得",
    "在阳台折叠桌支起铜锅涮番茄肥牛",
    "打完两小时双打羽毛球坐台阶喝冰汽水",
    "冒着细雨去接刚领养的小橘猫回出租屋",
    "拼完两千片星空拼图去巷口喝热豆浆",
    "陪刚答辩完的老友沿江散步聊宿舍往事",
    "坐绿皮慢车进山徒步捡松果看云海",
    "在合租客厅拉起幕布重温老港片",
    "逛周末旧物跳蚤市场淘到绝版胶片机",
    "夜跑五公里后在便利店窗边吃关东煮",
    "窝在排练室练了一下午木吉他指弹",
    "去植物园温室拍热带蕨类和光影",
    "在天台支起卡式炉煮热苹果肉桂茶",
    "排了四十分钟队买到刚出炉的海盐可颂",
    "在江边草地放风筝直到路灯全亮起来",
)  # 19

_LIFE_DETAILS: tuple[str, ...] = (
    "风里全是桂花甜香，把这周攒的疲惫全吹散了",
    "老板热情送了一小碟现炸酥肉，烟火气十足",
    "全场亮起手机闪光灯合唱慢歌，眼眶都有点发热",
    "踩点赶上末班地铁，耳机一人分一只听完新专",
    "抓拍虽然有点晃动模糊，但表情特别松弛自然",
    "临走跟店门口晒太阳的胖狸花猫玩了半天",
    "大伙约好等今年第一场初雪再原班人马重聚",
    "聊起刚毕业合租时的囧事，笑得眼泪都快出来了",
    "街角卖花阿姨还送了我们两支带着露水的小雏菊",
    "录下来的海浪和晚风白噪音听着特别治愈安心",
    "顺手在明信片背面盖了纪念章塞进手帐本夹层",
    "抬头刚好撞见双彩虹横在楼顶，运气简直爆棚",
    "把洗出来的胶片挂在窗帘绳上晾干，满满成就感",
    "喝着热汤看窗外雾气蒙蒙，觉得平淡日常真好",
    "回家路上买到最后一盒热乎桂花糕，甜度刚刚好",
    "两个人并排坐在长椅上不说话也觉得特别自在",
    "把纪念票根好好收进铁盒里留作年度回忆",
)  # 17

_CHAT_OPEN_FRAMES: tuple[str, ...] = (
    "刚翻手机相册看到咱们在{venue}{act}那组照片，越看越喜欢",
    "今天下班路过{venue}，一下就想起上次一起{act}的晚上了",
    "我刚把在{venue}{act}拍的胶片扫出来了，色彩绝美",
    "哈哈你看群相册没，上次在{venue}{act}的花絮太搞笑了",
    "这周忙得团团转，全靠回味咱俩在{venue}{act}续命",
    "刚才听歌随机到那首曲子，瞬间梦回{venue}{act}现场",
    "给你看我桌面新摆件，就是上次去{venue}{act}淘回来的",
    "今晚风好舒服呀，感觉跟那次在{venue}{act}的天气一模一样",
    "整理抽屉翻出{venue}的纪念贴纸，那天{act}真的好开心",
    "刚跟室友夸了半天{venue}，上次咱们去{act}真是选对地方了",
    "你猜我今天在{venue}偶遇谁了？就是上次{act}碰到那只小狗",
    "刚剪完一支三十秒Vlog，把{venue}{act}的片段放进片头啦",
    "翻备忘录看到上次在{venue}{act}记的歌单，首首都好听",
)  # 13

_CHAT_REPLY_FRAMES: tuple[str, ...] = (
    "天呐快发原图给我！{detail}",
    "哈哈哈我也记得超清楚，{detail}",
    "真的太怀念了，{detail}",
    "那一晚简直年度最佳记忆，{detail}",
    "我昨天还跟家里人提起这事呢，{detail}",
    "必须收藏进年度精选相册，{detail}",
    "现在想起来嘴角都忍不住上扬，{detail}",
    "当时就觉得那趟出门太值了，{detail}",
    "太有默契了我刚才也在翻那天照片，{detail}",
    "那种松弛感真的很难得，{detail}",
    "完全同感，每次回想起来都觉得心里暖洋洋的，{detail}",
)  # 11

_CHAT_GROUP_FRAMES: tuple[str, ...] = (
    "举手认证！那天在{venue}的氛围感确实封神了",
    "我已经把现场录音存网盘了，随时可以重温",
    "下次再去{venue}记得提前喊我，上次合照还在我相机里",
    "哈哈我手机里还有你们当时笑场的三连拍表情包",
    "说起来{venue}旁边那家小店的热饮也超赞",
    "算我一个，那晚回来我睡得特别香",
    "刚给你们点完赞，构图很有电影截图质感",
)  # 7

_CHAT_CLOSE_FRAMES: tuple[str, ...] = (
    "原片传好啦，第{pic_n}张光影绝了，我已经换作锁屏",
    "妥，等这阵子忙完咱们再找个晴天出门溜达，先把第{pic_n}张洗出来",
    "收到！第{pic_n}张神态抓得最好，回头印成书签送你",
    "哈哈第{pic_n}张必须加进手帐本，今晚可以做个好梦啦",
    "刚存进收藏夹，第{pic_n}张背影很有故事感，早点休息哈",
    "链接收好咯，第{pic_n}张笑得最灿烂，晚安好梦",
    "太棒了第{pic_n}张色调超温柔，明天带去工位当桌面日历",
    "我把第{pic_n}张拼成拍立得边框了，下次见面带给你",
    "给第{pic_n}张配了段胶片字幕发朋友圈，大家都问在哪拍的",
)  # 9

_ALLERGY_ITEMS: tuple[tuple[str, str], ...] = (
    ("花生", "严重花生过敏，底料与蘸水切勿放花生碎"),
    ("海鲜", "海鲜甲壳类过敏，汤底免虾皮蚝油"),
    ("香菜", "免香菜免折耳根，汤面不要撒香菜末"),
    ("芒果", "芒果严重过敏，切果盘请更换清洗刀具"),
    ("乳糖", "乳糖不耐受，鲜奶请全部替换为燕麦奶"),
    ("芝麻", "芝麻酱过敏，干碟与拌料严禁加芝麻"),
    ("酒精", "酒精过敏正服头孢，甜品切勿加朗姆酒"),
    ("芹菜", "对西芹与香芹过敏，配菜请全部剔除芹菜"),
)

_TICKET_SHOWS: tuple[tuple[str, str, float], ...] = (
    ("棱镜乐队秋季剧场巡演", "成都东郊记忆演艺中心", 280.00),
    ("声音玩具冬日不插电专场", "上海万代南梦宫梦想剧场", 260.00),
    ("青年独立电影周闭幕展映", "北京百老汇电影中心1号厅", 85.00),
    ("印象派光影艺术特展双人联票", "西岸美术馆B1展厅", 168.00),
    ("中国铁路12306 D1924次 二等座", "杭州东站 -> 黄山北站", 118.50),
    ("中国铁路12306 G2189次 二等座", "成都东站 -> 乐山站", 54.00),
    ("孟京辉先锋话剧晚场演出票", "鼓楼西剧场A区7排", 220.00),
    ("草莓音乐节单日早鸟通行票", "广州南沙音乐秀场", 359.00),
    ("落日飞车巡演限定站站席票", "深圳HOU Live春笋店", 320.00),
    ("国家话剧院经典复排晚场票", "先锋剧场二层3排", 180.00),
    ("中国铁路12306 G7325次 二等座", "上海虹桥 -> 嘉兴南站", 44.50),
    ("胶片摄影百年文献展纪念票", "UCCA尤伦斯艺术中心", 128.00),
)

_UTILITY_TITLES: tuple[tuple[str, str], ...] = (
    ("国网居民生活电费电子账单", "长宁区新华路弄堂402室"),
    ("城市自来水合租双月水费单", "海淀区学院路花园3号楼601"),
    ("民用管道燃气生活缴费回执", "武侯区玉林西路小区2栋503"),
    ("千兆宽带合租包季续费凭证", "南山区科技园公寓1104室"),
    ("居民阶梯峰谷电费结算清单", "鼓楼区汉口西路老洋房201"),
    ("物业垃圾清运及公摊水电单", "天河区六运小区7栋302"),
)

_AVATAR_COLORS: tuple[str, ...] = (
    "#4A7C9D",
    "#D97757",
    "#5E8C6A",
    "#8C6A9D",
    "#B8863B",
    "#4D8B86",
    "#A85C68",
    "#5B6E99",
)


class RenderedAssetsManifest(BaseModel):
    """Summary manifest emitted by `ml/prearchive/render_multimodal_assets.py`."""

    model_config = ConfigDict(extra="forbid")

    generated_at_utc: str
    seeds_dir: str
    out_dir: str
    detected_cjk_fonts: list[str]
    chrome_executable: str
    v1_count: int
    v2_count: int
    v3_count: int
    total_webp_images: int
    counts_by_split: dict[SplitLiteral, dict[str, int]]
    pixel_bounds_verified: bool


@dataclass(frozen=True, slots=True)
class _VisualChatTurn:
    """Single visual element rendered inside a Playwright chat screenshot."""

    kind: Literal["bubble", "system_noise"]
    speaker: SourceSpeaker = SourceSpeaker.TARGET_PERSON
    speaker_label: str = ""
    clean_text: str = ""
    quote_block: str = ""
    is_transfer_card: bool = False
    transfer_amount_str: str = ""


def verify_cjk_fonts_available() -> list[str]:
    """Verify via `fc-list :lang=zh` that CJK fonts are installed so zero tofu boxes render."""
    fc_list_bin = shutil.which("fc-list") or "/usr/bin/fc-list"
    try:
        proc = subprocess.run(
            [fc_list_bin, ":lang=zh", "family"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "fontconfig `fc-list` not found; cannot verify CJK font availability."
        ) from exc

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        raise RuntimeError(
            "No CJK (lang=zh) fonts detected by `fc-list :lang=zh`; refusing to render tofu boxes."
        )

    families: set[str] = set()
    for line in raw_out.splitlines():
        cleaned = line.lstrip(":").strip()
        for part in cleaned.split(","):
            fam = part.strip()
            if fam:
                families.add(fam)
    if not families:
        raise RuntimeError("Parsed zero valid CJK font family names from `fc-list :lang=zh`.")
    return sorted(families)


def resolve_chrome_executable() -> str | None:
    """Return preinstalled `/usr/bin/google-chrome` when available, else None (Playwright default)."""
    env_override = os.environ.get("MW_CHROME_EXECUTABLE", "").strip()
    if env_override and Path(env_override).exists():
        return env_override
    system_chrome = Path("/usr/bin/google-chrome")
    if system_chrome.exists():
        return str(system_chrome)
    return None


class PlaywrightRenderPool:
    """Reusable Chromium page pool (`asyncio.Semaphore`) for high-throughput WebP rendering."""

    def __init__(self, concurrency: int = 12) -> None:
        self.concurrency = max(1, concurrency)
        self._sem = asyncio.Semaphore(self.concurrency)
        self._page_queue: asyncio.Queue[Page] = asyncio.Queue()
        self._pages: list[Page] = []
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self.chrome_executable = resolve_chrome_executable()

    async def __aenter__(self) -> PlaywrightRenderPool:
        self._playwright = await async_playwright().start()
        launch_kwargs: dict[str, Any] = {
            "headless": True,
            "args": [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--font-render-hinting=none",
            ],
        }
        if self.chrome_executable is not None:
            launch_kwargs["executable_path"] = self.chrome_executable
        self._browser = await self._playwright.chromium.launch(**launch_kwargs)
        self._context = await self._browser.new_context(
            viewport={"width": 480, "height": 960},
            device_scale_factor=1,
            locale="zh-CN",
        )
        for _ in range(self.concurrency):
            page = await self._context.new_page()
            self._pages.append(page)
            self._page_queue.put_nowait(page)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: Any,
    ) -> None:
        for page in self._pages:
            with contextlib.suppress(Exception):
                await page.close()
        self._pages.clear()
        if self._context is not None:
            with contextlib.suppress(Exception):
                await self._context.close()
            self._context = None
        if self._browser is not None:
            with contextlib.suppress(Exception):
                await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            with contextlib.suppress(Exception):
                await self._playwright.stop()
            self._playwright = None

    async def render_html_to_png(self, html_doc: str, *, width: int = 480) -> bytes:
        async with self._sem:
            page = await self._page_queue.get()
            try:
                vp = page.viewport_size
                if vp is None or vp.get("width") != width:
                    await page.set_viewport_size({"width": width, "height": 960})
                await page.set_content(html_doc, wait_until="domcontentloaded")
                return await page.locator("#capture-root").screenshot(type="png")
            finally:
                self._page_queue.put_nowait(page)


def encode_verified_webp(raw_img_bytes: bytes, *, quality: int = 88) -> tuple[bytes, int, int]:
    """Ensure `16384 <= width * height <= 786432` and valid `RIFF....WEBP` bytes."""
    with Image.open(io.BytesIO(raw_img_bytes)) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        pixels = w * h
        if pixels > MAX_IMAGE_PIXELS:
            scale = math.sqrt((MAX_IMAGE_PIXELS - 1024) / float(pixels))
            new_w = max(64, int(w * scale))
            new_h = max(64, int(h * scale))
            while new_w * new_h > MAX_IMAGE_PIXELS:
                new_h -= 1
            rgb = rgb.resize((new_w, new_h), resample=Image.Resampling.LANCZOS)
        elif pixels < MIN_IMAGE_PIXELS:
            scale = math.sqrt((MIN_IMAGE_PIXELS + 512) / float(pixels))
            new_w = max(128, math.ceil(w * scale))
            new_h = max(128, math.ceil(h * scale))
            rgb = rgb.resize((new_w, new_h), resample=Image.Resampling.BICUBIC)

        final_w, final_h = rgb.size
        assert MIN_IMAGE_PIXELS <= final_w * final_h <= MAX_IMAGE_PIXELS
        out = io.BytesIO()
        rgb.save(out, format="WEBP", quality=quality, method=4)
        webp_bytes = out.getvalue()

    if len(webp_bytes) < 16 or webp_bytes[:4] != b"RIFF" or webp_bytes[8:12] != b"WEBP":
        raise RuntimeError("Encoded image failed RIFF....WEBP header verification")
    return webp_bytes, final_w, final_h


def mint_split_locked_origin_id(prefix: str, target_split: SplitLiteral, index: int) -> str:
    """Deterministically mint a synthetic `origin_id` hashing strictly into `target_split`."""
    nonce = 0
    while True:
        candidate = f"{prefix}:{target_split}_{index}_{nonce}"
        if assign_split_by_origin_id(candidate) == target_split:
            return candidate
        nonce += 1


def make_known_person(
    split: SplitLiteral,
    name: str,
    *,
    tier: Tier = Tier.GOLD,
    aliases: Sequence[str] = (),
    role_tag: str = "好友",
    disambig_slot: int = 0,
) -> KnownPersonRef:
    person_uuid: UUID = uuid5(
        NAMESPACE_DNS,
        f"mindweave.prearchive.{split}.{name}.{tier.value}.{disambig_slot}",
    )
    return KnownPersonRef(
        person_id=person_uuid,
        display_name=name,
        aliases=list(aliases),
        tier=tier,
        role_tag=role_tag,
    )


def load_split_seeds(seeds_dir: Path) -> dict[SplitLiteral, list[NormalizedSeedRecord]]:
    """Load `seeds_{train,val,holdout}.jsonl` produced by Task 3 (`download_sources.py`)."""
    loaded: dict[SplitLiteral, list[NormalizedSeedRecord]] = {
        "train": [],
        "val": [],
        "holdout": [],
    }
    for split in ("train", "val", "holdout"):
        path = seeds_dir / f"seeds_{split}.jsonl"
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            rec = NormalizedSeedRecord.model_validate_json(stripped)
            if assign_split_by_origin_id(rec.origin_id) == split:
                validate_prearchive_source_provenance(rec.source_dataset)
                loaded[split].append(rec)
    return loaded


def _clean_dialogue_utterance(raw: str) -> str:
    text = re.sub(r"^\s*[^:：\n]{1,12}[：:]\s*", "", (raw or "").strip())
    text = strip_wechat_quoted_blocks(text).strip()
    text = re.sub(r"\s+", " ", text)
    if len(text) > 84:
        text = text[:82].rstrip("，,、 ") + "。"
    return text


def _format_v1_transcript(bubbles: Sequence[ScreenshotBubble]) -> str:
    lines: list[str] = []
    for b in bubbles:
        txt = strip_wechat_quoted_blocks(b.text).strip()
        if not txt or is_system_noise_bubble(txt):
            continue
        if b.speaker is SourceSpeaker.USER_SELF:
            lines.append(f"[RIGHT_BUBBLE/我]: {txt}")
        elif b.speaker is SourceSpeaker.TARGET_PERSON:
            lines.append(f"[LEFT_BUBBLE/{b.speaker_label or '对方'}]: {txt}")
        else:
            lines.append(f"[GROUP_BUBBLE/{b.speaker_label or '群成员'}]: {txt}")
    return "\n".join(lines)


def _avatar_color_for(label: str) -> str:
    digest = hashlib.md5(label.encode("utf-8"), usedforsecurity=False).digest()
    return _AVATAR_COLORS[digest[0] % len(_AVATAR_COLORS)]


def _build_chat_html(
    *,
    skin: ChatSkinLiteral,
    header_title: str,
    is_group_chat: bool,
    clock_str: str,
    battery_pct: int,
    turns: Sequence[_VisualChatTurn],
) -> str:
    if skin == "wechat_light":
        bg, nav_bg, nav_fg = "#EDEDED", "#EDEDED", "#181818"
        left_bg, left_fg = "#FFFFFF", "#191919"
        right_bg, right_fg = "#95EC69", "#111111"
        sys_fg, quote_bg, quote_fg = "#888888", "#E1E1E1", "#555555"
        radius = "7px"
    elif skin == "wechat_dark":
        bg, nav_bg, nav_fg = "#111111", "#191919", "#E6E6E6"
        left_bg, left_fg = "#2C2C2C", "#EAEAEA"
        right_bg, right_fg = "#2BA245", "#0B0B0B"
        sys_fg, quote_bg, quote_fg = "#7A7A7A", "#222222", "#A6A6A6"
        radius = "7px"
    elif skin == "xhs_dm":
        bg, nav_bg, nav_fg = "#F6F7F9", "#FFFFFF", "#222222"
        left_bg, left_fg = "#FFFFFF", "#222222"
        right_bg, right_fg = "#FF2442", "#FFFFFF"
        sys_fg, quote_bg, quote_fg = "#999999", "#ECEEF2", "#5D6066"
        radius = "16px"
    else:  # imessage
        bg, nav_bg, nav_fg = "#FFFFFF", "#F5F5F7", "#111111"
        left_bg, left_fg = "#E9E9EB", "#111111"
        right_bg, right_fg = "#007AFF", "#FFFFFF"
        sys_fg, quote_bg, quote_fg = "#8E8E93", "#F1F1F4", "#636366"
        radius = "18px"

    avatar_radius = "50%" if skin in ("xhs_dm", "imessage") else "5px"
    rows_html: list[str] = []

    for turn in turns:
        if turn.kind == "system_noise":
            rows_html.append(f'<div class="sys-pill">{html.escape(turn.clean_text)}</div>')
            continue

        is_self = turn.speaker is SourceSpeaker.USER_SELF
        lbl = "我" if is_self else (turn.speaker_label or "好友")
        monogram = html.escape(lbl[0])
        av_color = "#3B7A57" if is_self else _avatar_color_for(lbl)
        sender_tag = (
            f'<div class="sender-name">{html.escape(lbl)}</div>'
            if (is_group_chat and not is_self)
            else ""
        )
        if turn.is_transfer_card:
            bubble_inner = (
                '<div class="transfer-card">'
                f'<div class="tf-amt">{html.escape(turn.transfer_amount_str)}</div>'
                f'<div class="tf-note">{html.escape(turn.clean_text)}</div>'
                '<div class="tf-foot">微信转账</div>'
                "</div>"
            )
        else:
            bubble_inner = f'<div class="bubble">{html.escape(turn.clean_text)}</div>'

        quote_html = (
            f'<div class="quote-box">{html.escape(turn.quote_block)}</div>'
            if turn.quote_block
            else ""
        )
        avatar_div = f'<div class="avatar" style="background:{av_color}">{monogram}</div>'
        if is_self:
            rows_html.append(
                f'<div class="msg-row right">'
                f'<div class="col right-col">{bubble_inner}{quote_html}</div>'
                f"{avatar_div}</div>"
            )
        else:
            rows_html.append(
                f'<div class="msg-row left">{avatar_div}'
                f'<div class="col left-col">{sender_tag}{bubble_inner}{quote_html}</div>'
                f"</div>"
            )

    extra_footer = '<div class="imsg-read">已读</div>' if skin == "imessage" else ""
    badge = (
        '<span class="xhs-follow">已互关</span>'
        if skin == "xhs_dm"
        else '<span class="nav-more">···</span>'
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 460px;
    background: {bg};
    font-family: {CJK_FONT_STACK_SANS};
    -webkit-font-smoothing: antialiased;
  }}
  #capture-root {{
    width: 460px;
    background: {bg};
    color: {nav_fg};
    padding-bottom: 14px;
  }}
  .status-bar {{
    display: flex;
    justify-content: space-between;
    padding: 6px 16px 4px;
    font-size: 12px;
    font-weight: 600;
    background: {nav_bg};
    color: {nav_fg};
    opacity: 0.88;
  }}
  .nav-bar {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 8px 14px 10px;
    background: {nav_bg};
    border-bottom: 1px solid rgba(128,128,128,0.16);
    font-size: 16px;
    font-weight: 600;
  }}
  .nav-back {{ font-size: 18px; opacity: 0.85; }}
  .xhs-follow {{
    font-size: 11px;
    padding: 2px 8px;
    border-radius: 10px;
    border: 1px solid #FF2442;
    color: #FF2442;
  }}
  .chat-body {{
    padding: 12px 12px 8px;
    display: flex;
    flex-direction: column;
    gap: 11px;
  }}
  .sys-pill {{
    align-self: center;
    font-size: 12px;
    color: {sys_fg};
    padding: 2px 8px;
    text-align: center;
  }}
  .msg-row {{
    display: flex;
    align-items: flex-start;
    gap: 9px;
  }}
  .msg-row.right {{ justify-content: flex-end; }}
  .avatar {{
    width: 36px;
    height: 36px;
    border-radius: {avatar_radius};
    color: #FFFFFF;
    font-size: 15px;
    font-weight: 600;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }}
  .col {{
    max-width: 318px;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }}
  .right-col {{ align-items: flex-end; }}
  .left-col {{ align-items: flex-start; }}
  .sender-name {{
    font-size: 12px;
    color: {sys_fg};
    margin-left: 2px;
  }}
  .bubble {{
    padding: 9px 13px;
    font-size: 15px;
    line-height: 1.46;
    border-radius: {radius};
    word-break: break-word;
    box-shadow: 0 1px 1px rgba(0,0,0,0.04);
  }}
  .left-col .bubble {{ background: {left_bg}; color: {left_fg}; }}
  .right-col .bubble {{ background: {right_bg}; color: {right_fg}; }}
  .quote-box {{
    font-size: 12px;
    line-height: 1.38;
    padding: 5px 9px;
    border-radius: 5px;
    background: {quote_bg};
    color: {quote_fg};
    max-width: 300px;
  }}
  .transfer-card {{
    width: 228px;
    background: #FA9D3B;
    color: #FFFFFF;
    border-radius: 7px;
    overflow: hidden;
  }}
  .tf-amt {{
    font-size: 16px;
    font-weight: 700;
    padding: 10px 12px 2px;
  }}
  .tf-note {{
    font-size: 12px;
    padding: 0 12px 8px;
    opacity: 0.95;
  }}
  .tf-foot {{
    background: rgba(255,255,255,0.18);
    font-size: 11px;
    padding: 3px 12px;
  }}
  .imsg-read {{
    text-align: right;
    font-size: 11px;
    color: {sys_fg};
    padding-right: 54px;
  }}
</style>
</head>
<body>
<div id="capture-root">
  <div class="status-bar">
    <span>{html.escape(clock_str)}</span>
    <span>5G · {battery_pct}%</span>
  </div>
  <div class="nav-bar">
    <span class="nav-back">‹</span>
    <span>{html.escape(header_title)}</span>
    {badge}
  </div>
  <div class="chat-body">
    {"".join(rows_html)}
    {extra_footer}
  </div>
</div>
</body>
</html>"""


def _synthesize_v1_scenario(
    *,
    split: SplitLiteral,
    idx: int,
    global_idx: int,
    total_in_split: int,
    dialogue_seeds: Sequence[NormalizedSeedRecord],
    blocker: BenchmarkLeakageBlocker,
    dedup: NgramDeduplicator,
) -> tuple[PreArchiveCandidate, str]:
    skin = CHAT_SKINS[global_idx % len(CHAT_SKINS)]
    pure_life_quota = math.ceil(total_in_split * 0.82)
    is_pure_life = idx < pure_life_quota
    is_group = (global_idx % 10) in (2, 5, 8)

    # Stride 7 is coprime to len(YOUTH_CONTACT_NAMES) == 144
    target_name = YOUTH_CONTACT_NAMES[(global_idx * 7 + 1) % len(YOUTH_CONTACT_NAMES)]
    other_member_a = YOUTH_CONTACT_NAMES[(global_idx * 7 + 17) % len(YOUTH_CONTACT_NAMES)]
    other_member_b = YOUTH_CONTACT_NAMES[(global_idx * 7 + 37) % len(YOUTH_CONTACT_NAMES)]
    target_kp = make_known_person(split, target_name, tier=Tier.GOLD, role_tag="好友")

    seed: NormalizedSeedRecord | None = (
        dialogue_seeds[idx]
        if idx < len(dialogue_seeds)
        else (dialogue_seeds[idx % len(dialogue_seeds)] if dialogue_seeds else None)
    )
    if seed is not None:
        origin_id = f"{seed.origin_id}#v1_{idx:04d}"
        source_dataset = seed.source_dataset
        license_tier = seed.license_tier
    else:
        origin_id = mint_split_locked_origin_id("synth_v1", split, idx)
        source_dataset = "mindweave/playwright_v1_chat"
        license_tier = "permissive"

    hour = 18 + (global_idx % 6)
    minute = (global_idx * 7 + 11) % 60
    clock_str = f"{hour:02d}:{minute:02d}"
    battery_pct = 34 + ((global_idx * 13) % 63)

    base_turns: list[_VisualChatTurn] = [
        _VisualChatTurn(
            kind="system_noise",
            clean_text=f"{(global_idx % 11) + 1}月{(global_idx % 27) + 1}日 {clock_str}",
        ),
    ]
    has_system_noise = True
    has_quote_noise = False
    has_transfer_card = False

    attempt = 0
    while True:
        cur_turns = list(base_turns)
        has_quote_noise = False
        has_transfer_card = False
        step = global_idx + attempt * 29
        venue = _LIFE_VENUES[step % len(_LIFE_VENUES)]  # len 23
        act = _LIFE_ACTIVITIES[step % len(_LIFE_ACTIVITIES)]  # len 19
        detail = _LIFE_DETAILS[step % len(_LIFE_DETAILS)]  # len 17

        if is_pure_life:
            seed_lines: list[str] = []
            if seed is not None and seed.turns and attempt == 0 and idx < len(dialogue_seeds):
                for raw_t in seed.turns[:5]:
                    cleaned = _clean_dialogue_utterance(raw_t)
                    if (
                        len(cleaned) >= 4
                        and not is_system_noise_bubble(cleaned)
                        and not blocker.is_leaked(cleaned)
                    ):
                        seed_lines.append(cleaned)

            if len(seed_lines) >= 3:
                for s_i, line_txt in enumerate(seed_lines[:4]):
                    if s_i == 1:
                        cur_turns.append(
                            _VisualChatTurn(
                                kind="bubble",
                                speaker=SourceSpeaker.USER_SELF,
                                speaker_label="我",
                                clean_text=line_txt,
                            )
                        )
                    elif is_group and s_i == 2:
                        cur_turns.append(
                            _VisualChatTurn(
                                kind="bubble",
                                speaker=SourceSpeaker.UNKNOWN,
                                speaker_label=other_member_a,
                                clean_text=line_txt,
                            )
                        )
                    else:
                        cur_turns.append(
                            _VisualChatTurn(
                                kind="bubble",
                                speaker=SourceSpeaker.TARGET_PERSON,
                                speaker_label=target_name,
                                clean_text=line_txt,
                            )
                        )
            else:
                open_txt = _CHAT_OPEN_FRAMES[step % len(_CHAT_OPEN_FRAMES)].format(
                    venue=venue,
                    act=act,
                )
                reply_txt = _CHAT_REPLY_FRAMES[step % len(_CHAT_REPLY_FRAMES)].format(
                    detail=detail,
                )
                close_txt = _CHAT_CLOSE_FRAMES[step % len(_CHAT_CLOSE_FRAMES)].format(
                    pic_n=(step % 28) + 2,
                )
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.TARGET_PERSON,
                        speaker_label=target_name,
                        clean_text=open_txt,
                    )
                )
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.USER_SELF,
                        speaker_label="我",
                        clean_text=reply_txt,
                    )
                )
                if is_group:
                    grp_txt = _CHAT_GROUP_FRAMES[step % len(_CHAT_GROUP_FRAMES)].format(
                        venue=venue,
                    )
                    cur_turns.append(
                        _VisualChatTurn(
                            kind="bubble",
                            speaker=SourceSpeaker.UNKNOWN,
                            speaker_label=other_member_a,
                            clean_text=grp_txt,
                        )
                    )
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.TARGET_PERSON,
                        speaker_label=target_name,
                        clean_text=close_txt,
                    )
                )

            # Modulus 5 is coprime to len(CHAT_SKINS)==4 -> hits wechat_light (0), wechat_dark (5), xhs_dm (10), imessage (15)
            if global_idx % 5 == 0:
                amt_val = round(38.5 + (step % 23) * 7.5, 2)
                tf_text = f"[转账] ¥{amt_val:.2f} {venue[:4]}聚餐平摊"
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.TARGET_PERSON,
                        speaker_label=target_name,
                        clean_text=tf_text,
                        is_transfer_card=True,
                        transfer_amount_str=f"¥{amt_val:.2f}",
                    )
                )
                has_transfer_card = True
            if global_idx % 5 == 2:
                cur_turns.append(
                    _VisualChatTurn(
                        kind="system_noise",
                        clean_text=f'"{target_name}" 拍了拍 我 的后背',
                    )
                )
            elif global_idx % 7 == 3:
                cur_turns.append(
                    _VisualChatTurn(
                        kind="system_noise",
                        clean_text=f'"{other_member_b if is_group else target_name}" 撤回了一条消息',
                    )
                )
        else:
            sub_mode = step % 4
            m_step = step // 4
            allergen, allergy_desc = _ALLERGY_ITEMS[m_step % len(_ALLERGY_ITEMS)]
            if sub_mode == 0:
                self_variants = (
                    f"我从小对{allergen}过敏，待会去{venue}点菜千万别放{allergen}",
                    f"先说好我自己吃不了{allergen}，去{venue}你们点自己爱吃的就行",
                    f"提醒一下我碰{allergen}会起疹子，在{venue}帮我避开{allergen}哈",
                    f"我这边忌口{allergen}，等会在{venue}{act}完吃宵夜点鸳鸯锅吧",
                    f"我自己严重忌口{allergen}，去{venue}聚餐别往我碗里夹{allergen}",
                    f"跟你说声我肠胃受不了{allergen}，在{venue}点单按你的喜好来",
                    f"我最近查出对{allergen}敏感，待会在{venue}喝东西我自己挑无敏款",
                )  # 7 (prime)
                friend_replies = (
                    f"记着呢放心，我刚好想喝竹荪清鸡汤，{detail}",
                    f"明白！那咱们在{venue}点鲜切牛肉和菌菇拼盘，{detail}",
                    f"没问题我跟服务员备注清楚，我自己倒是很馋手工虾滑，{detail}",
                    f"收到，那我选清淡粤菜馆，顺便聊聊上次{act}的照片",
                    f"妥妥的，我最喜欢吃清蒸鲈鱼配时蔬，{detail}",
                )  # 5 (prime)
                self_stmt = self_variants[m_step % len(self_variants)]
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.USER_SELF,
                        speaker_label="我",
                        clean_text=self_stmt,
                    )
                )
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.TARGET_PERSON,
                        speaker_label=target_name,
                        clean_text=friend_replies[m_step % len(friend_replies)],
                        quote_block=f"「我：{self_stmt}」",
                    )
                )
                has_quote_noise = True
            elif sub_mode == 1:
                pleas_variants = (
                    f"在{venue}{act}多亏你帮我背器材，改天一定请你吃顿大餐",
                    f"这次搬去{venue}附近全靠你搭把手，下次有空咱们出来搓一顿",
                    f"好久没像在{venue}那样畅聊了，回头得空再约着聚聚",
                    f"谢啦老铁帮我改简历，有空一定请你喝{venue}那家手冲咖啡",
                    f"多亏你陪我在{venue}排那么久队，改天请你吃地道铜锅涮肉",
                    f"今天在{venue}帮我解围太靠谱了，下次有空一定请你喝一杯",
                    f"上次借你的露营灯在{venue}超好用，回头再约着一块聚餐",
                )  # 7 (prime)
                pleas_replies = (
                    f"客气啥呀举手之劳，{detail}",
                    f"跟我还见外，先好好安顿新家，{detail}",
                    f"哈哈一言为定，祝新项目顺顺利利，{detail}",
                    f"小事一桩别放在心上，{detail}",
                    f"随时喊我就行，那天在{venue}我也很开心",
                )  # 5 (prime)
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.TARGET_PERSON,
                        speaker_label=target_name,
                        clean_text=pleas_variants[m_step % len(pleas_variants)],
                    )
                )
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.USER_SELF,
                        speaker_label="我",
                        clean_text=pleas_replies[m_step % len(pleas_replies)],
                    )
                )
            elif sub_mode == 2:
                ask_variants = (
                    f"周六去{venue}{act}记得帮我带那本胶片摄影集",
                    f"明天傍晚在{venue}碰头时把羽毛球拍顺手捎上呗",
                    f"下周五去{venue}之前帮我打印两份演出电子凭证哈",
                    f"周日来{venue}聚餐能不能顺路买一盒桂花冰酿",
                    f"明晚去{venue}{act}别忘了把备用充电宝带上",
                    f"这周六来{venue}能不能顺手帮我取一下冲扫好的底片",
                    f"后天下午在{venue}见面时把我落你那儿的速写本带来哈",
                )  # 7 (prime)
                prom_variants = (
                    f"包在我身上，已塞进背包侧袋，按时在{venue}门口见，{detail}",
                    f"昨晚就备妥放玄关了，准点到地铁口汇合，{detail}",
                    f"刚装进帆布袋设好闹钟，绝不掉链子，{detail}",
                    f"放心已经预约好顺路去拿，见面直接交给你，{detail}",
                    f"妥妥的记在日程置顶了，到时候一块在{venue}慢慢聊",
                )  # 5 (prime, decoupled from len 7!)
                prev_q = ask_variants[m_step % len(ask_variants)]
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.TARGET_PERSON,
                        speaker_label=target_name,
                        clean_text=prev_q,
                    )
                )
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.USER_SELF,
                        speaker_label="我",
                        clean_text=prom_variants[m_step % len(prom_variants)],
                        quote_block=f"「{target_name}：{prev_q}」",
                    )
                )
                has_quote_noise = True
            else:
                snacks = (
                    "海盐布朗尼",
                    "桂花酒酿小圆子",
                    "手工蔓越莓司康",
                    "现烤焦糖蛋挞",
                    "抹茶巴斯克切块",
                    "陈皮绿豆糕",
                    "冰镇杨梅果茶",
                )  # 7 (prime)
                drinks = (
                    "两壶冷萃乌龙茶",
                    "热腾腾的茉莉银针",
                    "鲜榨石榴气泡水",
                    "无糖桂花酸梅汤",
                    "手冲埃塞俄比亚耶加雪菲",
                )  # 5 (prime)
                snack_item = snacks[m_step % len(snacks)]
                drink_item = drinks[(m_step // 2) % len(drinks)]
                invite_frames = (
                    f"周日晚咱们去{venue}{act}，我带一盒{snack_item}分大伙尝鲜",
                    f"这周六约在{venue}{act}吧，我刚烤好{snack_item}捎过去",
                    f"明晚下班直奔{venue}{act}，顺路买份{snack_item}当夜宵",
                    f"周五夜里去{venue}{act}怎么样，我备了{snack_item}解馋",
                    f"后天午后咱们在{venue}碰头{act}，我拎盒{snack_item}分享",
                )  # 5
                reply_frames = (
                    f"太期待了，我拎{drink_item}过去配，{detail}",
                    f"神仙搭配！那我负责带{drink_item}，{detail}",
                    f"一拍即合，我顺手泡好{drink_item}装保温壶带去，{detail}",
                    f"举双手赞成，我买好{drink_item}准时到，{detail}",
                    f"光听着就开心，我备上{drink_item}跟你汇合，{detail}",
                )  # 5
                if is_group:
                    cur_turns.append(
                        _VisualChatTurn(
                            kind="bubble",
                            speaker=SourceSpeaker.UNKNOWN,
                            speaker_label=other_member_a,
                            clean_text=f"我最近{allergy_desc}，你们在{venue}点单避开我那份哈",
                        )
                    )
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.TARGET_PERSON,
                        speaker_label=target_name,
                        clean_text=invite_frames[m_step % len(invite_frames)],
                    )
                )
                cur_turns.append(
                    _VisualChatTurn(
                        kind="bubble",
                        speaker=SourceSpeaker.USER_SELF,
                        speaker_label="我",
                        clean_text=reply_frames[(m_step // 3) % len(reply_frames)],
                    )
                )

        clean_bubbles = [
            ScreenshotBubble(
                speaker=t.speaker,
                speaker_label="我" if t.speaker is SourceSpeaker.USER_SELF else t.speaker_label,
                text=t.clean_text,
            )
            for t in cur_turns
            if t.kind == "bubble"
        ]
        ocr_prose = "\n".join(f"{b.speaker_label}：{b.text}" for b in clean_bubbles)
        if not blocker.is_leaked(ocr_prose):
            is_uniq, _ = dedup.check_and_register("V1_chat_screenshot", ocr_prose)
            if is_uniq:
                break
            if attempt >= 32:
                # Mutate cur_turns BEFORE deriving clean_bubbles & HTML so pixels and JSON never diverge
                for rev_i in range(len(cur_turns) - 1, -1, -1):
                    if cur_turns[rev_i].kind == "bubble":
                        prev_t = cur_turns[rev_i]
                        cur_turns[rev_i] = _VisualChatTurn(
                            kind=prev_t.kind,
                            speaker=prev_t.speaker,
                            speaker_label=prev_t.speaker_label,
                            clean_text=f"{prev_t.clean_text}（记{global_idx}）",
                            quote_block=prev_t.quote_block,
                            is_transfer_card=prev_t.is_transfer_card,
                            transfer_amount_str=prev_t.transfer_amount_str,
                        )
                        break
                clean_bubbles = [
                    ScreenshotBubble(
                        speaker=t.speaker,
                        speaker_label=(
                            "我" if t.speaker is SourceSpeaker.USER_SELF else t.speaker_label
                        ),
                        text=t.clean_text,
                    )
                    for t in cur_turns
                    if t.kind == "bubble"
                ]
                ocr_prose = "\n".join(f"{b.speaker_label}：{b.text}" for b in clean_bubbles)
                dedup.register("V1_chat_screenshot", ocr_prose)
                break
        attempt += 1

    group_size = 3 + (global_idx % 4)
    header_title = (
        f"{_GROUP_CHAT_TITLES[global_idx % len(_GROUP_CHAT_TITLES)]} ({group_size})"
        if is_group
        else target_name
    )
    parsed_output = ScreenshotParseOutput(
        is_group_chat=is_group,
        bubbles=clean_bubbles,
        formatted_transcript=_format_v1_transcript(clean_bubbles),
        image_kind="chat_screenshot",
        visual_summary="",
        ocr_text="",
        detected_date=None,
        detected_location=None,
    )
    render_gt = RenderGroundTruth(
        is_group_chat=is_group,
        bubbles=clean_bubbles,
        expected_image_kind="chat_screenshot",
    )
    candidate_id = f"v1_{split}_{idx:04d}_{skin}"
    rel_webp = f"images/v1_chat/{split}/{candidate_id}.webp"

    candidate = PreArchiveCandidate(
        candidate_id=candidate_id,
        origin_id=origin_id,
        split=split,
        task_family="V1_chat_screenshot",
        target_task="parse_screenshot",
        source_dataset=source_dataset,
        license_tier=license_tier,
        input_text="",
        caption_text="",
        ocr_ground_truth_text=ocr_prose,
        image_rel_path=rel_webp,
        known_persons=[target_kp],
        render_ground_truth=render_gt,
        deterministic_output_json=parsed_output.model_dump_json(),
        extra_meta={
            "skin": skin,
            "target_person_name": target_name,
            "narrative_focus": "life_story" if is_pure_life else "auxiliary_memo",
            "expect_pure_life_record": is_pure_life,
            "has_quote_noise": has_quote_noise,
            "has_system_noise": has_system_noise,
            "has_transfer_card": has_transfer_card,
        },
    )
    html_doc = _build_chat_html(
        skin=skin,
        header_title=header_title,
        is_group_chat=is_group,
        clock_str=clock_str,
        battery_pct=battery_pct,
        turns=cur_turns,
    )
    return candidate, html_doc


def plan_chat_screenshot_scenarios(
    *,
    seeds_dir: Path = DEFAULT_RAW_SEEDS_DIR,
    split_counts: Mapping[SplitLiteral, int] | None = None,
) -> list[tuple[PreArchiveCandidate, str]]:
    """Deterministically plan `V1_chat_screenshot` `(candidate, html_doc)` pairs across splits."""
    counts = dict(DEFAULT_V1_SPLIT_COUNTS if split_counts is None else split_counts)
    split_seeds = load_split_seeds(seeds_dir)
    blocker = BenchmarkLeakageBlocker.from_repo_defaults()
    dedup = NgramDeduplicator(threshold=0.68)

    jobs: list[tuple[PreArchiveCandidate, str]] = []
    global_idx = 0
    for split in ("train", "val", "holdout"):
        target_n = counts.get(split, 0)
        dlg_pool = [
            r
            for r in split_seeds[split]
            if r.modality_kind in ("dialogue", "pragmatics") and (r.turns or r.text)
        ]
        for idx in range(target_n):
            jobs.append(
                _synthesize_v1_scenario(
                    split=split,
                    idx=idx,
                    global_idx=global_idx,
                    total_in_split=target_n,
                    dialogue_seeds=dlg_pool,
                    blocker=blocker,
                    dedup=dedup,
                )
            )
            global_idx += 1
    return jobs


async def render_chat_screenshot_batch(
    *,
    seeds_dir: Path = DEFAULT_RAW_SEEDS_DIR,
    out_dir: Path = DEFAULT_RENDERED_ASSETS_DIR,
    split_counts: Mapping[SplitLiteral, int] | None = None,
    concurrency: int = 12,
    pool: PlaywrightRenderPool | None = None,
) -> list[PreArchiveCandidate]:
    """Render `V1_chat_screenshot` multi-skin WebP images + exact `ScreenshotParseOutput` JSON."""
    verify_cjk_fonts_available()
    jobs = plan_chat_screenshot_scenarios(seeds_dir=seeds_dir, split_counts=split_counts)

    owns_pool = pool is None
    active_pool = PlaywrightRenderPool(concurrency=concurrency) if owns_pool else pool
    assert active_pool is not None

    async def _render_one(cand: PreArchiveCandidate, html_doc: str) -> PreArchiveCandidate:
        png_bytes = await active_pool.render_html_to_png(html_doc, width=460)
        webp_bytes, w, h = await asyncio.to_thread(encode_verified_webp, png_bytes)
        assert cand.image_rel_path is not None
        target_file = out_dir / cand.image_rel_path
        await asyncio.to_thread(_write_bytes_sync, target_file, webp_bytes)
        cand.extra_meta["image_width"] = w
        cand.extra_meta["image_height"] = h
        return cand

    if owns_pool:
        async with active_pool:
            return list(await asyncio.gather(*(_render_one(c, h) for c, h in jobs)))
    return list(await asyncio.gather(*(_render_one(c, h) for c, h in jobs)))


def _build_receipt_html(
    *,
    receipt_kind: ReceiptKindLiteral,
    title: str,
    counterparty_label: str,
    counterparty_name: str,
    amount_cny: float,
    date_str: str,
    location: str,
    detail_lines: Sequence[str],
    remark_box: str,
    serial_no: str,
) -> str:
    if receipt_kind == "transfer_receipt":
        accent = "#1AAD19"
        paper_bg = "#FDFDFB"
        font_stack = CJK_FONT_STACK_SANS
    elif receipt_kind == "utility_bill":
        accent = "#1D5B9B"
        paper_bg = "#FAFBFD"
        font_stack = CJK_FONT_STACK_SERIF
    elif receipt_kind == "allergy_delivery_slip":
        accent = "#222222"
        paper_bg = "#FAF8F2"
        font_stack = CJK_FONT_STACK_SANS
    else:  # ticket_stub
        accent = "#C83E2B"
        paper_bg = "#FFF9F2"
        font_stack = CJK_FONT_STACK_SERIF

    details_html = "".join(
        f'<div class="kv-row">{html.escape(line)}</div>' for line in detail_lines
    )
    remark_html = f'<div class="remark-box">{html.escape(remark_box)}</div>' if remark_box else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 480px;
    background: #DCD8CF;
    font-family: {font_stack};
  }}
  #capture-root {{
    width: 480px;
    padding: 22px 24px;
    background: #E4E0D8;
  }}
  .slip {{
    background: {paper_bg};
    border-top: 6px solid {accent};
    border-radius: 6px;
    padding: 20px 22px;
    color: #1A1A1A;
    box-shadow: 0 4px 14px rgba(0,0,0,0.12);
  }}
  .hdr {{
    font-size: 18px;
    font-weight: 700;
    color: {accent};
    margin-bottom: 6px;
  }}
  .amt {{
    font-size: 28px;
    font-weight: 700;
    margin: 10px 0 12px;
    color: #111111;
  }}
  .divider {{
    border-top: 1px dashed #B5B0A6;
    margin: 10px 0;
  }}
  .kv-row {{
    font-size: 14px;
    line-height: 1.62;
    color: #262626;
  }}
  .remark-box {{
    margin-top: 12px;
    padding: 9px 11px;
    border: 2px solid #C83E2B;
    border-radius: 4px;
    background: #FFF3F0;
    font-size: 15px;
    font-weight: 700;
    color: #8B1A10;
  }}
  .serial {{
    margin-top: 12px;
    font-size: 11px;
    color: #77736B;
  }}
</style>
</head>
<body>
<div id="capture-root">
  <div class="slip">
    <div class="hdr">{html.escape(title)}</div>
    <div class="amt">¥{amount_cny:.2f}</div>
    <div class="divider"></div>
    <div class="kv-row">{html.escape(counterparty_label)}：{html.escape(counterparty_name)}</div>
    <div class="kv-row">日期时间：{html.escape(date_str)}</div>
    <div class="kv-row">地点/商户：{html.escape(location)}</div>
    <div class="divider"></div>
    {details_html}
    {remark_html}
    <div class="serial">凭证编号：{html.escape(serial_no)}</div>
  </div>
</div>
</body>
</html>"""


def _composite_with_cord_paper_jitter(
    png_bytes: bytes,
    *,
    texture_path: Path | None,
    seed_int: int,
) -> tuple[bytes, int, int]:
    """Composite Playwright receipt card with CORD-v2 paper crease texture & gentle tilt jitter."""
    with Image.open(io.BytesIO(png_bytes)) as base_im:
        rgb = base_im.convert("RGB")
        w, h = rgb.size

        if texture_path is not None and texture_path.is_file():
            with contextlib.suppress(OSError, ValueError):
                with Image.open(texture_path) as tex_im:
                    gray = tex_im.convert("L").resize((w, h), resample=Image.Resampling.BILINEAR)
                    softened = ImageEnhance.Contrast(gray).enhance(0.28)
                    lifted = softened.point(lambda p: min(255, int(214 + (p / 255.0) * 41)))
                    grain_rgb = Image.merge("RGB", (lifted, lifted, lifted))
                    rgb = ImageChops.multiply(rgb, grain_rgb)
        else:
            overlay = Image.new("RGB", (w, h), (250, 247, 240))
            draw = ImageDraw.Draw(overlay)
            crease_y = int(h * (0.35 + ((seed_int % 5) * 0.08)))
            draw.line([(0, crease_y), (w, crease_y + 6)], fill=(228, 224, 214), width=3)
            overlay = overlay.filter(ImageFilter.GaussianBlur(radius=1.5))
            rgb = ImageChops.multiply(rgb, overlay)

        angle = ((seed_int % 9) - 4) * 0.42
        desk_bg = (212 - (seed_int % 14), 205 - (seed_int % 12), 194 - (seed_int % 10))
        rotated = rgb.rotate(
            angle,
            resample=Image.Resampling.BICUBIC,
            expand=True,
            fillcolor=desk_bg,
        )
        buf = io.BytesIO()
        rotated.save(buf, format="PNG")
        return encode_verified_webp(buf.getvalue())


_UTILITY_ADDRESSES: tuple[str, ...] = (
    "长宁区新华路弄堂402室",
    "海淀区学院路花园3号楼601",
    "武侯区玉林西路小区2栋503",
    "南山区科技园公寓1104室",
    "鼓楼区汉口西路老洋房201",
    "天河区六运小区7栋302",
    "西湖区文三路青年公寓805",
    "江岸区黎黄陂路里份304",
    "碑林区南稍门家属院5栋202",
    "锦江区镋钯街电梯公寓1503",
    "徐汇区永康路阁楼301室",
    "思明区沙坡尾海风公寓604",
    "玄武区珠江路新村4栋501",
    "岳麓区麓山南路学府苑902",
    "南开区鞍山西道公寓708",
    "蜀山区黄山路梧桐苑3栋404",
    "渝中区大坪时代公寓1906",
)  # 17 (prime)


def plan_documentary_receipt_scenarios(
    *,
    seeds_dir: Path = DEFAULT_RAW_SEEDS_DIR,
    split_counts: Mapping[SplitLiteral, int] | None = None,
    headroom_ratio: float = 0.0,
) -> list[tuple[PreArchiveCandidate, str, Path | None, int]]:
    """Deterministically plan `V3_receipt_ticket` `(candidate, html_doc, tex_path, seed_int)` jobs."""
    base_counts = dict(DEFAULT_V3_SPLIT_COUNTS if split_counts is None else split_counts)
    counts: dict[SplitLiteral, int] = {
        sp: math.ceil(base_counts.get(sp, 0) * (1.0 + max(0.0, headroom_ratio)))
        for sp in ("train", "val", "holdout")
    }

    split_seeds = load_split_seeds(seeds_dir)
    blocker = BenchmarkLeakageBlocker.from_repo_defaults()
    dedup = NgramDeduplicator(threshold=0.68)

    transfer_channels = (
        "微信支付电子回单",
        "支付宝转账电子凭证",
        "招商银行手机跨行回执",
        "银联云闪付即时账单",
        "建设银行生活转账凭证",
        "工商银行即时电子回单",
        "数字人民币钱包支付回执",
    )  # 7 (prime)
    delivery_dishes = (
        "鲜切吊龙拼菌菇清汤锅",
        "炭烤羔羊肉串配桂花酸梅汤",
        "潮汕砂锅虾仁粥配手工春卷",
        "泰式冬阴功米粉配椰奶冻",
        "老北京铜锅涮肉双人欢聚餐",
        "手作燕麦拿铁配海盐开心果卷",
        "云南铜锅菌子鸡配烤乳扇",
        "广式煲仔饭拼蜜汁叉烧例牌",
        "川味跷脚牛肉汤配红糖冰粉",
        "日式寿喜烧肥牛锅配温泉蛋",
        "闽南沙茶面配五香炸肉卷",
        "新疆大盘鸡拌宽面配酸奶粽",
        "桂林卤菜粉配脆皮锅烧拼盘",
    )  # 13 (prime)
    delivery_sides = (
        "鲜榨杨枝甘露两杯",
        "手作桂花酒酿冻一碗",
        "无糖冷萃茉莉绿茶两瓶",
        "现烤红糖糍粑小份",
        "冰镇话梅小番茄一份",
        "拍黄瓜配脆笋双拼",
        "手工芋泥麻薯布丁",
        "鲜切时令蜜瓜果盒",
        "清甜马蹄竹蔗水一扎",
        "脆皮鲜奶卷三枚",
        "冰摇柠檬红茶两杯",
    )  # 11 (prime)

    jobs: list[tuple[PreArchiveCandidate, str, Path | None, int]] = []
    global_idx = 0
    for split in ("train", "val", "holdout"):
        target_n = counts[split]
        if target_n <= 0:
            continue
        cord_seeds = [
            r
            for r in split_seeds[split]
            if r.modality_kind == "receipt_texture" and r.image_rel_path
        ]
        parse_quota = round(target_n * 0.30)
        parse_indices = (
            {int(i * target_n / max(1, parse_quota)) for i in range(parse_quota)}
            if parse_quota > 0
            else set()
        )

        for idx in range(target_n):
            receipt_kind = RECEIPT_KINDS[global_idx % len(RECEIPT_KINDS)]
            kind_idx = global_idx // len(RECEIPT_KINDS)
            target_task: TargetTaskLiteral = (
                "parse_screenshot" if idx in parse_indices else "extract_record"
            )
            # Stride 11 is coprime to len(YOUTH_CONTACT_NAMES) == 144
            person_name = YOUTH_CONTACT_NAMES[(global_idx * 11 + 3) % len(YOUTH_CONTACT_NAMES)]
            month = ((global_idx * 3) % 11) + 1
            day = ((global_idx * 5) % 27) + 1
            date_str = f"2026-{month:02d}-{day:02d}"
            serial_no = f"MW2026{month:02d}{day:02d}{global_idx:04d}"

            cord_seed = cord_seeds[idx % len(cord_seeds)] if cord_seeds else None
            tex_path = (
                seeds_dir / cord_seed.image_rel_path
                if (cord_seed is not None and cord_seed.image_rel_path)
                else None
            )
            origin_id = (
                f"{cord_seed.origin_id}#v3_{idx:04d}"
                if cord_seed is not None
                else mint_split_locked_origin_id("synth_v3", split, idx)
            )

            attempt = 0
            while True:
                k_step = kind_idx + attempt * 29
                g_step = global_idx + attempt * 31
                venue = _LIFE_VENUES[g_step % len(_LIFE_VENUES)]
                act = _LIFE_ACTIVITIES[(g_step * 5 + 1) % len(_LIFE_ACTIVITIES)]
                detail = _LIFE_DETAILS[(g_step * 7 + 2) % len(_LIFE_DETAILS)]

                is_silver = False
                allergy_kws: list[str] = []
                expected_kind: ImageKindLiteral = "documentary_receipt"
                payee: str | None = None
                payer: str | None = None
                counterparty: str | None = None
                remark_box = ""

                if receipt_kind == "transfer_receipt":
                    is_silver = (kind_idx % 2) == 1
                    amount_cny = round(135.0 + (k_step * 37.5) % 1850.0, 2)
                    title = transfer_channels[k_step % len(transfer_channels)]
                    counterparty_label = (
                        "收款方",
                        "收款户名",
                        "入账对象",
                        "收款联系人",
                        "对方账户",
                    )[k_step % 5]
                    payee = person_name
                    location = f"{venue}（终端{(k_step * 13) % 89 + 11}）"
                    silver_purposes = (
                        f"退租结清{venue[:4]}押金与宽带尾款",
                        f"搬离{venue[:4]}公寓末月水电物业清算",
                        "闲置书桌与显示器当面转让结清",
                        "前室友合租公共维修差额退还",
                        f"退还{venue[:4]}门禁押金及燃气余款",
                    )  # 5
                    gold_purposes = (
                        f"在{venue}{act[:9]}AA平摊餐费",
                        f"代买{venue}{act[:8]}双人票分摊",
                        f"合买纪念礼物与{venue[:4]}甜品拼单",
                        f"周末去{venue}{act[:8]}车费与茶水结算",
                        f"冲扫{venue}胶片底片与相纸工本费平摊",
                        f"夜宵{venue[:4]}聚餐与冰饮群收款结清",
                        f"预订{venue}包厢定金与场地费分摊",
                    )  # 7
                    note_purpose = (
                        silver_purposes[(k_step // 2) % len(silver_purposes)]
                        if is_silver
                        else gold_purposes[(k_step // 2) % len(gold_purposes)]
                    )
                    status_lines = (
                        f"清算状态：{person_name}零钱账户实时收妥免手续费",
                        f"入账回执：跨行快汇即时到账（卡尾号{(k_step * 17) % 8900 + 1000}）",
                        f"账单摘要：面对面扫码核销完成，{detail[:12]}",
                        "资金流水：银联小额实时清算办结，零退票",
                        f"交易备注：快捷划转已入账，{person_name}客户端已确认",
                        f"凭证核验：电子回单签章有效（单号{serial_no[-5:]}）",
                        f"结算随记：老友群收款自动清分，{detail[:12]}",
                    )  # 7
                    detail_lines = [
                        f"转账附言：{note_purpose}",
                        status_lines[(k_step // 3) % len(status_lines)],
                    ]
                    is_pure_life = not is_silver
                elif receipt_kind == "utility_bill":
                    is_silver = (kind_idx % 3) == 0
                    bill_title, _ = _UTILITY_TITLES[k_step % len(_UTILITY_TITLES)]
                    addr = _UTILITY_ADDRESSES[(k_step * 3 + 1) % len(_UTILITY_ADDRESSES)]
                    amount_cny = round(86.4 + (k_step * 19.3) % 340.0, 2)
                    title = bill_title
                    counterparty_label = (
                        "合租户名",
                        "缴费户主",
                        "代缴室友",
                        "登记住户",
                        "账单缴费人",
                    )[k_step % 5]
                    payer = person_name
                    location = f"{addr}（表号{510 + global_idx}）"
                    usage_lines = (
                        f"计费读数：{month}月峰段{(k_step * 19) % 180 + 65}度 · 谷段{(k_step * 11) % 120 + 30}度",
                        f"本期用量：上次抄表{(k_step * 23) % 900 + 120}，实抄净增{(k_step * 7) % 45 + 12}字",
                        f"账期明细：{month}月01日至{month}月{day:02d}日居民阶梯一档生活用量",
                        "公摊构成：室内主表计量与楼道照明水泵公摊合并出账",
                        f"终端核定：远传智能表{510 + global_idx}月度自动冻结抄表",
                        "费率标准：居民合表民用单价计收，本期无违约滞纳金",
                        f"代扣渠道：生活缴费自动划扣成功（户号{8200 + global_idx}）",
                        f"能耗摘要：合租日常做饭洗浴消耗，{detail[:10]}",
                        f"清分周期：2026年第{((month - 1) // 3) + 1}季度{month}月实缴电子回单",
                        "表具状态：物联网计量阀在线正常，账单余额已实时冲正",
                        f"核销回执：市政公用事业电子票据归档（批次{serial_no[-4:]}）",
                    )  # 11
                    split_notes = (
                        f"合租分摊：{person_name}先行线上垫付，月底对半平摊",
                        f"室友备忘：与{person_name}按在住天数AA核算完毕",
                        f"生活留档：{person_name}代交本月账单，凭单群内结算",
                        f"结清记录：已由{person_name}统一缴纳，公共开支透明记账",
                        f"退租交接：截至{date_str}表底读数与{person_name}核对无误",
                        f"合住随记：{person_name}顺手缴完费发群里留存凭证",
                        f"账目说明：{person_name}绑定自动扣款后双人即时清账",
                    )  # 7
                    detail_lines = [
                        usage_lines[k_step % len(usage_lines)],
                        split_notes[(k_step // 2) % len(split_notes)],
                    ]
                    is_pure_life = True
                elif receipt_kind == "allergy_delivery_slip":
                    allergen_root, allergy_phrase = _ALLERGY_ITEMS[k_step % len(_ALLERGY_ITEMS)]
                    amount_cny = round(58.0 + (k_step * 14.5) % 190.0, 2)
                    title = f"{venue}热敏结账单"
                    counterparty_label = (
                        "取餐顾客",
                        "点餐会员",
                        "外送收件人",
                        "堂食预订人",
                        "下单昵称",
                    )[k_step % 5]
                    counterparty = person_name
                    branch_tags = ("直营店", "老街总店", "大学城店", "江畔分店", "夜市旗舰店")
                    location = f"{venue}{branch_tags[k_step % len(branch_tags)]}"
                    allergy_kws = [allergen_root]
                    main_dish = delivery_dishes[k_step % len(delivery_dishes)]
                    side_item = delivery_sides[(k_step // 2) % len(delivery_sides)]
                    fulfill_lines = (
                        f"堂食桌号：A区{(k_step % 18) + 1}号桌扫码加菜已出单",
                        f"配送方式：同城保温箱专送 · 预计{(k_step % 25) + 20}分钟送达",
                        f"自提口令：门店取餐柜{(k_step % 9) + 1}号格免排队自取",
                        f"聚餐随记：和{person_name}{act[:8]}顺路打包夜宵，{detail[:10]}",
                        "餐具规格：双人环保餐具包 · 汤底与蘸水独立密封",
                        f"会员积分：本单累计{int(amount_cny)}分已入账",
                        f"门店出餐：明档现做第{108 + (k_step % 80)}号叫号流水",
                    )  # 7
                    remark_styles = (
                        f"忌口提醒：{person_name}{allergy_phrase}",
                        f"后厨严禁：{person_name}特别叮嘱{allergy_phrase}，请单独刷锅",
                        f"过敏红线：顾客{person_name}{allergy_phrase}，出品前双人复核",
                        f"点单备注：{person_name}本人{allergy_phrase}，小料分开装盒",
                        f"食安贴条：请留意{person_name}{allergy_phrase}",
                    )  # 5
                    detail_lines = [
                        f"已点餐品：{main_dish} + {side_item}",
                        fulfill_lines[(k_step // 3) % len(fulfill_lines)],
                    ]
                    remark_box = remark_styles[(k_step // 4) % len(remark_styles)]
                    is_pure_life = False
                else:  # ticket_stub
                    expected_kind = "ticket_stub"
                    show_title, show_venue, base_price = _TICKET_SHOWS[k_step % len(_TICKET_SHOWS)]
                    amount_cny = round(base_price + (k_step % 5) * 10.0, 2)
                    title = show_title
                    is_train = "12306" in show_title
                    counterparty_label = (
                        "乘车实名人"
                        if is_train
                        else ("同行观演人", "持票实名人", "联票同伴", "入场观众")[k_step % 4]
                    )
                    counterparty = person_name
                    location = show_venue
                    if is_train:
                        carriage = (k_step % 15) + 1
                        seat_row = (k_step * 3) % 16 + 1
                        seat_letter = ("A", "B", "C", "D", "F")[k_step % 5]
                        gate_no = f"{('A', 'B')[k_step % 2]}{(k_step % 14) + 1}"
                        seat_line = f"车厢席别：{carriage:02d}车{seat_row:02d}{seat_letter}号 · 检票口{gate_no}"
                    else:
                        zones = ("内场A区", "一楼池座", "二楼看台", "东侧VIP区", "主厅中轴")
                        seat_line = (
                            f"席位检票：{zones[k_step % len(zones)]}"
                            f"{((k_step % 16) + 1)}排{((k_step * 3) % 28) + 1}座 · 纸质纪念票根"
                        )
                    diary_notes = (
                        f"同行随记：和{person_name}约好散场去{venue}{act[:9]}，{detail[:12]}",
                        f"票根留念：与{person_name}期待已久的现场，{detail[:14]}",
                        f"出行手帐：陪{person_name}打卡这一站，结束后顺路去{venue}",
                        f"记忆书签：夹进相册的一张票根，那天和{person_name}{act[:10]}",
                        f"现场回响：跟{person_name}并肩看完久久舍不得走，{detail[:12]}",
                        f"周末印记：拉着{person_name}奔赴现场，{venue}的晚风格外难忘",
                        f"青春存档：与{person_name}结伴成行，{detail[:14]}",
                        f"散场花絮：出来后和{person_name}一路聊到{venue}还意犹未尽",
                        f"纪念时刻：{person_name}提前两周抢到的连坐票，{act[:10]}",
                        f"旅途片段：同{person_name}一块出发看世界，{detail[:12]}",
                        f"珍藏票夹：和{person_name}今年的第{(k_step % 6) + 2}次线下赴约",
                    )  # 11
                    detail_lines = [
                        seat_line,
                        diary_notes[(k_step // 2) % len(diary_notes)],
                    ]
                    is_pure_life = True

                ocr_lines = [
                    title,
                    f"¥{amount_cny:.2f}",
                    f"{counterparty_label}：{person_name}",
                    f"日期时间：{date_str}",
                    f"地点/商户：{location}",
                    *detail_lines,
                ]
                if remark_box:
                    ocr_lines.append(remark_box)
                ocr_text = "\n".join(ocr_lines)

                if not blocker.is_leaked(ocr_text):
                    ok_u, _ = dedup.check_and_register("V3_receipt_ticket", ocr_text)
                    if ok_u:
                        break
                    if attempt >= 32:
                        # Mutate detail_lines BEFORE building HTML & candidate so pixels and OCR truth match 1:1
                        detail_lines = [
                            *detail_lines,
                            f"回单核验：{serial_no} · {detail[:12]}",
                        ]
                        ocr_lines = [
                            title,
                            f"¥{amount_cny:.2f}",
                            f"{counterparty_label}：{person_name}",
                            f"日期时间：{date_str}",
                            f"地点/商户：{location}",
                            *detail_lines,
                        ]
                        if remark_box:
                            ocr_lines.append(remark_box)
                        ocr_text = "\n".join(ocr_lines)
                        dedup.register("V3_receipt_ticket", ocr_text)
                        break
                attempt += 1

            person_tier = Tier.SILVER if is_silver else Tier.GOLD
            kp = make_known_person(
                split,
                person_name,
                tier=person_tier,
                role_tag="前室友/边界关系" if is_silver else "好友",
            )
            render_gt = RenderGroundTruth(
                amount_cny=amount_cny,
                date=date_str,
                payee=payee,
                payer=payer,
                counterparty=counterparty,
                merchant=location,
                location=location,
                allergy_keywords=allergy_kws,
                expected_image_kind=expected_kind,
            )
            candidate_id = f"v3_{split}_{idx:04d}_{receipt_kind}"
            rel_webp = f"images/v3_receipt/{split}/{candidate_id}.webp"

            cand = PreArchiveCandidate(
                candidate_id=candidate_id,
                origin_id=origin_id,
                split=split,
                task_family="V3_receipt_ticket",
                target_task=target_task,
                source_dataset="naver-clova-ix/cord-v2",
                license_tier="permissive",
                input_text="",
                caption_text="",
                ocr_ground_truth_text=ocr_text,
                image_rel_path=rel_webp,
                current_date=date_str,
                route_mode="current" if is_silver else "global",
                scoped_person_id=kp.person_id if is_silver else None,
                scoped_person_tier=person_tier if is_silver else None,
                known_persons=[kp],
                render_ground_truth=render_gt,
                extra_meta={
                    "receipt_kind": receipt_kind,
                    "target_person_name": person_name,
                    "narrative_focus": "life_story" if is_pure_life else "auxiliary_memo",
                    "expect_pure_life_record": is_pure_life,
                },
            )
            html_doc = _build_receipt_html(
                receipt_kind=receipt_kind,
                title=title,
                counterparty_label=counterparty_label,
                counterparty_name=person_name,
                amount_cny=amount_cny,
                date_str=date_str,
                location=location,
                detail_lines=detail_lines,
                remark_box=remark_box,
                serial_no=serial_no,
            )
            jobs.append((cand, html_doc, tex_path, global_idx))
            global_idx += 1

    return jobs


async def render_documentary_receipt_batch(
    *,
    seeds_dir: Path = DEFAULT_RAW_SEEDS_DIR,
    out_dir: Path = DEFAULT_RENDERED_ASSETS_DIR,
    split_counts: Mapping[SplitLiteral, int] | None = None,
    headroom_ratio: float = 0.0,
    concurrency: int = 12,
    pool: PlaywrightRenderPool | None = None,
) -> list[PreArchiveCandidate]:
    """Render `V3_receipt_ticket` 4-kind WebP images composited with CORD-v2 paper jitter."""
    verify_cjk_fonts_available()
    jobs = plan_documentary_receipt_scenarios(
        seeds_dir=seeds_dir,
        split_counts=split_counts,
        headroom_ratio=headroom_ratio,
    )

    owns_pool = pool is None
    active_pool = PlaywrightRenderPool(concurrency=concurrency) if owns_pool else pool
    assert active_pool is not None

    async def _render_one(
        cand: PreArchiveCandidate,
        html_doc: str,
        tex_path: Path | None,
        seed_int: int,
    ) -> PreArchiveCandidate:
        png_bytes = await active_pool.render_html_to_png(html_doc, width=480)
        webp_bytes, w, h = await asyncio.to_thread(
            _composite_with_cord_paper_jitter,
            png_bytes,
            texture_path=tex_path,
            seed_int=seed_int,
        )
        assert cand.image_rel_path is not None
        await asyncio.to_thread(_write_bytes_sync, out_dir / cand.image_rel_path, webp_bytes)
        cand.extra_meta["image_width"] = w
        cand.extra_meta["image_height"] = h
        return cand

    if owns_pool:
        async with active_pool:
            return list(await asyncio.gather(*(_render_one(c, h, t, s) for c, h, t, s in jobs)))
    return list(await asyncio.gather(*(_render_one(c, h, t, s) for c, h, t, s in jobs)))


def _make_lifestyle_webp_from_seed_or_card(
    *,
    seeds_dir: Path,
    img_seed: NormalizedSeedRecord | None,
    variant_idx: int,
) -> tuple[bytes, int, int]:
    """Encode real downloaded portrait-free lifestyle image (or same-split crop jitter) to WebP."""
    if img_seed is not None and img_seed.image_rel_path:
        src_path = seeds_dir / img_seed.image_rel_path
        if src_path.is_file():
            with Image.open(src_path) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                if variant_idx > 0 and w >= 200 and h >= 200:
                    inset_x = min(w // 8, (variant_idx * 11) % max(8, w // 7))
                    inset_y = min(h // 8, (variant_idx * 7) % max(8, h // 7))
                    rgb = rgb.crop((inset_x, inset_y, w - inset_x // 2, h - inset_y // 2))
                    rgb = ImageEnhance.Color(rgb).enhance(0.94 + (variant_idx % 5) * 0.03)
                buf = io.BytesIO()
                rgb.save(buf, format="PNG")
                return encode_verified_webp(buf.getvalue())

    canvas = Image.new(
        "RGB",
        (560, 420),
        (225 - (variant_idx * 13) % 70, 178 - (variant_idx * 9) % 50, 134),
    )
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([46, 48, 514, 372], radius=24, fill=(246, 238, 224))
    draw.ellipse([160, 100, 400, 320], fill=(214, 98, 58), outline=(140, 62, 34), width=6)
    draw.ellipse([210, 145, 350, 275], fill=(244, 212, 148))
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return encode_verified_webp(buf.getvalue())


def plan_lifestyle_photo_scenarios(
    *,
    seeds_dir: Path = DEFAULT_RAW_SEEDS_DIR,
    split_counts: Mapping[SplitLiteral, int] | None = None,
    headroom_ratio: float = 0.0,
) -> list[tuple[PreArchiveCandidate, NormalizedSeedRecord | None, int]]:
    """Deterministically plan `V2_lifestyle_photo` `(candidate, img_seed, variant_round)` specs."""
    base_counts = dict(DEFAULT_V2_SPLIT_COUNTS if split_counts is None else split_counts)
    counts: dict[SplitLiteral, int] = {
        sp: math.ceil(base_counts.get(sp, 0) * (1.0 + max(0.0, headroom_ratio)))
        for sp in ("train", "val", "holdout")
    }

    split_seeds = load_split_seeds(seeds_dir)
    blocker = BenchmarkLeakageBlocker.from_repo_defaults()
    dedup = NgramDeduplicator(threshold=0.68)
    planned: list[tuple[PreArchiveCandidate, NormalizedSeedRecord | None, int]] = []

    backnote_frames = (
        "在{venue}和{friend}{act}，{detail}。",
        "翻到一张很喜欢的日常：跟{friend}去{venue}{act}，{detail}。",
        "记录一下平凡又闪光的夜晚，和{friend}相约{venue}{act}，{detail}。",
        "周中下班的小确幸是{friend}给的，俩人溜达到{venue}{act}，{detail}。",
        "把这张{venue}随手拍存进「在目」，那天陪{friend}{act}，{detail}。",
        "好朋友在身边连发呆都开心，跟{friend}在{venue}{act}，{detail}。",
        "秋天最值得收藏的片段：{friend}拉着我去{venue}{act}，{detail}。",
        "整理相册舍不得删的一幕，和{friend}蹲在{venue}{act}，{detail}。",
        "周末慢下来的松弛时刻，同{friend}一块晃到{venue}{act}，{detail}。",
        "越看越觉得治愈的一帧画面：在{venue}陪{friend}{act}，{detail}。",
        "生活里值得反复回味的小片段，跟{friend}约在{venue}{act}，{detail}。",
    )  # 11 (prime)
    memo_backnote_frames = (
        "跟{friend}在{venue}{act}，点单时专门避开了{allergen}，因为{friend}从小碰{allergen}就过敏，{detail}。",
        "陪{friend}去{venue}{act}，服务员端菜前特意确认了{friend}忌口{allergen}，{detail}。",
        "在{venue}给{friend}接风顺便{act}，记着{friend}一直不能吃{allergen}换成了清汤底，{detail}。",
        "和{friend}逛到{venue}{act}，顺手帮对{allergen}过敏的{friend}挑了无敏甜点，{detail}。",
        "周六跟{friend}相聚{venue}{act}，特意叮嘱后厨别放{allergen}免得{friend}起疹子，{detail}。",
        "同{friend}在{venue}边{act}边吃夜宵，照顾到{friend}严重忌口{allergen}选了原味锅，{detail}。",
        "约{friend}来{venue}{act}放松，买饮品时牢记{friend}不能沾{allergen}专门换了配方，{detail}。",
    )  # 7 (prime, coprime to len(_ALLERGY_ITEMS)==8)

    global_idx = 0
    for split in ("train", "val", "holdout"):
        target_n = counts[split]
        if target_n <= 0:
            continue
        img_pool = [
            r
            for r in split_seeds[split]
            if r.modality_kind == "lifestyle_image" and r.image_rel_path
        ]
        note_pool = [
            r for r in split_seeds[split] if r.modality_kind == "lifestyle_note" and r.text.strip()
        ]

        captioned_quota = round(target_n * 0.70)
        pure_life_captioned_quota = math.ceil(captioned_quota * 0.84)
        silver_quota = round(target_n * 0.15)
        parse_quota = round(target_n * 0.30)

        parse_list = (
            [int(i * target_n / max(1, parse_quota)) for i in range(parse_quota)]
            if parse_quota > 0
            else []
        )
        parse_indices = set(parse_list)
        extract_list = [i for i in range(target_n) if i not in parse_indices]

        # Stratify Tier.SILVER proportionally across extract_record (~70%) and parse_screenshot (~30%)
        silver_indices: set[int] = set()
        if silver_quota > 0:
            silver_extract_q = min(len(extract_list), max(1, round(silver_quota * 0.70)))
            silver_parse_q = min(len(parse_list), max(0, silver_quota - silver_extract_q))
            if silver_extract_q > 0 and extract_list:
                silver_indices.update(
                    extract_list[int(i * len(extract_list) / silver_extract_q)]
                    for i in range(silver_extract_q)
                )
            if silver_parse_q > 0 and parse_list:
                silver_indices.update(
                    parse_list[int(i * len(parse_list) / silver_parse_q)]
                    for i in range(silver_parse_q)
                )

        for idx in range(target_n):
            is_captioned = idx < captioned_quota
            is_silver = idx in silver_indices
            target_task: TargetTaskLiteral = (
                "parse_screenshot" if idx in parse_indices else "extract_record"
            )
            is_pure_life = (not is_captioned) or (idx < pure_life_captioned_quota) or is_silver

            # Stride 17 is strictly coprime to len(YOUTH_CONTACT_NAMES) == 144
            friend_name = YOUTH_CONTACT_NAMES[(global_idx * 17 + 5) % len(YOUTH_CONTACT_NAMES)]
            tier = (
                Tier.SILVER if is_silver else (Tier.CRYSTAL if global_idx % 5 == 0 else Tier.GOLD)
            )
            kp = make_known_person(
                split,
                friend_name,
                tier=tier,
                role_tag="前同事/边界" if is_silver else "好友",
            )

            img_seed = img_pool[idx % len(img_pool)] if img_pool else None
            variant_round = idx // len(img_pool) if img_pool else global_idx
            note_seed = (
                note_pool[idx]
                if (is_captioned and idx < len(note_pool))
                else (note_pool[idx % len(note_pool)] if (is_captioned and note_pool) else None)
            )

            if img_seed is not None:
                origin_id = f"{img_seed.origin_id}#v2_{idx:04d}"
                source_dataset = img_seed.source_dataset
                license_tier: LicenseTierLiteral = (
                    "research_nc"
                    if (note_seed is not None and note_seed.license_tier == "research_nc")
                    else img_seed.license_tier
                )
            elif note_seed is not None:
                origin_id = f"{note_seed.origin_id}#v2_{idx:04d}"
                source_dataset = note_seed.source_dataset
                license_tier = note_seed.license_tier
            else:
                origin_id = mint_split_locked_origin_id("synth_v2", split, idx)
                source_dataset = "Wikimedia-Commons"
                license_tier = "permissive"

            caption_text = ""
            if is_captioned:
                raw_snippet = (
                    re.sub(r"\s+", " ", note_seed.text).strip()[:96]
                    if (note_seed is not None and idx < len(note_pool))
                    else ""
                )
                attempt = 0
                while True:
                    step = global_idx + attempt * 29
                    venue = _LIFE_VENUES[(step * 3) % len(_LIFE_VENUES)]
                    act = _LIFE_ACTIVITIES[(step * 5 + 3) % len(_LIFE_ACTIVITIES)]
                    detail = _LIFE_DETAILS[(step * 7 + 1) % len(_LIFE_DETAILS)]
                    if is_pure_life:
                        if raw_snippet and attempt == 0:
                            draft = f"和{friend_name}在{venue}：{raw_snippet}"
                        else:
                            tmpl = backnote_frames[step % len(backnote_frames)]
                            draft = tmpl.format(
                                venue=venue,
                                friend=friend_name,
                                act=act,
                                detail=detail,
                            )
                    else:
                        allergen, _ = _ALLERGY_ITEMS[step % len(_ALLERGY_ITEMS)]
                        tmpl = memo_backnote_frames[step % len(memo_backnote_frames)]
                        draft = tmpl.format(
                            venue=venue,
                            friend=friend_name,
                            act=act,
                            allergen=allergen,
                            detail=detail,
                        )
                    if not blocker.is_leaked(draft):
                        ok_u, _ = dedup.check_and_register("V2_lifestyle_photo", draft)
                        if ok_u:
                            caption_text = draft
                            break
                        if attempt >= 32:
                            caption_text = f"{draft}（随记{global_idx}）"
                            dedup.register("V2_lifestyle_photo", caption_text)
                            break
                    attempt += 1

            candidate_id = f"v2_{split}_{idx:04d}"
            rel_webp = f"images/v2_lifestyle/{split}/{candidate_id}.webp"
            use_scoped = is_silver or (not is_captioned and global_idx % 2 == 0)
            cand = PreArchiveCandidate(
                candidate_id=candidate_id,
                origin_id=origin_id,
                split=split,
                task_family="V2_lifestyle_photo",
                target_task=target_task,
                source_dataset=source_dataset,
                license_tier=license_tier,
                input_text=caption_text if target_task == "extract_record" else "",
                caption_text=caption_text,
                ocr_ground_truth_text="",
                image_rel_path=rel_webp,
                route_mode="current" if use_scoped else "global",
                scoped_person_id=kp.person_id if use_scoped else None,
                scoped_person_tier=tier if use_scoped else None,
                known_persons=[kp],
                render_ground_truth=RenderGroundTruth(expected_image_kind="lifestyle_photo"),
                extra_meta={
                    "target_person_name": friend_name,
                    "is_captioned": is_captioned,
                    "is_silver_lifestyle_negative": is_silver,
                    "narrative_focus": "life_story" if is_pure_life else "auxiliary_memo",
                    "expect_pure_life_record": is_pure_life,
                },
            )
            planned.append((cand, img_seed, variant_round))
            global_idx += 1
    return planned


async def pair_lifestyle_photos_batch(
    *,
    seeds_dir: Path = DEFAULT_RAW_SEEDS_DIR,
    out_dir: Path = DEFAULT_RENDERED_ASSETS_DIR,
    split_counts: Mapping[SplitLiteral, int] | None = None,
    headroom_ratio: float = 0.0,
) -> list[PreArchiveCandidate]:
    """Pair portrait-free lifestyle WebP photos with Xiaohongshu/Qilin youth back-notes (`V2`)."""
    planned = plan_lifestyle_photo_scenarios(
        seeds_dir=seeds_dir,
        split_counts=split_counts,
        headroom_ratio=headroom_ratio,
    )
    candidates: list[PreArchiveCandidate] = []
    for cand, img_seed, variant_round in planned:
        assert cand.image_rel_path is not None
        webp_bytes, w, h = await asyncio.to_thread(
            _make_lifestyle_webp_from_seed_or_card,
            seeds_dir=seeds_dir,
            img_seed=img_seed,
            variant_idx=variant_round,
        )
        await asyncio.to_thread(_write_bytes_sync, out_dir / cand.image_rel_path, webp_bytes)
        cand.extra_meta["image_width"] = w
        cand.extra_meta["image_height"] = h
        candidates.append(cand)
    return candidates


def _write_bytes_sync(target: Path, payload: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)


def _persist_rendered_manifests_sync(
    out_dir: Path,
    v1: Sequence[PreArchiveCandidate],
    v2: Sequence[PreArchiveCandidate],
    v3: Sequence[PreArchiveCandidate],
    manifest: RenderedAssetsManifest,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for fname, items in (
        ("v1_candidates.jsonl", v1),
        ("v2_candidates.jsonl", v2),
        ("v3_candidates.jsonl", v3),
    ):
        (out_dir / fname).write_text(
            "\n".join(c.model_dump_json() for c in items) + ("\n" if items else ""),
            encoding="utf-8",
        )
    (out_dir / "rendered_manifest.json").write_text(
        manifest.model_dump_json(indent=2) + "\n",
        encoding="utf-8",
    )


async def render_all_multimodal_assets(
    *,
    seeds_dir: Path = DEFAULT_RAW_SEEDS_DIR,
    out_dir: Path = DEFAULT_RENDERED_ASSETS_DIR,
    v1_counts: Mapping[SplitLiteral, int] | None = None,
    v2_counts: Mapping[SplitLiteral, int] | None = None,
    v3_counts: Mapping[SplitLiteral, int] | None = None,
    headroom_ratio: float = 0.0,
    concurrency: int = 12,
) -> RenderedAssetsManifest:
    """Render `V1` + `V3` via shared Playwright pool and pair `V2` lifestyle photos in parallel."""
    fonts = verify_cjk_fonts_available()
    async with PlaywrightRenderPool(concurrency=concurrency) as pool:
        v1, v2, v3 = await asyncio.gather(
            render_chat_screenshot_batch(
                seeds_dir=seeds_dir,
                out_dir=out_dir,
                split_counts=v1_counts,
                concurrency=concurrency,
                pool=pool,
            ),
            pair_lifestyle_photos_batch(
                seeds_dir=seeds_dir,
                out_dir=out_dir,
                split_counts=v2_counts,
                headroom_ratio=headroom_ratio,
            ),
            render_documentary_receipt_batch(
                seeds_dir=seeds_dir,
                out_dir=out_dir,
                split_counts=v3_counts,
                headroom_ratio=headroom_ratio,
                concurrency=concurrency,
                pool=pool,
            ),
        )

    counts_by_split: dict[SplitLiteral, dict[str, int]] = {
        sp: {
            "V1_chat_screenshot": sum(1 for c in v1 if c.split == sp),
            "V2_lifestyle_photo": sum(1 for c in v2 if c.split == sp),
            "V3_receipt_ticket": sum(1 for c in v3 if c.split == sp),
        }
        for sp in ("train", "val", "holdout")
    }
    manifest = RenderedAssetsManifest(
        generated_at_utc=dt.datetime.now(dt.UTC).isoformat(),
        seeds_dir=str(seeds_dir),
        out_dir=str(out_dir),
        detected_cjk_fonts=fonts[:16],
        chrome_executable=pool.chrome_executable or "playwright-bundled-chromium",
        v1_count=len(v1),
        v2_count=len(v2),
        v3_count=len(v3),
        total_webp_images=len(v1) + len(v2) + len(v3),
        counts_by_split=counts_by_split,
        pixel_bounds_verified=True,
    )
    await asyncio.to_thread(_persist_rendered_manifests_sync, out_dir, v1, v2, v3, manifest)
    return manifest


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Render Phase A Playwright multi-skin chats, documentary receipts, and lifestyle WebP assets."
    )
    parser.add_argument(
        "--seeds-dir",
        type=Path,
        default=DEFAULT_RAW_SEEDS_DIR,
        help="Input directory containing split-isolated seeds_{train,val,holdout}.jsonl.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_RENDERED_ASSETS_DIR,
        help="Output directory for rendered WebP images and V1..V3 candidate JSONLs.",
    )
    parser.add_argument(
        "--headroom-ratio",
        type=float,
        default=0.15,
        help="Extra headroom ratio for teacher-labeled V2/V3 families (default 0.15 for Phase B2).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=12,
        help="Playwright reusable browser page pool size.",
    )
    return parser


def main() -> None:
    args = _build_arg_parser().parse_args()
    manifest = asyncio.run(
        render_all_multimodal_assets(
            seeds_dir=args.seeds_dir,
            out_dir=args.out_dir,
            headroom_ratio=args.headroom_ratio,
            concurrency=args.concurrency,
        )
    )
    print(manifest.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
