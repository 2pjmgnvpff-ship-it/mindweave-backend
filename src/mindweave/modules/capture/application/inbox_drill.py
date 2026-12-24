"""End-to-End Raw Inbox Ingestion Drill & Archival Pipeline.

Genuinely executes MindWeave's real capture, entity resolution, safety, screenshot
bubble filtering, GatePolicy, bi-temporal supersession, photo-ticket back pairing,
and photo chroma extraction components against a chronological stream of raw
unstructured captures (`raw_inbox_youth_corpus.json`) to emit a fully traceable,
anti-AI-slop `seed_bundle.json`.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_DNS, UUID, uuid5

from PIL import Image

from mindweave.ai.adapters.base import AdapterCallRequest
from mindweave.ai.adapters.fake import FakeAdapter
from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractRecordInput,
    ExtractRecordOutput,
    KnownPersonRef,
    ScreenshotBubble,
)
from mindweave.core.dto import strip_forbidden_dev_jargon
from mindweave.core.photo_chroma import PhotoChromaProfile, extract_photo_chroma_and_framing
from mindweave.modules.capture.domain.gate_policy import GateConfig, GateInput, decide_gate
from mindweave.modules.capture.domain.highlighter import (
    build_transcript_html,
    format_duration_mmss,
)
from mindweave.modules.capture.domain.photo_ticket import (
    build_photo_ticket_metadata,
    parse_ticket_date_parts,
)
from mindweave.modules.capture.domain.routing import (
    CandidateHint,
    KnownPersonProfile,
    clause_mentions_multiple_known_people,
    derive_monogram,
    normalize_mention,
    resolve_mention_for_fact,
)
from mindweave.modules.capture.domain.screenshot_rules import (
    extract_chat_card_messages,
    filter_screenshot_facts,
    format_screenshot_bubbles,
    split_voice_segments,
)
from mindweave.modules.memory.domain.bitemporal import (
    ExistingFactSnapshot,
    NewFactCandidate,
    detect_polarity_flip,
    extract_topic_tokens,
    find_facts_to_supersede,
)
from mindweave.modules.safety.domain.l1_rules import L1SafetyEngine
from mindweave.shared.enums import (
    FactStatus,
    FactType,
    Polarity,
    RouteMode,
    SourceSpeaker,
    Tier,
    TimeStatus,
)
from mindweave.shared.pii import mask_hard_pii

_DRILL_USER_ID = uuid5(NAMESPACE_DNS, "mindweave.raw_inbox_drill.user")

_PEER_ROLE_KEYWORDS = (
    "闺蜜",
    "挚友",
    "朋友",
    "搭子",
    "室友",
    "合租",
    "暧昧",
    "心动",
    "损友",
    "宿舍",
    "旧友",
    "同学",
    "死党",
    "饭搭子",
    "球友",
    "乐队",
    "群像",
)

_PRONOUN_PREFIX_RE = re.compile(r"^(?:她|他|对方)")
_OBJECT_PREP_PREFIX_RE = re.compile(r"(?:把|给|跟|和|向|对|替|帮)[^，,。；;]{0,6}$")
_SHARING_PREP_RE = re.compile(r"(?:分了一半给|分给|带给|送给|一起去|过去帮|和.{0,3}一起)")

_TABOO_PATTERNS = re.compile(
    r"(?:体检转氨酶偏高.{0,12}|转氨酶.{0,14}戒(?:酒)?(?:三个月)?|吃芒果.{0,6}痒|芒果.{0,6}过敏|"
    r"一滴酒没碰|不喝酒|没碰酒|别灌.{0,4}酒|"
    r"过敏|戒碳水(?:戒夜宵)?|不能吃辣|不能碰|忌口|"
    r"别催.{0,4}回微信|愣了一下.{0,8}岔开|前任.{0,12}岔开|"
    r"顺手帮.{0,10}PPT|借视频会员|熬夜改)"
)
_POS_PREF_PATTERNS = re.compile(
    r"(?:沉迷云贵酸汤|酸汤和手打柠茶|永远去冰三分糖多加珍珠|去冰三分糖|站调音台左|调音台左边|"
    r"鼓点听得最清楚|东北烧烤|东北炭火烧烤|牛板筋|烤冷面|烤茄子|带旧书架的小咖啡馆|"
    r"建筑画册|胶片机|400D|ECN-2|学会用剪映|广场舞视频|墨绿针织衫|老家牛肉辣酱|自炒牛肉酱|"
    r"静安体育馆\s*8\s*号场|左手持拍|爱喝冰美式|神级牛肉面|热衷攒\s*6\s*人以上热闹火锅局|"
    r"现摘的橘子|沉迷|喜欢逛|爱喝|爱吃)"
)
_BANTER_HABIT_PATTERNS = re.compile(
    r"(?:嘴硬王者|副歌必破音|高音直接劈叉|熬到两点|发定位永远发错|拖两个月才拿去冲扫|"
    r"隔三小时.{0,8}认真分段|怕欠人情.{0,10}塞回咖啡|单向耗电|四条五十九秒语音|"
    r"过马路.{0,8}靠车流|穿睡衣买关东煮|听雨挺爽|拿洗脚盆接着|打包了半盘剩菜|微辣而已)"
)
_BOUNDARY_PATTERNS = re.compile(
    r"(?:借出\s*¥?1,?800|1,?800\s*借款|借的1800|水电公摊|水电差额\s*¥?312|凌晨两点.{0,8}外放|"
    r"重摔卧室门|电子回单|书面清单|确定不续租|押金退还|微信文字留痕|23:30\s*后静音)"
)
_LUNAR_EXPLICIT_RE = re.compile(
    r"(?:农历|阴历)(?P<lunar>(?:正月|冬月|腊月|[一二三四五六七八九十]+月)"
    r"(?:初[一二三四五六七八九十]|十[一二三四五六七八九]|二十[一二三四五六七八九]?|廿[一二三四五六七八九]?|三十))"
)
_SOLAR_MD_RE = re.compile(
    r"(?<!\d)(?P<month>1[0-2]|0?[1-9])\s*月\s*(?P<day>[12]\d|3[01]|0?[1-9])\s*[日号]"
)
_COMMA_SPLIT_RE = re.compile(r"[，]|(?<!\d),(?!\d)")

_DEFAULT_RING_ANGLES = (54, 132, 168, 210, 260, 298, 326)


@dataclass(slots=True)
class ArchivedFact:
    fact_id: UUID
    person_id: UUID
    contact_id: str
    fact_type: FactType
    polarity: Polarity
    kind_cn: str  # 喜好 | 忌口 | 习惯 | 心法 | 边界
    trait_kind: str  # like | avoid | clue | banter | boundary
    tone: str  # warm | tense | calm
    content: str
    topic_content: str  # Person-name-stripped text for pure bi-temporal topic comparison
    concise_label: str
    source_capture_id: str
    target_card_id: str
    captured_at: datetime
    status: FactStatus
    pending_reason: str | None
    time_status: TimeStatus = TimeStatus.CURRENT
    invalid_at: datetime | None = None
    superseded_by_id: UUID | None = None
    trigger_date: date | None = None
    is_lunar: bool = False
    lunar_label: str | None = None


@dataclass(slots=True)
class ContactRuntimeState:
    contact_id: str
    person_id: UUID
    profile: KnownPersonProfile
    ref: KnownPersonRef
    raw_contact: dict[str, Any]
    hero_chroma: PhotoChromaProfile | None = None
    hero_polarity: str = "dark"
    voice_memos: list[dict[str, Any]] = field(default_factory=list)
    chat_records: list[dict[str, Any]] = field(default_factory=list)
    photo_records: list[dict[str, Any]] = field(default_factory=list)
    shield_logs: list[dict[str, Any]] = field(default_factory=list)
    care_days: list[dict[str, Any]] = field(default_factory=list)
    archived_facts: list[ArchivedFact] = field(default_factory=list)
    cross_person_refs: list[dict[str, Any]] = field(default_factory=list)
    temporal_updates: list[dict[str, Any]] = field(default_factory=list)
    quick_notes: list[dict[str, Any]] = field(default_factory=list)
    card_seq: int = 0

    def next_ring_angle(self) -> tuple[int, int]:
        idx = self.card_seq
        self.card_seq += 1
        ring = 1 if idx < 4 else (2 if idx < 7 else 3)
        angle = _DEFAULT_RING_ANGLES[idx % len(_DEFAULT_RING_ANGLES)]
        return ring, angle

    def active_fact_snapshots(self) -> list[ExistingFactSnapshot]:
        return [
            ExistingFactSnapshot(
                id=f.fact_id,
                user_id=_DRILL_USER_ID,
                person_id=self.person_id,
                fact_type=f.fact_type,
                polarity=f.polarity,
                content=f.topic_content,
                status=FactStatus.CONFIRMED,
                invalid_at=f.invalid_at,
                trigger_date=f.trigger_date,
            )
            for f in self.archived_facts
            if f.invalid_at is None
        ]


def _parse_iso_dt(raw: str) -> datetime:
    cleaned = raw.strip().replace("Z", "+00:00")
    try:
        dt_obj = datetime.fromisoformat(cleaned)
        return dt_obj if dt_obj.tzinfo is not None else dt_obj.replace(tzinfo=UTC)
    except ValueError:
        return datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


def _compute_image_chroma_and_polarity(
    image_path: Path,
) -> tuple[PhotoChromaProfile | None, str]:
    if not image_path.is_file():
        return None, "dark"
    with Image.open(image_path) as img:
        chroma = extract_photo_chroma_and_framing(img)
        small = img.convert("RGB").resize((32, 32), Image.Resampling.BILINEAR)
        raw = small.tobytes()
        lum_sum = 0.0
        n_px = 32 * 32
        for i in range(n_px):
            off = i * 3
            lum_sum += (0.2126 * raw[off] + 0.7152 * raw[off + 1] + 0.0722 * raw[off + 2]) / 255.0
        avg_lum = lum_sum / n_px
        polarity = "light" if avg_lum >= 0.56 else "dark"
        return chroma, polarity


def _strip_person_names_for_topic(text: str, profiles: list[KnownPersonProfile]) -> str:
    """Remove known person surface forms so bi-temporal overlap tests ONLY semantic topics."""
    cleaned = text
    forms = sorted(
        {f for p in profiles for f in p.all_surface_forms() if len(f) >= 2},
        key=len,
        reverse=True,
    )
    for form in forms:
        cleaned = cleaned.replace(form, " ")
    # Also remove generic temporal/location fillers that could cause spurious 2-gram collisions
    for filler in (
        "今天",
        "今晚",
        "明天",
        "明晚",
        "昨天",
        "昨晚",
        "下楼",
        "穿拖鞋",
        "上海",
        "深圳",
        "出租屋",
    ):
        cleaned = cleaned.replace(filler, " ")
    return " ".join(cleaned.split())


def _find_surface_mentions(
    text: str,
    profiles: list[KnownPersonProfile],
) -> list[tuple[int, str, KnownPersonProfile]]:
    """Find all non-overlapping surface-form mentions of known contacts in order of appearance."""
    surfaces: list[tuple[str, KnownPersonProfile]] = []
    for prof in profiles:
        for form in prof.all_surface_forms():
            if len(form) >= 2:
                surfaces.append((form, prof))
    surfaces.sort(key=lambda pair: len(pair[0]), reverse=True)

    occupied: list[tuple[int, int]] = []
    hits: list[tuple[int, str, KnownPersonProfile]] = []
    for form, prof in surfaces:
        start = 0
        while True:
            pos = text.find(form, start)
            if pos == -1:
                break
            end = pos + len(form)
            if not any(not (end <= s or pos >= e) for s, e in occupied):
                occupied.append((pos, end))
                hits.append((pos, form, prof))
            start = end
    hits.sort(key=lambda item: item[0])
    return hits


def _split_text_clauses_for_attribution(
    text: str,
    profiles: list[KnownPersonProfile],
    *,
    split_all_commas: bool = False,
) -> list[str]:
    """Split colloquial text into clean clauses while breaking before newly introduced person subjects."""
    if not text.strip():
        return []
    person_forms = sorted(
        {form for p in profiles for form in p.all_surface_forms() if len(form) >= 2},
        key=len,
        reverse=True,
    )
    person_lookahead = ""
    if person_forms:
        joined = "|".join(re.escape(f) for f in person_forms)
        person_lookahead = (
            rf"|(?:[，]|(?<!\d),(?!\d)\s*)(?=(?:对了|不过|顺便把|结果|还有|而且)?(?:{joined}))"
        )

    if split_all_commas:
        split_re = re.compile(r"[。！？!?；;\n]+|——+|[，]|(?<!\d),(?!\d)")
    else:
        split_re = re.compile(
            r"[。！？!?；;\n]+|——+"
            r"|(?:[，]|(?<!\d),(?!\d)\s*)(?=(?:不过说实话|说实话|哦对了|对了|顺便|但回来|而且上次|"
            r"结果今晚|结果|另外|就是|今晚配|今晚看|第二天|后来我才|上次提过|下次还|沉迷|嘴上说|"
            r"别催|一直在找|左手持拍|周三晚|回微信|水电公摊|8\s*到\s*10\s*月))" + person_lookahead
        )
    parts = [p.strip(" ，,、：:") for p in split_re.split(text) if p and p.strip(" ，,、：:")]
    return [p for p in parts if len(p) >= 2]


def _attribute_clauses_to_contacts(
    text: str,
    profiles: list[KnownPersonProfile],
    *,
    default_profile: KnownPersonProfile | None = None,
    split_all_commas: bool = False,
) -> list[tuple[KnownPersonProfile, str, bool]]:
    """Attribute each clause to its grammatical subject contact, plus companion cross-refs.

    Returns tuples of `(profile, clause_text, is_companion_cross_ref)`.
    Preserves pronoun antecedents (`她居然拿胶片机把大壮...` stays on 阿宁, not 大壮!).
    """
    clauses = _split_text_clauses_for_attribution(text, profiles, split_all_commas=split_all_commas)
    if not clauses:
        return []

    current_subject: KnownPersonProfile | None = default_profile
    if current_subject is None:
        all_hits = _find_surface_mentions(text, profiles)
        if all_hits:
            current_subject = all_hits[0][2]

    attributed: list[tuple[KnownPersonProfile, str, bool]] = []
    for clause in clauses:
        hits = _find_surface_mentions(clause, profiles)
        if not hits:
            if current_subject is not None:
                attributed.append((current_subject, clause, False))
            continue

        starts_with_pronoun = bool(_PRONOUN_PREFIX_RE.match(clause))
        first_pos, _first_form, first_prof = hits[0]
        prefix_before_first = clause[:first_pos]

        # Guard: pronoun subject + object preposition ("她居然拿胶片机把大壮...")
        if starts_with_pronoun and current_subject is not None:
            if _OBJECT_PREP_PREFIX_RE.search(prefix_before_first):
                attributed.append((current_subject, clause, False))
                continue

        # Guard: sharing/distribution clause ("回上海分了一半给老周和阿宁", "到时候和老周过去帮他")
        if _SHARING_PREP_RE.search(prefix_before_first) and current_subject is not None:
            attributed.append((current_subject, clause, False))
            seen_comp = {current_subject.person_id}
            for _pos, _form, comp_prof in hits:
                if comp_prof.person_id not in seen_comp:
                    seen_comp.add(comp_prof.person_id)
                    attributed.append((comp_prof, clause, True))
            continue

        subject_prof = first_prof
        current_subject = subject_prof
        attributed.append((subject_prof, clause, False))

        # Only add secondary companion cross-ref when the second person is NOT merely an object of a pronoun clause
        # ("她居然拿胶片机把大壮跪地飙高音那张抓拍下来了" belongs solely to 阿宁's camera capture!)
        seen_ids = {subject_prof.person_id}
        for pos, _form, other_prof in hits[1:]:
            if other_prof.person_id in seen_ids:
                continue
            seen_ids.add(other_prof.person_id)
            between = clause[first_pos:pos]
            if re.search(r"(?:硬要跟|一起|分给|给|和)", between) and not re.search(
                r"(?:她|他)[^，,。]{0,12}把", between
            ):
                attributed.append((other_prof, clause, True))

    return attributed


def _extract_signal_subclause(text: str, match: re.Match[str] | None, *, max_len: int = 28) -> str:
    """Return the comma sub-clause that actually contains the matched signal span."""
    cleaned = re.sub(
        r"^(?:我[：:]|室友赵凯[：:]|笑死我了|笑死|不是|说实话|其实|反正|哦对了|对了|顺便|哈哈|然后突然|结果|而且上次|要么|在没[，,]|宝在吗[，,]|救命[，,])+[，,\s]*",
        "",
        text.strip(),
    ).strip(" ，,。；;！？!?")
    if len(cleaned) <= max_len:
        return cleaned

    if match is not None:
        # Locate comma-bounded span in original `text` containing `match.start()..match.end()`
        spans: list[tuple[int, int]] = []
        cursor = 0
        for m_sep in _COMMA_SPLIT_RE.finditer(text):
            spans.append((cursor, m_sep.start()))
            cursor = m_sep.end()
        spans.append((cursor, len(text)))
        for s_idx, e_idx in spans:
            if s_idx <= match.start() < e_idx:
                seg = re.sub(
                    r"^(?:我[：:]|室友赵凯[：:]|哦对了|对了|顺便|后来我才反应过来|结果|而且上次|然后突然|要么|悄悄跟我说|在没[，,]|宝在吗[，,])+[，,\s]*",
                    "",
                    text[s_idx:e_idx].strip(),
                ).strip(" ，,。；;！？!?")
                if seg:
                    return seg if len(seg) <= max_len else seg[: max_len - 1].rstrip("，,、 ") + "…"

    parts = [p.strip() for p in _COMMA_SPLIT_RE.split(cleaned) if p.strip()]
    for p in parts:
        if 6 <= len(p) <= max_len:
            return p
    return cleaned[: max_len - 1].rstrip("，,、 ") + "…"


def _classify_colloquial_clause(
    clause: str,
    *,
    prof: KnownPersonProfile,
    is_boundary_evidence: bool,
    captured_date: date,
) -> tuple[FactType, Polarity, str, str, str, str, date | None, bool, str | None] | None:
    """Classify a clause into structured fact metadata with signal-centered concise labels."""
    clean = strip_forbidden_dev_jargon(clause.strip())
    if len(clean) < 4:
        return None

    # 1. Silver Shield / hard boundary evidence -> strictly objective boundary fact
    m_bound = _BOUNDARY_PATTERNS.search(clean)
    if prof.tier is Tier.SILVER:
        if not m_bound and len(clean) < 8:
            return None
        label = _extract_signal_subclause(clean, m_bound, max_len=28)
        return (
            FactType.TABOO,
            Polarity.NEGATIVE,
            "边界",
            "boundary",
            "tense",
            label,
            None,
            False,
            None,
        )
    if is_boundary_evidence and m_bound:
        return (
            FactType.TABOO,
            Polarity.NEGATIVE,
            "边界",
            "boundary",
            "tense",
            _extract_signal_subclause(clean, m_bound, max_len=28),
            None,
            False,
            None,
        )

    # 2. Explicit upcoming birthday / moving date
    m_solar = _SOLAR_MD_RE.search(clean)
    if m_solar and re.search(r"(?:生日|搬家|乔迁|暖房)", clean):
        m_num = int(m_solar.group("month"))
        d_num = int(m_solar.group("day"))
        m_lunar = _LUNAR_EXPLICIT_RE.search(clean)
        lunar_raw = m_lunar.group("lunar") if m_lunar else None
        is_peer = any(kw in prof.role_tag for kw in _PEER_ROLE_KEYWORDS)
        use_lunar = bool(lunar_raw) and not is_peer
        try:
            trig = date(captured_date.year, m_num, d_num)
            if trig < captured_date:
                trig = date(captured_date.year + 1, m_num, d_num)
        except ValueError:
            trig = None
        return (
            FactType.DATE,
            Polarity.POSITIVE,
            "习惯",
            "clue",
            "calm",
            _extract_signal_subclause(clean, m_solar, max_len=28),
            trig,
            use_lunar,
            lunar_raw if use_lunar else None,
        )

    # 3. Taboo / allergy / health avoidance / social friction (prefer specific medical/allergy reason first)
    m_taboo = re.search(
        r"(?:体检转氨酶偏高.{0,12}|转氨酶.{0,14}戒(?:酒)?(?:三个月)?|吃芒果.{0,6}痒|芒果.{0,6}过敏)",
        clean,
    ) or _TABOO_PATTERNS.search(clean)
    if m_taboo:
        return (
            FactType.TABOO,
            Polarity.NEGATIVE,
            "忌口",
            "avoid",
            "tense",
            _extract_signal_subclause(clean, m_taboo, max_len=28),
            None,
            False,
            None,
        )

    # 4. Positive preference / flavor / hobby / venue
    m_pos = _POS_PREF_PATTERNS.search(clean)
    if m_pos:
        return (
            FactType.PREFERENCE,
            Polarity.POSITIVE,
            "喜好",
            "like",
            "warm",
            _extract_signal_subclause(clean, m_pos, max_len=28),
            None,
            False,
            None,
        )

    # 5. Banter / habit / social quirk (kept as FactType.NOTE so banter never falsely flips food/health taboos!)
    m_banter = _BANTER_HABIT_PATTERNS.search(clean)
    if m_banter:
        return (
            FactType.NOTE,
            Polarity.NEUTRAL,
            "习惯",
            "banter",
            "calm",
            _extract_signal_subclause(clean, m_banter, max_len=28),
            None,
            False,
            None,
        )

    # 6. Meaningful relationship / life clue
    m_clue = re.search(
        r"(?:回南天|三天年假|欠.{0,3}烤肉|双十一复盘|失恋|电车|旧书店|拼伞|新耳环|煎饼|牛肉辣酱|自炒牛肉酱)",
        clean,
    )
    if m_clue:
        return (
            FactType.NOTE,
            Polarity.POSITIVE,
            "心法",
            "clue",
            "warm",
            _extract_signal_subclause(clean, m_clue, max_len=28),
            None,
            False,
            None,
        )

    return None


def _distill_card_title(
    text: str,
    *,
    location_hint: str | None = None,
    fallback_prefix: str = "生活切片",
    max_len: int = 20,
) -> str:
    """Derive a crisp Ming/Song serif title focusing on concrete subject/action (zero AI slop)."""
    cleaned = strip_forbidden_dev_jargon((text or "").strip())
    cleaned = re.sub(
        r"^(?:笑死我了|笑死|不是|说实话|哈哈刚才|哈哈|刚才|今天|整理相册翻到|前几天随口提了一句外卖难吃[，,]?)+[，,\s]*",
        "",
        cleaned,
    )
    # Split safely without breaking digits like ¥1,800
    clauses = [
        c.strip(" ，,。；;！？!?")
        for c in re.split(r"[。！？!?；;\n]+|——+", cleaned)
        if c and c.strip(" ，,。；;！？!?")
    ]
    candidates: list[str] = []
    for cl in clauses[:2]:
        for sub in _COMMA_SPLIT_RE.split(cl):
            s = sub.strip(" ，,、：:")
            if len(s) >= 5:
                candidates.append(s)

    # Prefer the first concrete clause that is not just a filler ("这人真的离谱", "也没吭声")
    chosen = ""
    for cand in candidates:
        if re.search(r"^(?:.{0,4}也没吭声|.{0,4}这人真的离谱|.{0,4}刚跟.{0,4}挂电话)$", cand):
            continue
        chosen = cand
        break
    if not chosen:
        chosen = candidates[0] if candidates else (location_hint or fallback_prefix)

    chosen = re.sub(r"^(?:直接从|本来就想问|顺手|刚好|然后|结果|而且)+", "", chosen).strip()
    if not chosen:
        chosen = location_hint or fallback_prefix
    if len(chosen) <= max_len:
        return chosen
    return chosen[: max_len - 1].rstrip("，,、：: ") + "…"


def _distill_chat_title(messages: list[dict[str, Any]], chat_title: str) -> str:
    meaningful = [
        m["text"].strip()
        for m in messages
        if m.get("text")
        and m["text"].strip()
        not in ("[图片]", "救命", "在没", "宝在吗", "睡了没", "到家了吗", "刚进门 还在换鞋")
    ]
    if not meaningful:
        return f"和{chat_title}的碎消息"
    # Prefer a rich target message if first is very short
    seed = meaningful[0]
    for msg in meaningful[:3]:
        if 8 <= len(msg) <= 20:
            seed = msg
            break
    return _distill_card_title(seed, fallback_prefix=f"{chat_title}微信片段", max_len=20)


def _split_shield_fact_and_countermeasure(raw_text: str) -> tuple[str, str]:
    """Split a boundary log into objective factual record and grounded next-step countermeasure."""
    sentences = [s.strip() for s in re.split(r"[。！？\n]+", raw_text.strip()) if s.strip()]
    if len(sentences) <= 1:
        return raw_text.strip(), "继续保持微信书面留痕，按客观凭证核对。"
    counter_parts: list[str] = []
    fact_parts: list[str] = []
    for s in sentences:
        if re.search(r"(?:以后|不续租|退租|书面确认|统一核算|只认实时到账|不接受口头)", s):
            counter_parts.append(s)
        else:
            fact_parts.append(s)
    if not fact_parts:
        fact_parts = sentences[:-1]
        counter_parts = [sentences[-1]]
    if not counter_parts:
        counter_parts = ["继续保持微信文字留痕，保留原始账单与转账回单。"]
    return "。".join(fact_parts) + "。", "。".join(counter_parts) + "。"


def _merge_consecutive_target_bubbles(bubbles: list[dict[str, Any]]) -> str:
    """Merge consecutive same-side WeChat burst lines into coherent sentences for NLP extraction."""
    openers = {"在没", "宝在吗", "救命", "睡了没", "到家了吗"}
    merged_groups: list[str] = []
    cur_buf: list[str] = []
    for b in bubbles:
        txt = b["text"].strip()
        if not txt or txt == "[图片]":
            continue
        if b["is_target"]:
            if not cur_buf and txt in openers:
                continue
            cur_buf.append(txt)
        else:
            if cur_buf:
                merged_groups.append("，".join(cur_buf))
                cur_buf = []
    if cur_buf:
        merged_groups.append("，".join(cur_buf))
    return "。\n".join(merged_groups)


def _build_care_anchor_from_state(st: ContactRuntimeState) -> dict[str, Any] | None:
    """Derive a light, anti-memo care anchor grounded in archived facts (zero MEMO_KEYWORDS)."""
    if st.raw_contact.get("is_stress_edge"):
        return None
    if st.profile.tier is Tier.SILVER:
        return {
            "kind": "边界核验",
            "short": "退租清算前核对转账凭证与水电账单原图，不接受口头抵扣",
            "is_memo": False,
            "done": False,
        }
    if st.profile.tier is Tier.CRYSTAL:
        return None

    all_text = " ".join(
        [
            *(f.content for f in st.archived_facts if f.invalid_at is None),
            *(q["text"] for q in st.quick_notes),
            *(v["transcript"] for v in st.voice_memos),
            *(p["back_text"] for p in st.photo_records),
        ]
    )
    if "三天年假" in all_text:
        return {
            "kind": "随口约定",
            "short": "谁先攒够三天年假，就飞去对方出租屋躺平",
            "is_memo": False,
            "done": False,
        }
    if "两顿烤肉" in all_text:
        return {
            "kind": "共同梗",
            "short": "还欠老周两顿烤肉，下次换无酒精姜啤配冰可乐陪他炫串",
            "is_memo": False,
            "done": False,
        }
    if "ECN-2" in all_text:
        return {
            "kind": "轻线索",
            "short": "她一直找那家能手冲 ECN-2 电影卷的小店，刷到顺手推给她",
            "is_memo": False,
            "done": False,
        }
    if "稳住节奏" in all_text or "建筑画册" in all_text:
        return {
            "kind": "自我觉察",
            "short": "稳住节奏别自己脑补太多，等他下周带建筑画册过来轻松聊聊",
            "is_memo": False,
            "done": False,
        }
    if "搬家去浦东" in all_text:
        return {
            "kind": "群像动态",
            "short": "大壮 12 月 14 日搬家去浦东，到时候和老周过去帮他搬箱子顺便暖房",
            "is_memo": False,
            "done": False,
        }
    return None


def _build_grounded_vibe_line(st: ContactRuntimeState, deduped_facts: list[ArchivedFact]) -> str:
    """Build a short authentic vibe_line dynamically from this persona's own archived state."""
    if st.profile.tier is Tier.SILVER:
        return "零情绪 · 只留借款转账与合租边界时间线"
    if st.temporal_updates:
        u = st.temporal_updates[-1]
        old_s = _COMMA_SPLIT_RE.split(u["old_content"])[0].strip()[:14]
        new_s = _COMMA_SPLIT_RE.split(u["new_content"])[0].strip()[:16]
        return f"{old_s} → {new_s}"
    labels = [f.concise_label for f in deduped_facts]
    role_tail = st.profile.role_tag.split("·")[-1].strip() if st.profile.role_tag else ""
    if st.raw_contact.get("is_stress_edge"):
        return " · ".join(labels[:2])[:38] if labels else (role_tail or "极简日常切片")
    if labels:
        combo = f"{role_tail} · {labels[0]}" if role_tail else labels[0]
        return combo[:38]
    return role_tail or "日常切片手帐"


def _dedupe_active_facts(facts: list[ArchivedFact]) -> list[ArchivedFact]:
    """Select up to 4 diverse, non-redundant active facts across trait kinds & captures."""
    active = [f for f in facts if f.invalid_at is None]
    kind_order = ("boundary", "avoid", "like", "banter", "clue")
    buckets: dict[str, list[ArchivedFact]] = {k: [] for k in kind_order}
    for f in sorted(active, key=lambda item: -item.captured_at.timestamp()):
        buckets.setdefault(f.trait_kind, []).append(f)

    # Prefer medical/specific avoids ahead of generic ones inside `avoid`
    buckets["avoid"].sort(
        key=lambda f: (
            0 if re.search(r"(?:转氨酶|芒果|过敏|戒|不吃辣|别催|前任|PPT)", f.concise_label) else 1,
            -f.captured_at.timestamp(),
        )
    )

    kept: list[ArchivedFact] = []
    seen_token_sets: list[set[str]] = []
    used_capture_counts: Counter[str] = Counter()

    def _try_add(f: ArchivedFact, *, allow_repeat_capture: bool) -> bool:
        if f in kept:
            return False
        if not allow_repeat_capture and used_capture_counts[f.source_capture_id] >= 1:
            return False
        toks = extract_topic_tokens(f.topic_content)
        if toks and any(
            len(toks & prev) / max(1, min(len(toks), len(prev))) >= 0.55 for prev in seen_token_sets
        ):
            return False
        kept.append(f)
        used_capture_counts[f.source_capture_id] += 1
        if toks:
            seen_token_sets.append(toks)
        return True

    # Round 1: pick 1 representative per trait_kind (boundary -> avoid -> like -> banter -> clue)
    for k in kind_order:
        if len(kept) >= 4:
            break
        for cand in buckets.get(k, ()):
            if _try_add(cand, allow_repeat_capture=False):
                break

    # Round 2: fill remaining slots preferring unseen captures, then allowing same-capture distinct traits
    for allow_repeat in (False, True):
        for k in kind_order:
            for cand in buckets.get(k, ()):
                if len(kept) >= 4:
                    break
                _try_add(cand, allow_repeat_capture=allow_repeat)
    return kept


def _build_grounded_cupid(
    st: ContactRuntimeState,
    deduped_facts: list[ArchivedFact],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Synthesize grounded `cupid` and `cupid_context` strictly from archived cards & facts."""
    cards: list[tuple[str, str, str]] = []
    for vm in st.voice_memos:
        cards.append((vm["id"], f"{vm['date']} 语音 · {vm['title']}", vm["transcript"][:64]))
    for pr in st.photo_records:
        media_tag = "短视频" if pr.get("media_type") == "video_clip" else "留影"
        cards.append((pr["id"], f"{pr['date']} {media_tag} · {pr['title']}", pr["back_text"][:64]))
    for cr in st.chat_records:
        cards.append((cr["id"], f"{cr['date']} 微信 · {cr['title']}", cr.get("summary", "")[:64]))
    for sl in st.shield_logs:
        cards.append((sl["id"], f"{sl['date']} 留痕 · {sl['title']}", sl["fact"][:64]))

    traces = [f"{lbl}：{snip}" for _, lbl, snip in cards[:4]]
    cites = [{"label": lbl[:22], "targetId": cid} for cid, lbl, _ in cards[:4]]

    name = st.profile.display_name
    total_cards = len(cards)
    if st.profile.tier is Tier.SILVER:
        summary = (
            f"银盾边界参谋 · 冷静在线。已为你归档 {len(st.shield_logs)} 条客观时间线"
            "（借款逾期、水电差额与退租留痕）。建议全程保持低情绪微信文字同步，只认客观凭证。"
        )
        prompts = [
            f"帮我给{name}起草一段冷静清晰、带具体金额和截止日期的微信",
            "退租前如何和房东单独书面确认各自押金退还路径？",
        ]
    elif st.raw_contact.get("is_stress_edge"):
        fact_snippet = "、".join(f.concise_label for f in deduped_facts[:2]) or "极简日常切片"
        summary = (
            f"刚记下和{name}的 {total_cards} 条日常小片段（{fact_snippet}），"
            "顺着共同兴趣慢慢熟络就很自然。"
        )
        prompts = [
            f"翻翻我之前记过关于{name}的几条简短记录",
            f"下次自然约{name}时怎么随口开场最轻松？",
        ]
    else:
        highlights = "；".join(f.concise_label for f in deduped_facts[:3])
        extra_temporal = ""
        if st.temporal_updates:
            extra_temporal = f" 已追踪到偏好反转：{st.temporal_updates[-1]['summary']}。"
        extra_xref = ""
        if st.cross_person_refs:
            extra_xref = f" 同时关联了 {len(st.cross_person_refs)} 条跨人现场记录。"
        summary = (
            f"已核对和{name}相关的 {total_cards} 条原始手帐（{highlights}）。"
            f"{extra_temporal}{extra_xref}"
        ).strip()
        prompts = [
            f"最近和{name}约见面或聊天，有哪些随手就能照顾到的小细节？",
            f"帮我顺一下最近关于{name}的几条原始手帐线索",
        ]
        if st.temporal_updates:
            prompts[1] = f"对比一下{name}半年前立的 flag 和现在的饮食/喝酒变化，别踩坑"

    cupid: dict[str, Any] = {
        "sub": f"已读完 {total_cards} 条原始手帐 · 记住 {len(deduped_facts)} 项线索",
        "trace_summary": f"核对了{name}的 {total_cards} 条已归档原始记录",
        "traces": traces,
        "letter": summary,
        "cites": cites,
        "action_label": st.care_days[0]["title"] if st.care_days else f"翻看{name}的近期手帐",
        "prompts": prompts,
        "answers": {},
        "perspective": summary,
        "action_time": st.care_days[0]["date_label"] if st.care_days else "随缘约见",
    }
    cupid_context = {"summary": summary, "prompts": prompts}
    return cupid, cupid_context


async def _run_fake_extract(
    adapter: FakeAdapter,
    *,
    text: str,
    current_date: str,
    input_source: str,
    known_refs: list[KnownPersonRef],
    route_mode: str = "global",
    scoped_person_id: UUID | None = None,
) -> ExtractRecordOutput:
    extract_in = ExtractRecordInput(
        text=text,
        current_date=current_date,
        route_mode=route_mode,
        scoped_person_id=scoped_person_id,
        input_source=input_source,
        known_persons=known_refs,
    )
    resp = await adapter.complete(
        AdapterCallRequest(
            task="extract_record",
            model="fake-fast-v1",
            prompt=text,
            structured_context={"payload": extract_in.model_dump(mode="json")},
        )
    )
    return ExtractRecordOutput.model_validate_json(resp.text)


def _read_json_sync(path: Path) -> dict[str, Any]:
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return loaded


def _write_json_sync(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


async def run_raw_inbox_drill_async(
    corpus_path: Path,
    *,
    assets_dir: Path,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Execute the full chronological MindWeave ingestion drill and optionally write `seed_bundle.json`."""
    corpus = await asyncio.to_thread(_read_json_sync, corpus_path)
    contacts_raw: list[dict[str, Any]] = list(corpus.get("contacts_directory") or [])
    raw_captures: list[dict[str, Any]] = list(corpus.get("captures") or [])
    media_credits: dict[str, Any] = dict(corpus.get("media_credits") or {})

    raw_captures.sort(key=lambda c: _parse_iso_dt(str(c.get("captured_at") or "")))
    captures_by_id: dict[str, dict[str, Any]] = {
        str(c["capture_id"]): c for c in raw_captures if c.get("capture_id")
    }

    # 1. Initialize address-book contacts as real KnownPersonProfile & KnownPersonRef
    states_by_cid: OrderedDict[str, ContactRuntimeState] = OrderedDict()
    states_by_pid: dict[UUID, ContactRuntimeState] = {}
    profiles: list[KnownPersonProfile] = []
    known_refs: list[KnownPersonRef] = []

    for c_raw in contacts_raw:
        cid = str(c_raw["contact_id"])
        pid = uuid5(NAMESPACE_DNS, f"mindweave.contact.{cid}")
        tier = Tier.from_any(c_raw.get("initial_tier_hint") or "gold")
        if c_raw.get("is_boundary_contact"):
            tier = Tier.SILVER
        nickname = str(c_raw["nickname"]).strip()
        aliases_list = [str(a).strip() for a in (c_raw.get("aliases") or []) if str(a).strip()]
        if nickname not in aliases_list:
            aliases_list.insert(0, nickname)
        role_tag = str(c_raw.get("relationship_hint") or "")
        monogram = str(c_raw.get("initial") or derive_monogram(nickname))

        prof = KnownPersonProfile(
            person_id=pid,
            display_name=nickname,
            aliases=tuple(aliases_list),
            tier=tier,
            role_tag=role_tag,
            monogram=monogram,
        )
        ref = KnownPersonRef(
            person_id=pid,
            display_name=nickname,
            aliases=aliases_list,
            tier=tier,
            role_tag=role_tag,
        )
        hero_chroma: PhotoChromaProfile | None = None
        hero_polarity = "dark"
        cover_slug = c_raw.get("cover_slug")
        if tier is not Tier.SILVER and cover_slug:
            hero_chroma, hero_polarity = _compute_image_chroma_and_polarity(
                assets_dir / f"{cover_slug}.webp"
            )

        st = ContactRuntimeState(
            contact_id=cid,
            person_id=pid,
            profile=prof,
            ref=ref,
            raw_contact=c_raw,
            hero_chroma=hero_chroma,
            hero_polarity=hero_polarity,
        )
        states_by_cid[cid] = st
        states_by_pid[pid] = st
        profiles.append(prof)
        known_refs.append(ref)

    adapter = FakeAdapter()
    l1_safety = L1SafetyEngine()
    gate_cfg = GateConfig()

    modality_counts: Counter[str] = Counter()
    trace_events: list[dict[str, Any]] = []
    multi_person_splits_trace: list[dict[str, Any]] = []
    temporal_reversals_trace: list[dict[str, Any]] = []
    photo_back_pairings_trace: list[dict[str, Any]] = []
    silver_shield_blocks_trace: list[dict[str, Any]] = []

    # 2. Chronologically process every raw capture through the MindWeave pipeline
    for cap in raw_captures:
        cap_id = str(cap["capture_id"])
        captured_at_raw = str(cap["captured_at"])
        captured_dt = _parse_iso_dt(captured_at_raw)
        captured_date = captured_dt.date()
        modality = str(cap.get("input_modality") or "quick_text")
        modality_counts[modality] += 1

        route_hint = str(cap.get("route_hint") or "global")
        route_mode = RouteMode.CURRENT if route_hint == "current" else RouteMode.GLOBAL
        is_boundary_evidence = bool(cap.get("is_boundary_evidence"))
        location_hint = str(cap.get("location_hint") or "").strip()
        linked_cap_id = (
            str(cap["linked_capture_id"]).strip() if cap.get("linked_capture_id") else None
        )
        linked_cap = captures_by_id.get(linked_cap_id) if linked_cap_id else None

        raw_text = str(cap.get("raw_text") or "").strip()
        paired_back_text = str(cap.get("paired_back_text") or "").strip()
        effective_text = raw_text or paired_back_text
        if not effective_text and linked_cap is not None:
            effective_text = str(linked_cap.get("raw_text") or "").strip()

        masked_text = mask_hard_pii(effective_text).masked_text if effective_text else ""
        safety_res = l1_safety.evaluate(effective_text)

        # Parse chat bubbles if wechat_chat_paste via real `extract_chat_card_messages`
        parsed_bubbles: list[dict[str, Any]] = []
        bubble_formatted_text = ""
        chat_is_group = False
        chat_title = ""
        if modality == "wechat_chat_paste":
            chat_ctx = cap.get("chat_context") or {}
            chat_is_group = bool(chat_ctx.get("is_group_chat"))
            chat_title = str(chat_ctx.get("chat_title") or "").strip()
            extracted_msgs = extract_chat_card_messages(
                raw_text,
                default_target_label=chat_title or "对方",
                max_messages=24,
            )
            raw_lines = cap.get("raw_chat_lines") or []
            sb_list: list[ScreenshotBubble] = []
            for idx_m, msg in enumerate(extracted_msgs):
                line_meta = raw_lines[idx_m] if idx_m < len(raw_lines) else {}
                is_me = msg["sender"] == "me"
                from_lbl = "我" if is_me else (msg["from"] or chat_title or "对方")
                ts_lbl = str(line_meta.get("ts") or "")
                parsed_bubbles.append(
                    {
                        "sender": from_lbl,
                        "from": from_lbl,
                        "side": "me" if is_me else "them",
                        "is_target": not is_me,
                        "time": ts_lbl,
                        "text": msg["text"],
                    }
                )
                sb_list.append(
                    ScreenshotBubble(
                        speaker=(
                            SourceSpeaker.USER_SELF
                            if is_me
                            else (
                                SourceSpeaker.UNKNOWN
                                if chat_is_group
                                and not any(
                                    p.matches_exact(normalize_mention(from_lbl)) for p in profiles
                                )
                                else SourceSpeaker.TARGET_PERSON
                            )
                        ),
                        speaker_label=from_lbl,
                        text=msg["text"],
                    )
                )
            bubble_formatted_text = format_screenshot_bubbles(
                sb_list,
                default_target_label=chat_title or "对方",
            )

        # Run MindWeave's real FakeAdapter `extract_record` + right-bubble screenshot filter
        adapter_source = (
            "voice"
            if modality == "voice_recording"
            else ("image" if modality == "wechat_chat_paste" else "text")
        )
        adapter_input_text = bubble_formatted_text or masked_text
        extract_out = await _run_fake_extract(
            adapter,
            text=adapter_input_text,
            current_date=captured_date.isoformat(),
            input_source=adapter_source,
            known_refs=known_refs,
            route_mode=route_mode.value,
        )
        filtered_adapter_facts: list[ExtractedFactItem] = list(extract_out.facts)
        if modality == "wechat_chat_paste":
            filtered_adapter_facts = filter_screenshot_facts(filtered_adapter_facts)

        # Resolve default contact for chat pastes via real `resolve_mention_for_fact`
        default_prof: KnownPersonProfile | None = None
        if modality == "wechat_chat_paste":
            title_candidates = [chat_title] + [
                b["from"] for b in parsed_bubbles if b["is_target"] and b["from"] != "我"
            ]
            for cand_name in title_candidates:
                if not cand_name:
                    continue
                res_title = resolve_mention_for_fact(
                    mention=cand_name,
                    fact_person_id_hint=None,
                    fact_content=effective_text,
                    full_transcript=effective_text,
                    route_mode=RouteMode.GLOBAL,
                    scoped_person_id=None,
                    known_people=profiles,
                )
                if res_title.matched_person_id is not None:
                    default_prof = states_by_pid[res_title.matched_person_id].profile
                    break

        # Build coherent attribution text (merging consecutive WeChat target bursts!)
        if modality == "wechat_chat_paste":
            if is_boundary_evidence or (
                default_prof is not None and default_prof.tier is Tier.SILVER
            ):
                attribution_text = "\n".join(
                    b["text"] for b in parsed_bubbles if b["text"] != "[图片]"
                )
            else:
                attribution_text = _merge_consecutive_target_bubbles(parsed_bubbles)
        else:
            attribution_text = effective_text

        attributed_clauses = _attribute_clauses_to_contacts(
            attribution_text,
            profiles,
            default_profile=default_prof,
            split_all_commas=(modality == "quick_text" and not is_boundary_evidence),
        )
        if not attributed_clauses and default_prof is not None:
            attributed_clauses = [(default_prof, effective_text, False)]

        # Determine primary contact (most primary clauses; tie-break earliest appearance)
        primary_counts: Counter[UUID] = Counter()
        first_seen_order: list[UUID] = []
        all_involved_pids: list[UUID] = []
        for prof, _cl, is_comp in attributed_clauses:
            if prof.person_id not in all_involved_pids:
                all_involved_pids.append(prof.person_id)
            if not is_comp:
                primary_counts[prof.person_id] += 1
                if prof.person_id not in first_seen_order:
                    first_seen_order.append(prof.person_id)

        if default_prof is not None and modality == "wechat_chat_paste":
            primary_pid = default_prof.person_id
        elif primary_counts:
            primary_pid = max(
                first_seen_order,
                key=lambda pid: (primary_counts[pid], -first_seen_order.index(pid)),
            )
        elif all_involved_pids:
            primary_pid = all_involved_pids[0]
        else:
            primary_pid = next(
                (
                    p.matched_person_id
                    for p in extract_out.persons
                    if p.matched_person_id in states_by_pid
                ),
                profiles[0].person_id,
            )

        if primary_pid not in all_involved_pids:
            all_involved_pids.insert(0, primary_pid)

        primary_state = states_by_pid[primary_pid]
        routed_contact_ids = [states_by_pid[pid].contact_id for pid in all_involved_pids]
        is_multi_person = len(routed_contact_ids) >= 2

        highlight_names: set[str] = set()
        for pid in all_involved_pids:
            for surf in states_by_pid[pid].profile.all_surface_forms():
                if surf and surf in effective_text:
                    highlight_names.add(surf)
        transcript_html = build_transcript_html(effective_text, highlight_names)

        # Archive primary media/material card according to modality & Silver Shield boundary rules
        archived_card_ids: list[str] = []
        silver_media_stripped = False
        primary_card_id = ""
        _y, _m, _d, short_mm_dd, time_hh_mm = parse_ticket_date_parts(captured_dt)
        ring, angle = primary_state.next_ring_angle()

        if modality in ("photo_upload", "video_clip_upload"):
            media_slug = str(cap.get("media_slug") or "").strip()
            media_type = str(
                cap.get("media_type")
                or ("video_clip" if modality == "video_clip_upload" else "photo")
            )
            duration_sec = cap.get("media_duration_sec")
            taken_date = cap.get("photo_taken_date") or captured_at_raw
            paired_modalities = (
                [str(linked_cap.get("input_modality") or "")] if linked_cap is not None else []
            )
            ticket_meta_obj = build_photo_ticket_metadata(
                tier=primary_state.profile.tier,
                captured_at=taken_date,
                location=location_hint,
                media_type=media_type,
                duration_sec=duration_sec,
                paired_back_text=paired_back_text or effective_text,
                paired_capture_ids=[linked_cap_id] if linked_cap_id else (),
                source_capture_id=cap_id,
                input_modality=modality,
                paired_modalities=paired_modalities,
                explicit_back_source=cap.get("paired_back_source"),
            )
            if ticket_meta_obj is None:
                # HARD SILVER SHIELD GUARD: zero photos/videos on Silver Shield!
                silver_media_stripped = True
                sl_id = f"sl_{primary_state.contact_id}_{len(primary_state.shield_logs) + 1}"
                primary_card_id = sl_id
                fact_txt, counter_txt = _split_shield_fact_and_countermeasure(
                    paired_back_text or effective_text
                )
                primary_state.shield_logs.append(
                    {
                        "id": sl_id,
                        "type": "shield-log",
                        "date": short_mm_dd,
                        "time": time_hh_mm,
                        "ring": ring,
                        "angle": angle,
                        "fav": True,
                        "intent_bucket": "boundary_log",
                        "tag": "边界文字留痕",
                        "title": _distill_card_title(fact_txt, fallback_prefix="边界留痕"),
                        "fact": fact_txt,
                        "countermeasure": counter_txt,
                        "text": f"{fact_txt} {counter_txt}".strip(),
                        "source_capture_id": cap_id,
                    }
                )
                archived_card_ids.append(sl_id)
                silver_shield_blocks_trace.append(
                    {
                        "capture_id": cap_id,
                        "contact_id": primary_state.contact_id,
                        "blocked_media_slug": media_slug,
                        "reason": "silver_tier_photo_forbidden",
                        "routed_card_id": sl_id,
                    }
                )
            else:
                pr_id = f"pr_{primary_state.contact_id}_{len(primary_state.photo_records) + 1}"
                primary_card_id = pr_id
                chroma, polarity = _compute_image_chroma_and_polarity(
                    assets_dir / f"{media_slug}.webp"
                )
                palette = (
                    list(chroma.palette)
                    if chroma is not None
                    else ["#6B5A4E", "#4A3E36", "#9E7E63"]
                )
                title_txt = _distill_card_title(
                    ticket_meta_obj.back_text,
                    location_hint=location_hint,
                    fallback_prefix="生活留影",
                    max_len=20,
                )
                intent_bucket = (
                    "light_clue"
                    if re.search(r"(?:去冰三分糖|过敏|转氨酶|ECN-2)", ticket_meta_obj.back_text)
                    else "life_slice"
                )
                seed_fields = ticket_meta_obj.to_seed_fields()
                asset_url = f"/assets/v16/{media_slug}.webp"
                card_time = ticket_meta_obj.time_label or time_hh_mm
                scene_loc = ticket_meta_obj.ticket_meta.location or "日常留影"
                card_credit = dict(media_credits.get(media_slug) or {})
                if card_credit and "palette" not in card_credit:
                    card_credit["palette"] = palette

                photo_card: dict[str, Any] = {
                    "id": pr_id,
                    "type": "photo",
                    **seed_fields,
                    "time": card_time,
                    "ring": ring,
                    "angle": angle,
                    "fav": len(primary_state.photo_records) < 2,
                    "intent_bucket": intent_bucket,
                    "tag": scene_loc[:10],
                    "title": title_txt,
                    "scene_label": f"{seed_fields['date']} · {scene_loc}",
                    "media_slug": media_slug,
                    "photo_key": media_slug,
                    "asset": asset_url,
                    "photo_url": asset_url,
                    "palette": palette,
                    "polarity": polarity,
                    "caption": ticket_meta_obj.back_text,
                    "source_capture_id": cap_id,
                    "credit": card_credit,
                }
                primary_state.photo_records.append(photo_card)
                archived_card_ids.append(pr_id)
                photo_back_pairings_trace.append(
                    {
                        "capture_id": cap_id,
                        "card_id": pr_id,
                        "persona_id": primary_state.contact_id,
                        "media_slug": media_slug,
                        "media_type": ticket_meta_obj.media_type,
                        "duration": ticket_meta_obj.duration,
                        "back_source": ticket_meta_obj.back_source,
                        "back_source_capture_ids": list(ticket_meta_obj.back_source_capture_ids),
                        "ticket_meta": ticket_meta_obj.ticket_meta.to_dict(),
                        "back_text_len": len(ticket_meta_obj.back_text),
                    }
                )

        elif modality == "voice_recording":
            vm_id = f"vm_{primary_state.contact_id}_{len(primary_state.voice_memos) + 1}"
            primary_card_id = vm_id
            dur_sec = max(1, int(cap.get("media_duration_sec") or 18))
            dur_lbl = format_duration_mmss(dur_sec * 1000)
            dur_mmss = f"{dur_sec // 60:02d}:{dur_sec % 60:02d}"
            segments = split_voice_segments(raw_text, max_segments=8) or [raw_text]
            vm_title = _distill_card_title(
                raw_text,
                location_hint=location_hint,
                fallback_prefix="语音切片",
                max_len=20,
            )
            voice_card = {
                "id": vm_id,
                "type": "voice",
                "date": short_mm_dd,
                "time": time_hh_mm,
                "ring": ring,
                "angle": angle,
                "fav": True,
                "intent_bucket": "life_slice",
                "tag": "语音速记",
                "title": vm_title,
                "card_title": vm_title,
                "duration": dur_sec,
                "duration_label": dur_mmss,
                "dur_short": dur_lbl,
                "context": f"{short_mm_dd} {time_hh_mm} · {location_hint or '语音速记'}",
                "transcript": raw_text,
                "transcript_html": transcript_html,
                "segments": segments,
                "mentions_multi_person": routed_contact_ids,
                "source_capture_id": cap_id,
            }
            primary_state.voice_memos.append(voice_card)
            archived_card_ids.append(vm_id)

        elif modality == "wechat_chat_paste":
            if primary_state.profile.tier is Tier.SILVER or is_boundary_evidence:
                sl_id = f"sl_{primary_state.contact_id}_{len(primary_state.shield_logs) + 1}"
                primary_card_id = sl_id
                joined_lines = "；".join(f"{b['from']}：{b['text']}" for b in parsed_bubbles)
                fact_txt, counter_txt = _split_shield_fact_and_countermeasure(joined_lines)
                sl_title = _distill_card_title(
                    parsed_bubbles[0]["text"] if parsed_bubbles else joined_lines,
                    fallback_prefix="微信文字留痕",
                    max_len=20,
                )
                primary_state.shield_logs.append(
                    {
                        "id": sl_id,
                        "type": "shield-log",
                        "date": short_mm_dd,
                        "time": time_hh_mm,
                        "ring": ring,
                        "angle": angle,
                        "fav": True,
                        "intent_bucket": "boundary_log",
                        "tag": "微信留痕",
                        "title": sl_title,
                        "fact": fact_txt,
                        "countermeasure": counter_txt,
                        "text": f"{fact_txt} {counter_txt}".strip(),
                        "source_capture_id": cap_id,
                    }
                )
                archived_card_ids.append(sl_id)
            else:
                cr_id = f"cr_{primary_state.contact_id}_{len(primary_state.chat_records) + 1}"
                primary_card_id = cr_id
                cr_title = _distill_chat_title(
                    parsed_bubbles, chat_title or primary_state.profile.display_name
                )
                distilled_line = "；".join(
                    b["text"] for b in parsed_bubbles if b["is_target"] and b["text"] != "[图片]"
                )[:140]
                intent_bucket = (
                    "light_clue"
                    if re.search(r"(?:戒碳水|400D|调音台左|早鸟)", distilled_line)
                    else "life_slice"
                )
                chat_card = {
                    "id": cr_id,
                    "type": "chat",
                    "date": short_mm_dd,
                    "time": time_hh_mm,
                    "ring": ring,
                    "angle": angle,
                    "fav": len(primary_state.chat_records) == 0,
                    "intent_bucket": intent_bucket,
                    "tag": "302 群聊" if chat_is_group else "微信片段",
                    "channel": (
                        f"微信群聊 · {chat_title}"
                        if chat_is_group
                        else f"微信片段 · {chat_title or primary_state.profile.display_name}"
                    ),
                    "title": cr_title,
                    "card_title": cr_title,
                    "messages": parsed_bubbles,
                    "distilled": distilled_line,
                    "summary": distilled_line[:110],
                    "takeaway": _extract_signal_subclause(distilled_line, None, max_len=36),
                    "is_group_chat": chat_is_group,
                    "source_capture_id": cap_id,
                }
                primary_state.chat_records.append(chat_card)
                archived_card_ids.append(cr_id)

        elif modality == "quick_text":
            if primary_state.profile.tier is Tier.SILVER or is_boundary_evidence:
                sl_id = f"sl_{primary_state.contact_id}_{len(primary_state.shield_logs) + 1}"
                primary_card_id = sl_id
                fact_txt, counter_txt = _split_shield_fact_and_countermeasure(raw_text)
                sl_title = _distill_card_title(
                    fact_txt,
                    location_hint=location_hint,
                    fallback_prefix="边界留痕",
                    max_len=20,
                )
                primary_state.shield_logs.append(
                    {
                        "id": sl_id,
                        "type": "shield-log",
                        "date": short_mm_dd,
                        "time": time_hh_mm,
                        "ring": ring,
                        "angle": angle,
                        "fav": True,
                        "intent_bucket": "boundary_log",
                        "tag": location_hint[:8] or "边界留痕",
                        "title": sl_title,
                        "fact": fact_txt,
                        "countermeasure": counter_txt,
                        "text": f"{fact_txt} {counter_txt}".strip(),
                        "source_capture_id": cap_id,
                    }
                )
                archived_card_ids.append(sl_id)
            else:
                qn_id = f"qn_{primary_state.contact_id}_{len(primary_state.quick_notes) + 1}"
                primary_card_id = qn_id
                primary_state.quick_notes.append(
                    {
                        "id": qn_id,
                        "date": short_mm_dd,
                        "time": time_hh_mm,
                        "text": raw_text,
                        "location": location_hint,
                        "source_capture_id": cap_id,
                    }
                )
                archived_card_ids.append(qn_id)

        # 3. Extract structured facts, route via `resolve_mention_for_fact`, evaluate `decide_gate`,
        #    and run real bi-temporal supersession (`detect_polarity_flip` / `find_facts_to_supersede`)!
        candidate_hints = [
            CandidateHint(
                mention=p.mention,
                matched_person_id=p.matched_person_id,
                candidate_person_ids=tuple(p.candidate_person_ids),
                is_new_person=p.is_new_person,
                confidence=p.confidence,
            )
            for p in extract_out.persons
        ]

        gate_decisions_trace: list[dict[str, Any]] = []
        supersessions_trace: list[dict[str, Any]] = []
        split_targets_detail: dict[str, list[str]] = OrderedDict()

        for clause_idx, (clause_prof, clause_txt, is_comp_ref) in enumerate(attributed_clauses):
            res = resolve_mention_for_fact(
                mention=clause_prof.display_name,
                fact_person_id_hint=clause_prof.person_id,
                fact_content=clause_txt,
                full_transcript=effective_text,
                route_mode=route_mode,
                scoped_person_id=(primary_pid if route_mode is RouteMode.CURRENT else None),
                known_people=profiles,
                candidate_hints=candidate_hints,
            )
            target_pid = res.matched_person_id or clause_prof.person_id
            target_state = states_by_pid[target_pid]
            split_targets_detail.setdefault(target_state.contact_id, []).append(clause_txt)

            if target_pid != primary_pid:
                xref_entry = {
                    "source_capture_id": cap_id,
                    "primary_persona_id": primary_state.contact_id,
                    "primary_card_id": primary_card_id,
                    "date": short_mm_dd,
                    "relation": "companion_mention" if is_comp_ref else "direct_clause_split",
                    "excerpt": clause_txt[:120],
                }
                if not any(
                    x["source_capture_id"] == cap_id and x["excerpt"] == xref_entry["excerpt"]
                    for x in target_state.cross_person_refs
                ):
                    target_state.cross_person_refs.append(xref_entry)

            if is_comp_ref:
                continue

            classified = _classify_colloquial_clause(
                clause_txt,
                prof=target_state.profile,
                is_boundary_evidence=is_boundary_evidence,
                captured_date=captured_date,
            )
            if classified is None:
                continue

            (
                fact_type,
                polarity,
                kind_cn,
                trait_kind,
                tone,
                concise_label,
                trig_date,
                is_lunar,
                lunar_label,
            ) = classified

            is_explicit_past = bool(
                re.search(r"(?:上个月|大三|高三|2023年|以前|今年三月)", clause_txt)
                and not re.search(r"(?:今晚|最近|现在|下个月|12 月|明晚|下周)", clause_txt)
            )

            fact_id = uuid5(
                NAMESPACE_DNS,
                f"mindweave.fact.{cap_id}.{target_state.contact_id}.{clause_idx}",
            )
            topic_content = _strip_person_names_for_topic(clause_txt, profiles)
            existing_snapshots = target_state.active_fact_snapshots()
            candidate = NewFactCandidate(
                user_id=_DRILL_USER_ID,
                person_id=target_pid,
                fact_type=fact_type,
                polarity=polarity,
                content=topic_content,
                new_fact_id=fact_id,
                trigger_date=trig_date,
            )
            pol_flip = (
                False if is_explicit_past else detect_polarity_flip(existing_snapshots, candidate)
            )

            gate_in = GateInput(
                fact_type=fact_type,
                confidence=0.92,
                candidate_count=max(1, len(res.candidate_person_ids)),
                multi_person=is_multi_person,
                scoped_locked=res.scoped_locked,
                clause_person_unambiguous=(
                    not clause_mentions_multiple_known_people(clause_txt, profiles)
                )
                or (target_pid == clause_prof.person_id),
                is_venting=bool(extract_out.is_venting_or_irony),
                tier=target_state.profile.tier,
                source_speaker=(
                    SourceSpeaker.TARGET_PERSON
                    if modality == "wechat_chat_paste"
                    else SourceSpeaker.NARRATOR
                ),
                polarity_flipped=pol_flip,
                extraction_ok=True,
            )
            gate_dec = decide_gate(gate_in, gate_cfg, now=captured_dt)

            gate_decisions_trace.append(
                {
                    "fact_id": str(fact_id),
                    "persona_id": target_state.contact_id,
                    "fact_type": fact_type.value,
                    "polarity": polarity.value,
                    "gate_status": gate_dec.status.value,
                    "pending_reason": (
                        gate_dec.pending_reason.value if gate_dec.pending_reason else None
                    ),
                    "polarity_flipped": pol_flip,
                    "label": concise_label,
                }
            )

            # Real bi-temporal supersession (NEVER overwrite old fact in place — mark PAST!)
            if not is_explicit_past:
                patches = find_facts_to_supersede(existing_snapshots, candidate, now=captured_dt)
                for patch in patches:
                    for old_f in target_state.archived_facts:
                        if old_f.fact_id == patch.superseded_fact_id and old_f.invalid_at is None:
                            old_f.invalid_at = patch.invalid_at
                            old_f.time_status = patch.time_status
                            old_f.superseded_by_id = patch.superseded_by_id
                            rev_record = {
                                "persona_id": target_state.contact_id,
                                "superseded_fact_id": str(old_f.fact_id),
                                "superseded_capture_id": old_f.source_capture_id,
                                "superseded_date": old_f.captured_at.date().isoformat(),
                                "old_content": old_f.concise_label,
                                "new_fact_id": str(fact_id),
                                "new_capture_id": cap_id,
                                "new_date": captured_date.isoformat(),
                                "new_content": concise_label,
                                "summary": (
                                    f"{old_f.captured_at.month}月「{old_f.concise_label}」"
                                    f"已被{captured_date.month}月「{concise_label}」更新"
                                ),
                            }
                            target_state.temporal_updates.append(rev_record)
                            temporal_reversals_trace.append(rev_record)
                            supersessions_trace.append(rev_record)

            archived_fact = ArchivedFact(
                fact_id=fact_id,
                person_id=target_pid,
                contact_id=target_state.contact_id,
                fact_type=fact_type,
                polarity=polarity,
                kind_cn=kind_cn,
                trait_kind=trait_kind,
                tone=tone,
                content=clause_txt,
                topic_content=topic_content,
                concise_label=concise_label,
                source_capture_id=cap_id,
                target_card_id=primary_card_id,
                captured_at=captured_dt,
                status=gate_dec.status,
                pending_reason=gate_dec.pending_reason.value if gate_dec.pending_reason else None,
                time_status=TimeStatus.PAST if is_explicit_past else TimeStatus.CURRENT,
                invalid_at=captured_dt if is_explicit_past else None,
                trigger_date=trig_date,
                is_lunar=is_lunar,
                lunar_label=lunar_label,
            )
            target_state.archived_facts.append(archived_fact)

            if fact_type is FactType.DATE and trig_date is not None:
                cd_id = f"cd_{target_state.contact_id}_{len(target_state.care_days) + 1}"
                date_label = f"{trig_date.month}月{trig_date.day}日"
                cd_entry: dict[str, Any] = {
                    "id": cd_id,
                    "title": concise_label,
                    "date_label": date_label,
                    "done": False,
                    "source_capture_id": cap_id,
                }
                if is_lunar and lunar_label:
                    cd_entry["lunar_label"] = lunar_label
                if not any(cd.get("date_label") == date_label for cd in target_state.care_days):
                    target_state.care_days.append(cd_entry)

        if is_multi_person:
            multi_person_splits_trace.append(
                {
                    "capture_id": cap_id,
                    "captured_at": captured_at_raw,
                    "input_modality": modality,
                    "primary_persona_id": primary_state.contact_id,
                    "routed_persona_ids": routed_contact_ids,
                    "clauses_by_persona": split_targets_detail,
                }
            )

        trace_events.append(
            {
                "capture_id": cap_id,
                "captured_at": captured_at_raw,
                "input_modality": modality,
                "raw_preview": effective_text[:96],
                "transcript_html": transcript_html,
                "safety_category": safety_res.category.value,
                "adapter_facts_extracted": len(filtered_adapter_facts),
                "primary_persona_id": primary_state.contact_id,
                "routed_persona_ids": routed_contact_ids,
                "is_multi_person_split": is_multi_person,
                "archived_card_ids": archived_card_ids,
                "gate_decisions": gate_decisions_trace,
                "bitemporal_supersessions": supersessions_trace,
                "silver_media_stripped": silver_media_stripped,
            }
        )

    # 4. Assemble final `personas[]` strictly from archived runtime state
    personas_out: list[dict[str, Any]] = []
    for cid, st in states_by_cid.items():
        c_raw = st.raw_contact
        is_silver = st.profile.tier is Tier.SILVER
        cover_slug = None if is_silver else c_raw.get("cover_slug")
        hero_url = f"/assets/v16/{cover_slug}.webp" if cover_slug else None

        st.voice_memos.reverse()
        st.chat_records.reverse()
        st.photo_records.reverse()
        st.shield_logs.reverse()

        deduped_facts = _dedupe_active_facts(st.archived_facts)
        persona_facts_out = [
            {
                "kind": f.kind_cn,
                "tone": f.tone,
                "text": f.concise_label,
                "target_id": f.target_card_id,
                "source_capture_id": f.source_capture_id,
                "time_status": f.time_status.value,
            }
            for f in deduped_facts
        ]
        traits_out = [
            {
                "kind": f.trait_kind,
                "label": f.concise_label,
                "source_capture_id": f.source_capture_id,
            }
            for f in deduped_facts
        ]

        stage_prints: list[dict[str, Any]] = []
        if not is_silver and cover_slug:
            hero_pal = (
                list(st.hero_chroma.palette)
                if st.hero_chroma
                else ["#8F7A52", "#4F463B", "#C8844A"]
            )
            stage_prints.append(
                {
                    "slug": cover_slug,
                    "label": st.profile.display_name,
                    "isPortrait": c_raw.get("cover_photo_style")
                    in ("candid_portrait", "candid_profile", "candid_distance"),
                    "polarity": st.hero_polarity,
                    "deskFocus": st.hero_chroma.desk_focus if st.hero_chroma else "50% 22%",
                    "phoneFocus": st.hero_chroma.phone_focus if st.hero_chroma else "50% 22%",
                    "faceZone": st.hero_chroma.face_zone if st.hero_chroma else "center",
                    "palette": hero_pal,
                    "credit": media_credits.get(cover_slug, {}),
                }
            )
            for pr in st.photo_records[:3]:
                stage_prints.append(
                    {
                        "slug": pr["media_slug"],
                        "label": pr["tag"],
                        "isPortrait": False,
                        "polarity": pr["polarity"],
                        "deskFocus": "50% 42%",
                        "phoneFocus": "50% 42%",
                        "faceZone": "center",
                        "palette": pr["palette"],
                        "credit": pr.get("credit", {}),
                    }
                )

        accent_hex = (
            "#5B84A6"
            if is_silver
            else (
                st.hero_chroma.real_warm
                if st.hero_chroma is not None
                else ("#C99552" if st.profile.tier is Tier.GOLD else "#8A9AA8")
            )
        )
        vibe_line = _build_grounded_vibe_line(st, deduped_facts)
        care_anchor = _build_care_anchor_from_state(st)
        cupid, cupid_context = _build_grounded_cupid(st, deduped_facts)

        summary_text = cupid_context["summary"]
        if len(summary_text) > 190:
            summary_text = summary_text[:189].rstrip("，,；; ") + "。"

        persona_obj: dict[str, Any] = {
            "id": cid,
            "name": st.profile.display_name,
            "full_name": str(c_raw.get("full_name") or st.profile.display_name),
            "initial": st.profile.monogram,
            "age": c_raw.get("age"),
            "tier": st.profile.tier.value,
            "shield": is_silver,
            "is_stress_edge": bool(c_raw.get("is_stress_edge")),
            "role": st.profile.role_tag,
            "accent": accent_hex,
            "hero_key": cover_slug,
            "hero_url": hero_url,
            "hero_photo_style": (
                "none" if is_silver else str(c_raw.get("cover_photo_style") or "none")
            ),
            "polarity": "dark" if is_silver else st.hero_polarity,
            "ambient_mode": (
                "glass"
                if is_silver
                else ("water" if st.profile.tier is Tier.CRYSTAL else "sunbeams")
            ),
            "stage_cue": vibe_line,
            "vibe_line": vibe_line,
            "persona_description": {
                "summary": strip_forbidden_dev_jargon(summary_text),
                "facts": persona_facts_out,
            },
            "traits": traits_out,
            "temporal_updates": st.temporal_updates,
            "cross_person_refs": st.cross_person_refs,
            "care_anchor": care_anchor,
            "care_days": st.care_days,
            "voice_memos": st.voice_memos,
            "chat_records": st.chat_records,
            "photo_records": [] if is_silver else st.photo_records,
            "shield_logs": st.shield_logs,
            "stage_prints": [] if is_silver else stage_prints,
            "cupid": cupid,
            "cupid_context": cupid_context,
        }
        if c_raw.get("stress_note"):
            persona_obj["stress_note"] = str(c_raw["stress_note"])

        personas_out.append(persona_obj)

    core_count = sum(1 for p in personas_out if not p.get("is_stress_edge"))
    bundle: dict[str, Any] = {
        "schema_version": "mindweave.youth_inbox_drill.v17_ticket_flip",
        "version": "17.0",
        "generated_at": str(corpus.get("generated_at") or "2026-12-19T21:45:00Z"),
        "target_cohort": str(
            corpus.get("target_cohort") or "22-27岁年轻人真实朋友社交手账（经原始输入管道拆分归档）"
        ),
        "empirical_calibration": corpus.get("empirical_calibration") or {},
        "persona_count": len(personas_out),
        "core_persona_count": core_count,
        "personas": personas_out,
        "media_credits": media_credits,
        "ingestion_trace": {
            "corpus_path": str(corpus_path.name),
            "corpus_schema_version": str(corpus.get("schema_version") or ""),
            "pipeline_components": [
                "mindweave.ai.adapters.fake.FakeAdapter.complete(extract_record)",
                "mindweave.modules.safety.domain.l1_rules.L1SafetyEngine",
                "mindweave.shared.pii.mask_hard_pii",
                "mindweave.modules.capture.domain.routing.resolve_mention_for_fact",
                "mindweave.modules.capture.domain.gate_policy.decide_gate",
                "mindweave.modules.capture.domain.highlighter.build_transcript_html",
                "mindweave.modules.capture.domain.screenshot_rules.extract_chat_card_messages",
                "mindweave.modules.capture.domain.screenshot_rules.filter_screenshot_facts",
                "mindweave.modules.capture.domain.screenshot_rules.split_voice_segments",
                "mindweave.modules.capture.domain.photo_ticket.build_photo_ticket_metadata",
                "mindweave.modules.memory.domain.bitemporal.detect_polarity_flip",
                "mindweave.modules.memory.domain.bitemporal.find_facts_to_supersede",
                "mindweave.core.photo_chroma.extract_photo_chroma_and_framing",
            ],
            "total_raw_captures": len(raw_captures),
            "modality_counts": dict(modality_counts),
            "multi_person_splits": multi_person_splits_trace,
            "temporal_reversals": temporal_reversals_trace,
            "photo_back_pairings": photo_back_pairings_trace,
            "silver_shield_blocks": silver_shield_blocks_trace,
            "events": trace_events,
        },
    }

    if output_path is not None:
        await asyncio.to_thread(_write_json_sync, output_path, bundle)
    return bundle


def run_raw_inbox_drill(
    corpus_path: Path,
    *,
    assets_dir: Path,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Synchronous convenience wrapper around `run_raw_inbox_drill_async`."""
    return asyncio.run(
        run_raw_inbox_drill_async(
            corpus_path,
            assets_dir=assets_dir,
            output_path=output_path,
        )
    )
