"""Typed `(topic, sub_topic)` profile slots and static-vs-dynamic TTL aging (pure domain).

Clean-room synthesis adapted from:
- `memodb-io/memobase` (`Apache-2.0`): deterministic two-level `(topic, sub_topic)` profile keys
  and single-valued exclusive slot replacement (`career::employer`, `location::city`).
- `supermemoryai/supermemory` (`MIT`): static durable profile slots vs dynamic short-lived
  `state::*` slots (`ttl_days=14` / `ttl_days=30`) that age out of the active Glance Strip
  while preserving the immutable historical archive.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from mindweave.shared.enums import FactType, Polarity


class ProfileSlotKey(StrEnum):
    """Canonical `(topic, sub_topic)` profile slot identifiers."""

    DIETARY_ALLERGY = "dietary::allergy"
    DIETARY_PREFERENCE = "dietary::preference"
    CAREER_EMPLOYER = "career::employer"
    LOCATION_CITY = "location::city"
    BOUNDARY_LINE = "boundary::line"
    DATE_MILESTONE = "date::milestone"
    STATE_RECENT_MOOD = "state::recent_mood"
    STATE_HEALTH_NOTE = "state::health_note"


@dataclass(frozen=True, slots=True)
class ProfileSlotSpec:
    """Schema metadata governing exclusivity and Glance Strip TTL aging for a profile slot."""

    topic: str
    sub_topic: str
    is_single_valued_exclusive: bool = False
    ttl_days: int | None = None
    always_pin_glance: bool = False

    @property
    def slot_key(self) -> str:
        return f"{self.topic}::{self.sub_topic}"

    @property
    def is_dynamic_state(self) -> bool:
        return self.ttl_days is not None or self.topic == "state"


PROFILE_SLOT_REGISTRY: dict[str, ProfileSlotSpec] = {
    ProfileSlotKey.DIETARY_ALLERGY.value: ProfileSlotSpec(
        topic="dietary",
        sub_topic="allergy",
        is_single_valued_exclusive=False,
        ttl_days=None,
        always_pin_glance=True,
    ),
    ProfileSlotKey.DIETARY_PREFERENCE.value: ProfileSlotSpec(
        topic="dietary",
        sub_topic="preference",
        is_single_valued_exclusive=False,
        ttl_days=None,
        always_pin_glance=False,
    ),
    ProfileSlotKey.CAREER_EMPLOYER.value: ProfileSlotSpec(
        topic="career",
        sub_topic="employer",
        is_single_valued_exclusive=True,
        ttl_days=None,
        always_pin_glance=True,
    ),
    ProfileSlotKey.LOCATION_CITY.value: ProfileSlotSpec(
        topic="location",
        sub_topic="city",
        is_single_valued_exclusive=True,
        ttl_days=None,
        always_pin_glance=True,
    ),
    ProfileSlotKey.BOUNDARY_LINE.value: ProfileSlotSpec(
        topic="boundary",
        sub_topic="line",
        is_single_valued_exclusive=False,
        ttl_days=None,
        always_pin_glance=True,
    ),
    ProfileSlotKey.DATE_MILESTONE.value: ProfileSlotSpec(
        topic="date",
        sub_topic="milestone",
        is_single_valued_exclusive=False,
        ttl_days=None,
        always_pin_glance=True,
    ),
    ProfileSlotKey.STATE_RECENT_MOOD.value: ProfileSlotSpec(
        topic="state",
        sub_topic="recent_mood",
        is_single_valued_exclusive=False,
        ttl_days=14,
        always_pin_glance=False,
    ),
    ProfileSlotKey.STATE_HEALTH_NOTE.value: ProfileSlotSpec(
        topic="state",
        sub_topic="health_note",
        is_single_valued_exclusive=False,
        ttl_days=30,
        always_pin_glance=False,
    ),
}


def parse_slot_key(slot_key: str) -> tuple[str, str]:
    """Split a canonical `'topic::sub_topic'` key into `(topic, sub_topic)`."""
    parts = slot_key.strip().lower().split("::", maxsplit=1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"Invalid profile slot key {slot_key!r}; expected 'topic::sub_topic'.")
    return parts[0], parts[1]


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class ProfileSlotEntry:
    """Bi-temporal profile slot projection supporting Supermemory-style Glance Strip TTL aging."""

    fact_id: UUID
    person_id: UUID
    topic: str
    sub_topic: str
    value: str
    valid_at: datetime
    invalid_at: datetime | None = None
    created_at: datetime | None = None
    expired_at: datetime | None = None
    ttl_days: int | None = None
    source_record_id: UUID | None = None

    @property
    def slot_key(self) -> str:
        return f"{self.topic}::{self.sub_topic}"

    @property
    def spec(self) -> ProfileSlotSpec | None:
        return PROFILE_SLOT_REGISTRY.get(self.slot_key)

    @property
    def effective_ttl_days(self) -> int | None:
        if self.ttl_days is not None:
            return self.ttl_days
        spec = self.spec
        return spec.ttl_days if spec is not None else None

    @property
    def is_single_valued_exclusive(self) -> bool:
        spec = self.spec
        return bool(spec and spec.is_single_valued_exclusive)

    @property
    def is_historical_archive_intact(self) -> bool:
        """Aged-out dynamic states and superseded facts remain intact in historical archive."""
        return True

    def is_active_for_glance_strip(self, now: datetime) -> bool:
        """Return True if slot should render in active Glance Strip / Bucket-2 at `now`."""
        now_utc = _ensure_utc(now)
        if self.invalid_at is not None and _ensure_utc(self.invalid_at) <= now_utc:
            return False
        if self.expired_at is not None and _ensure_utc(self.expired_at) <= now_utc:
            return False
        ttl = self.effective_ttl_days
        if ttl is not None:
            valid_utc = _ensure_utc(self.valid_at)
            return (now_utc - valid_utc) < timedelta(days=ttl)
        return True


def partition_slots_for_glance_and_history(
    entries: Sequence[ProfileSlotEntry],
    *,
    now: datetime,
) -> tuple[list[ProfileSlotEntry], list[ProfileSlotEntry]]:
    """Partition profile slots into `(active_glance_slots, aged_or_superseded_history_slots)`."""
    active: list[ProfileSlotEntry] = []
    history: list[ProfileSlotEntry] = []
    for entry in entries:
        if entry.is_active_for_glance_strip(now):
            active.append(entry)
        else:
            history.append(entry)
    return active, history


# ---------------------------------------------------------------------------
# Deterministic Slot Classification & Dietary Contraindication Ontology
# ---------------------------------------------------------------------------

_CAREER_CUES: tuple[str, ...] = (
    "跳槽",
    "入职",
    "离职去",
    "就职于",
    "上班",
    "做产品",
    "做增长",
    "做研发",
    "做设计",
    "做运营",
    "做算法",
    "当产品经理",
    "当程序员",
    "当律师",
    "当医生",
    "字节",
    "小红书",
    "腾讯",
    "阿里",
    "美团",
    "拼多多",
    "华为",
    "米哈游",
    "大厂",
    "新公司",
    "新工作",
)

_LOCATION_CITY_CUES: tuple[str, ...] = (
    "常驻",
    "定居",
    "搬去",
    "搬到",
    "搬回",
    "住在",
    "现居",
    "移居",
    "调去",
    "派驻",
)

_DATE_MILESTONE_CUES: tuple[str, ...] = (
    "生日",
    "纪念日",
    "周年",
    "忌日",
    "结婚日",
    "领证",
)

_DIETARY_ALLERGY_CUES: tuple[str, ...] = (
    "过敏",
    "痛风",
    "高嘌呤",
    "禁高嘌呤",
    "尿酸高",
    "乳糖不耐",
    "转氨酶",
    "戒酒",
    "禁酒",
    "滴酒不沾",
    "酒精不耐",
    "头孢",
    "控糖",
    "戒糖",
    "糖尿病",
    "忌辛辣",
    "不能吃辣",
    "不吃辣",
    "不吃香菜",
    "不吃葱",
    "不吃蒜",
    "不吃折耳根",
    "不吃海鲜",
    "不吃牛",
    "不吃羊",
    "不吃猪肉",
    "清真",
    "吃素",
    "素食",
    "忌口",
)

_DIETARY_FOOD_NOUNS: tuple[str, ...] = (
    "吃",
    "喝",
    "海鲜",
    "生腌",
    "刺身",
    "虾",
    "蟹",
    "螃蟹",
    "生蚝",
    "鱼",
    "火锅",
    "烧烤",
    "撸串",
    "咖啡",
    "拿铁",
    "美式",
    "奶茶",
    "茶",
    "酒",
    "啤酒",
    "红酒",
    "威士忌",
    "抹茶",
    "草莓",
    "芒果",
    "花生",
    "坚果",
    "香菜",
    "折耳根",
    "榴莲",
    "甜点",
    "蛋糕",
    "牛奶",
    "芝士",
    "辣",
    "川菜",
    "日料",
)

_BOUNDARY_CUES: tuple[str, ...] = (
    "千万别提",
    "别提",
    "不要提",
    "底线",
    "雷区",
    "逆鳞",
    "别催",
    "讨厌别人",
    "最烦别人",
    "前任",
    "不外借",
    "不借钱",
    "别开玩笑",
    "禁止提及",
)

_RECENT_MOOD_CUES: tuple[str, ...] = (
    "失眠",
    "心情低落",
    "情绪低落",
    "心情不好",
    "情绪不好",
    "最近焦虑",
    "压力很大",
    "加班崩溃",
    "刚分手",
    "吵架郁闷",
    "心烦",
    "emo",
)

_ACUTE_HEALTH_CUES: tuple[str, ...] = (
    "感冒",
    "发烧",
    "咳嗽",
    "拔了智齿",
    "拔智齿",
    "扭伤",
    "骨折",
    "住院",
    "刚做完手术",
    "咽炎犯了",
    "肠胃炎",
    "拉肚子",
    "吃消炎药",
)

# Maps medical/dietary restriction triggers -> contraindicated food/drink keywords
DIETARY_CONTRAINDICATION_RULES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("痛风", "高嘌呤", "尿酸"),
        ("生腌", "海鲜", "虾", "蟹", "螃蟹", "小龙虾", "生蚝", "贝类", "内脏", "啤酒", "浓汤"),
    ),
    (
        ("转氨酶", "戒酒", "禁酒", "酒精过敏", "滴酒不沾", "头孢", "肝功"),
        ("酒", "啤酒", "精酿", "红酒", "白酒", "威士忌", "清酒", "鸡尾酒", "微醺"),
    ),
    (
        ("乳糖不耐", "牛奶过敏", "戒奶"),
        ("牛奶", "拿铁", "鲜奶", "芝士", "奶酪", "奶油", "冰淇淋"),
    ),
    (
        ("控糖", "戒糖", "糖尿病", "高血糖"),
        ("全糖", "甜点", "蛋糕", "奶茶", "可乐", "甜品", "糖水"),
    ),
    (
        ("海鲜过敏", "虾蟹过敏", "水产过敏"),
        ("海鲜", "生腌", "刺身", "虾", "蟹", "螃蟹", "小龙虾", "生蚝", "扇贝"),
    ),
    (
        ("忌辛辣", "不能吃辣", "不吃辣", "胃溃疡"),
        ("麻辣", "重辣", "变态辣", "红油", "辣子", "川菜", "湘菜"),
    ),
)


def has_dietary_contraindication_conflict(
    existing_preference: str, incoming_restriction: str
) -> bool:
    """Return True if `incoming_restriction` medically/dietarily contraindicates `existing_preference`."""
    pref_norm = existing_preference.strip().lower()
    rest_norm = incoming_restriction.strip().lower()
    if not pref_norm or not rest_norm:
        return False
    for condition_cues, unsafe_foods in DIETARY_CONTRAINDICATION_RULES:
        if any(cue in rest_norm for cue in condition_cues) and any(
            food in pref_norm for food in unsafe_foods
        ):
            return True
    return False


def classify_fact_profile_slot(
    content: str,
    *,
    fact_type: FactType | None = None,
    polarity: Polarity | None = None,
) -> ProfileSlotSpec | None:
    """Deterministically map a natural-language Chinese fact into a `(topic, sub_topic)` slot."""
    text = content.strip()
    if not text:
        return None
    lower = text.lower()

    if fact_type is FactType.DATE or any(cue in lower for cue in _DATE_MILESTONE_CUES):
        return PROFILE_SLOT_REGISTRY[ProfileSlotKey.DATE_MILESTONE.value]

    if any(cue in lower for cue in _ACUTE_HEALTH_CUES) and not any(
        c in lower for c in ("痛风", "过敏", "高嘌呤", "乳糖不耐")
    ):
        return PROFILE_SLOT_REGISTRY[ProfileSlotKey.STATE_HEALTH_NOTE.value]

    if any(cue in lower for cue in _RECENT_MOOD_CUES):
        return PROFILE_SLOT_REGISTRY[ProfileSlotKey.STATE_RECENT_MOOD.value]

    if any(cue in lower for cue in _DIETARY_ALLERGY_CUES):
        return PROFILE_SLOT_REGISTRY[ProfileSlotKey.DIETARY_ALLERGY.value]

    if any(cue in lower for cue in _BOUNDARY_CUES):
        return PROFILE_SLOT_REGISTRY[ProfileSlotKey.BOUNDARY_LINE.value]

    if fact_type is FactType.TABOO:
        if any(food in lower for food in _DIETARY_FOOD_NOUNS):
            return PROFILE_SLOT_REGISTRY[ProfileSlotKey.DIETARY_ALLERGY.value]
        return PROFILE_SLOT_REGISTRY[ProfileSlotKey.BOUNDARY_LINE.value]

    if any(cue in lower for cue in _CAREER_CUES):
        return PROFILE_SLOT_REGISTRY[ProfileSlotKey.CAREER_EMPLOYER.value]

    if any(cue in lower for cue in _LOCATION_CITY_CUES):
        return PROFILE_SLOT_REGISTRY[ProfileSlotKey.LOCATION_CITY.value]

    if (
        fact_type is FactType.PREFERENCE or polarity in (Polarity.POSITIVE, Polarity.NEGATIVE)
    ) and any(food in lower for food in _DIETARY_FOOD_NOUNS):
        if polarity is Polarity.NEGATIVE or any(
            neg in lower for neg in ("不吃", "不喝", "不能吃", "不能喝", "讨厌吃", "讨厌喝")
        ):
            return PROFILE_SLOT_REGISTRY[ProfileSlotKey.DIETARY_ALLERGY.value]
        return PROFILE_SLOT_REGISTRY[ProfileSlotKey.DIETARY_PREFERENCE.value]

    return None
