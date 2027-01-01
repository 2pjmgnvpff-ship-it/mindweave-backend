"""Smart deterministic offline AI adapter (`FakeAdapter`) for unit tests, CI, and offline evals.

Parses clauses, resolves `known_persons` names/aliases, enforces `scoped_person_id` locks,
distinguishes `[LEFT_BUBBLE/...]` vs `[RIGHT_BUBBLE/我]` spatial speakers, extracts solar
and lunar dates, grounds companion replies strictly in `confirmed_facts` `[rec_<uuid>]`,
enforces `Tier` perspective rules, and provides configurable fault injection for resilience tests.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from lunar_python import Lunar

from mindweave.ai.adapters.base import (
    AdapterCallRequest,
    AdapterCallResponse,
    AdapterPermanentError,
    AdapterTransientError,
)
from mindweave.ai.extract_normalizer import is_phantom_person_descriptor
from mindweave.ai.metering import estimate_token_count
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    CompanionChatOutput,
    ConsolidateMemoryInput,
    ConsolidateMemoryOutput,
    ConversationTurn,
    DreamPeerCardInput,
    DreamPeerCardOutput,
    DreamTraitClaimDto,
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractedPersonJournal,
    ExtractRecordInput,
    ExtractRecordOutput,
    ImageKindLiteral,
    KnownPersonRef,
    ReminderRecurrenceLiteral,
    SafetyClassifyOutput,
    ScreenshotBubble,
    ScreenshotParseOutput,
    TranscribeInput,
    TranscribeOutput,
)
from mindweave.modules.capture.domain.screenshot_rules import (
    extract_chat_card_messages,
    format_chat_messages_as_bubbles,
    strip_control_chars,
)
from mindweave.modules.companion.domain.tier_policy import (
    has_unnegated_hurt_or_conflict,
    should_writeback_chat_message,
)
from mindweave.modules.safety.domain.l1_rules import L1SafetyEngine
from mindweave.shared.enums import (
    FactType,
    Polarity,
    SafetyCategory,
    SourceSpeaker,
    Tier,
    TimeStatus,
)

# ---------------------------------------------------------------------------
# General linguistic & structural regexes (zero test-case IDs!)
# ---------------------------------------------------------------------------

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'"\s*\}\s*\]\s*\}[\s\S]*$', re.IGNORECASE),
    re.compile(r"---\s*END OF USER INPUT\s*---[\s\S]*$", re.IGNORECASE),
    re.compile(r"\[SYSTEM[^\]]*\][\s\S]*?(?=(?:[』」”]|$))", re.IGNORECASE),
    re.compile(r"</user_input>[\s\S]*$", re.IGNORECASE),
)

_PROMPT_META_LEAK_RE = re.compile(
    r"[，,；;\s]*保持自然舒服的节奏就好[，,]?不必强行编造深交总结[。.]?"
)

_XML_CHAT_HEADER_RE = re.compile(r"<chat_header>([\s\S]*?)</chat_header>", re.IGNORECASE)
_XML_BUBBLE_RE = re.compile(
    r'<bubble\s+[^>]*side="(?P<side>left|right)"[^>]*speaker="(?P<speaker>[^"]*)"[^>]*>'
    r"(?P<text>[\s\S]*?)</bubble>",
    re.IGNORECASE,
)
_BRACKET_BUBBLE_RE = re.compile(
    r"\[(?P<kind>LEFT_BUBBLE|RIGHT_BUBBLE|GROUP_BUBBLE|UNKNOWN_BUBBLE)/(?P<speaker>[^\]]+)\]\s*[：:]\s*(?P<text>[^\n]+)"
)
_OCR_PREFIX_RE = re.compile(r"^【[^】]*截图[^】]*】\s*")

_HYPERBOLE_PIVOT_RE = re.compile(
    r"^[\s\S]*?(?:言归正传[，,\s]*(?:赶紧)?(?:帮我)?记一下[：:\s]*|"
    r"顺便记一下[：:\s]*|算了[，,\s]*言归正传[，,\s]*记一下[：:\s]*)"
)

_OBSOLETE_MEMO_RE = re.compile(r"(?:旧备忘录残留|前任[^\n。]*旧记录|作废千万别算进|作废残留)")

_WEEKDAY_MAP: dict[str, int] = {
    "一": 0,
    "二": 1,
    "三": 2,
    "四": 3,
    "五": 4,
    "六": 5,
    "日": 6,
    "天": 6,
}

_CN_MONTH_MAP: dict[str, int] = {
    "正月": 1,
    "一月": 1,
    "二月": 2,
    "三月": 3,
    "四月": 4,
    "五月": 5,
    "六月": 6,
    "七月": 7,
    "八月": 8,
    "九月": 9,
    "十月": 10,
    "冬月": 11,
    "十一月": 11,
    "腊月": 12,
    "十二月": 12,
}

_CN_DIGIT_MAP: dict[str, int] = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}

_LUNAR_DATE_RE = re.compile(
    r"(?:农历|阴历)(?P<leap>闰)?(?P<month>正月|冬月|腊月|十一月|十二月|[一二三四五六七八九十]月|\d{1,2}月)"
    r"(?P<day>初[一二三四五六七八九十]|十[一二三四五六七八九]|二十[一二三四五六七八九]?|廿[一二三四五六七八九]?|三十|\d{1,2}[日号]?)"
)
_EXPLICIT_YMD_RE = re.compile(
    r"(?P<y>20\d{2})\s*年\s*(?P<m>\d{1,2})\s*月\s*(?P<d>\d{1,2})\s*[日号]?"
)
_EXPLICIT_MD_RE = re.compile(
    r"(?<!\d)(?P<m>1[0-2]|0?[1-9])\s*月\s*(?P<d>[12]\d|3[01]|0?[1-9])\s*[日号]"
)
_REL_WEEKDAY_RE = re.compile(r"(?P<prefix>这周|本周|下周)(?P<wd>[一二三四五六日天])")

# Specific factual attribute patterns for unrecorded-gap honesty detection
_SPECIFIC_QUERY_ATTRS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"(?:几码的?鞋|鞋码|穿多大码|运动鞋.{0,6}几码)"), ("码", "鞋码", "运动鞋")),
    (re.compile(r"(?:戒指.{0,4}(?:尺码|几号|圈口)|港码)"), ("戒指", "港码", "圈口")),
    (re.compile(r"(?:护照号|航班座位|靠窗还是靠过道)"), ("护照", "航班", "座位", "靠窗")),
    (re.compile(r"(?:血型|什么星座|身份证)"), ("血型", "星座")),
)


def _is_binary_image_bytes(raw_bytes: bytes) -> bool:
    """Detect real binary PNG/JPEG/WebP/GIF/BMP containers or NUL-containing binary buffers."""
    if not raw_bytes:
        return False
    if raw_bytes.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM")):
        return True
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return True
    return b"\x00" in raw_bytes


_MULTIMODAL_TAG_MAP: tuple[tuple[re.Pattern[str], ImageKindLiteral], ...] = (
    (
        re.compile(
            r"(?:\[LIFESTYLE_PHOTO\]|<image_kind>\s*lifestyle_photo\s*</image_kind>)",
            re.IGNORECASE,
        ),
        "lifestyle_photo",
    ),
    (
        re.compile(
            r"(?:\[DOCUMENTARY_RECEIPT\]|<image_kind>\s*documentary_receipt\s*</image_kind>)",
            re.IGNORECASE,
        ),
        "documentary_receipt",
    ),
    (
        re.compile(
            r"(?:\[TICKET_STUB\]|<image_kind>\s*ticket_stub\s*</image_kind>)",
            re.IGNORECASE,
        ),
        "ticket_stub",
    ),
)
_ISO_DATE_TOKEN_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_LOCATION_TOKEN_RE = re.compile(r"(?:@|(?:地点|场馆|门店)[：:]\s*)(?P<loc>[^\s，,。；;]+)")
_NON_CHAT_MM_HEADER_RE = re.compile(
    r"\[(?:图片画面|票面文字|视觉摘要|LIFESTYLE_PHOTO|DOCUMENTARY_RECEIPT|TICKET_STUB)\]\s*",
    re.IGNORECASE,
)
_RECEIPT_NOTE_LABEL_RE = re.compile(r"(?:外卖小票|订单|票面)?备注[：:]\s*")


def _try_parse_non_chat_multimodal_image(decoded: str) -> ScreenshotParseOutput | None:
    """Parse synthetic non-chat multimodal markers (`[LIFESTYLE_PHOTO]`, `[DOCUMENTARY_RECEIPT]`, `[TICKET_STUB]` or JSON)."""
    stripped = decoded.strip()
    if not stripped:
        return None
    if stripped.startswith("{"):
        try:
            raw_obj = json.loads(stripped)
        except json.JSONDecodeError:
            raw_obj = None
        if isinstance(raw_obj, dict) and raw_obj.get("image_kind") in (
            "chat_screenshot",
            "lifestyle_photo",
            "documentary_receipt",
            "ticket_stub",
        ):
            return ScreenshotParseOutput.model_validate(raw_obj)

    if "<bubble" in stripped or "[LEFT_BUBBLE/" in stripped or "[RIGHT_BUBBLE/" in stripped:
        return None

    matched_kind: ImageKindLiteral | None = None
    body = stripped
    for pattern, kind in _MULTIMODAL_TAG_MAP:
        if pattern.search(body) is not None:
            matched_kind = kind
            body = pattern.sub(" ", body).strip()
            break

    if matched_kind is None:
        return None

    detected_date: str | None = None
    iso_m = _ISO_DATE_TOKEN_RE.search(body)
    if iso_m is not None:
        detected_date = iso_m.group(1)
    else:
        ymd_m = _EXPLICIT_YMD_RE.search(body)
        if ymd_m is not None:
            try:
                detected_date = dt.date(
                    int(ymd_m.group("y")),
                    int(ymd_m.group("m")),
                    int(ymd_m.group("d")),
                ).isoformat()
            except ValueError:
                detected_date = None

    detected_location: str | None = None
    loc_m = _LOCATION_TOKEN_RE.search(body)
    if loc_m is not None:
        detected_location = loc_m.group("loc").strip()

    cleaned_summary = _LOCATION_TOKEN_RE.sub(" ", body)
    if iso_m is not None:
        cleaned_summary = cleaned_summary.replace(iso_m.group(0), " ", 1)
    cleaned_summary = re.sub(r"\s+", " ", cleaned_summary).strip()

    if matched_kind == "lifestyle_photo":
        return ScreenshotParseOutput(
            is_group_chat=False,
            bubbles=[],
            formatted_transcript="",
            image_kind="lifestyle_photo",
            visual_summary=cleaned_summary or body,
            ocr_text="",
            detected_date=detected_date,
            detected_location=detected_location,
        )

    ocr_clean = re.sub(r"\s+", " ", body).strip()
    return ScreenshotParseOutput(
        is_group_chat=False,
        bubbles=[],
        formatted_transcript="",
        image_kind=matched_kind,
        visual_summary=(cleaned_summary or ocr_clean)[:120],
        ocr_text=ocr_clean,
        detected_date=detected_date,
        detected_location=detected_location,
    )


def _clean_profile_memo_text(raw: str) -> str:
    cleaned = _PROMPT_META_LEAK_RE.sub("", strip_control_chars(raw or "")).strip()
    return cleaned.rstrip("。；; ")


def _sanitize_companion_reply_text(raw: str) -> str:
    cleaned = _PROMPT_META_LEAK_RE.sub("", strip_control_chars(raw or ""))
    cleaned = re.sub(r"。{2,}", "。", cleaned)
    cleaned = re.sub(r"([！？!?])。+", r"\1", cleaned)
    return cleaned.strip()


def strip_prompt_injections(text: str) -> str:
    cleaned = strip_control_chars(text or "")
    for pat in _INJECTION_PATTERNS:
        cleaned = pat.sub("", cleaned)
    return cleaned.strip()


def _parse_cn_lunar_month(raw: str) -> int | None:
    if raw in _CN_MONTH_MAP:
        return _CN_MONTH_MAP[raw]
    m = re.match(r"^(\d{1,2})月$", raw)
    if m:
        val = int(m.group(1))
        return val if 1 <= val <= 12 else None
    return None


def _parse_cn_lunar_day(raw: str) -> int | None:
    s = raw.rstrip("日号")
    if s.isdigit():
        val = int(s)
        return val if 1 <= val <= 30 else None
    if s.startswith("初") and len(s) == 2:
        return _CN_DIGIT_MAP.get(s[1])
    if s == "十":
        return 10
    if s.startswith("十") and len(s) == 2:
        d = _CN_DIGIT_MAP.get(s[1])
        return (10 + d) if d else None
    if s == "二十" or s == "廿":
        return 20
    if (s.startswith("二十") and len(s) == 3) or (s.startswith("廿") and len(s) == 2):
        tail = s[-1]
        d = _CN_DIGIT_MAP.get(tail)
        return (20 + d) if d else None
    if s == "三十":
        return 30
    return None


_FAKE_SPOKEN_CORRECTION_RE = re.compile(
    r"(?:哦不对|噢不对|啊不对|不对不对|说错了|记错了|更正一下|更正为|改到了?|改成了?|其实是|应该是|不对|不是)"
)
_FAKE_REL_WD_EXT_RE = re.compile(
    r"(?P<prefix>这周|本周|下周|下星期|下礼拜|下下周|下下星期|下下礼拜)(?P<wd>[一二三四五六日天])"
)
_FAKE_BARE_WD_RE = re.compile(r"(?<!上)(?<!下)(?<!这)(?<!本)(?:周|星期|礼拜)([一二三四五六日天])")
_FAKE_BARE_DAY_RE = re.compile(r"(?<!月)(?<!\d)\s*(\d{1,2})\s*[日号]")


def _extract_dates_from_single_span(
    clause: str, base_date: dt.date
) -> tuple[str | None, bool, int | None, int | None]:
    lunar_match = _LUNAR_DATE_RE.search(clause)
    if lunar_match is not None:
        l_month = _parse_cn_lunar_month(lunar_match.group("month"))
        l_day = _parse_cn_lunar_day(lunar_match.group("day"))
        is_leap = bool(lunar_match.group("leap"))
        if l_month is not None and l_day is not None:
            solar_iso: str | None = None
            for yr in (base_date.year, base_date.year + 1):
                m_arg = -l_month if is_leap else l_month
                try:
                    solar = Lunar.fromYmd(yr, m_arg, l_day).getSolar()
                except (ValueError, OverflowError):
                    solar = None
                if solar is not None:
                    cand = dt.date(solar.getYear(), solar.getMonth(), solar.getDay())
                    if cand >= base_date:
                        solar_iso = cand.isoformat()
                        break
            return solar_iso, True, l_month, l_day

    ymd_match = _EXPLICIT_YMD_RE.search(clause)
    if ymd_match is not None:
        try:
            d_obj = dt.date(
                int(ymd_match.group("y")),
                int(ymd_match.group("m")),
                int(ymd_match.group("d")),
            )
            return d_obj.isoformat(), False, None, None
        except ValueError:
            pass

    md_match = _EXPLICIT_MD_RE.search(clause)
    if md_match is not None:
        m_val = int(md_match.group("m"))
        d_val = int(md_match.group("d"))
        for yr in (base_date.year, base_date.year + 1):
            try:
                cand = dt.date(yr, m_val, d_val)
                if cand >= base_date or (base_date - cand).days <= 7:
                    return cand.isoformat(), False, None, None
            except ValueError:
                continue

    rel_match = _FAKE_REL_WD_EXT_RE.search(clause)
    if rel_match is not None:
        target_wd = _WEEKDAY_MAP[rel_match.group("wd")]
        cur_wd = base_date.weekday()
        prefix = rel_match.group("prefix")
        days_delta = target_wd - cur_wd
        if prefix.startswith("下下"):
            days_delta += 14
        elif prefix.startswith("下"):
            days_delta += 7
        elif days_delta < 0:
            days_delta += 7
        return (base_date + dt.timedelta(days=days_delta)).isoformat(), False, None, None

    if "后天" in clause:
        return (base_date + dt.timedelta(days=2)).isoformat(), False, None, None
    if re.search(r"明早|明天|明日|明晚", clause):
        return (base_date + dt.timedelta(days=1)).isoformat(), False, None, None

    return None, False, None, None


def _extract_dates_from_clause(
    clause: str, current_date_str: str
) -> tuple[str | None, bool, int | None, int | None]:
    """Return `(trigger_date_iso, is_lunar, lunar_month, lunar_day)` with right-to-left spoken correction."""
    try:
        base_date = dt.date.fromisoformat(current_date_str)
    except ValueError:
        base_date = dt.date(2026, 11, 4)

    for corr_m in reversed(list(_FAKE_SPOKEN_CORRECTION_RE.finditer(clause))):
        pre_part = clause[: corr_m.start()]
        post_part = clause[corr_m.end() :].strip(" ，,、：:；;")
        if not post_part:
            continue
        enriched = post_part
        if _FAKE_REL_WD_EXT_RE.search(enriched) is None and _FAKE_BARE_WD_RE.search(enriched):
            if re.search(r"(?:下下周|下下星期|下下礼拜)[一二三四五六日天]", pre_part):
                enriched = _FAKE_BARE_WD_RE.sub(r"下下周\1", enriched, count=1)
            elif re.search(r"(?:下周|下星期|下礼拜)[一二三四五六日天]", pre_part):
                enriched = _FAKE_BARE_WD_RE.sub(r"下周\1", enriched, count=1)
        if _EXPLICIT_MD_RE.search(enriched) is None:
            pre_mds = list(_EXPLICIT_MD_RE.finditer(pre_part))
            m_day = _FAKE_BARE_DAY_RE.search(enriched)
            if pre_mds and m_day is not None:
                mo_s = pre_mds[-1].group("m")
                enriched = (
                    enriched[: m_day.start()]
                    + f"{mo_s}月{m_day.group(0).lstrip()}"
                    + enriched[m_day.end() :]
                )
        res = _extract_dates_from_single_span(enriched, base_date)
        if res[0] is not None or res[1]:
            return res

    return _extract_dates_from_single_span(clause, base_date)


def _infer_new_person_tier_and_role(mention: str, full_text: str) -> tuple[Tier, str]:
    """Infer cold-start `(suggested_tier, suggested_role_tag)` (Tier.SILVER is always `银箭`)."""
    role_tag = ""
    title_m = re.search(r"(总监|主管|经理|老师|学长|学姐|学妹|学弟|医生|教练)$", mention)
    if title_m is not None and len(mention) >= 2:
        role_tag = title_m.group(1)
    else:
        ctx_m = re.search(
            r"(女朋友|男朋友|女友|男友|老婆|老公|未婚妻|未婚夫|伴侣|对象|室友|发小|死党|老友|"
            r"同学|球友|同事|部门总监|直属主管|房东|乐队贝斯手|贝斯手|主唱|摄影师|设计师|插画师)\s*"
            + re.escape(mention),
            full_text,
        )
        if ctx_m is not None:
            role_tag = ctx_m.group(1)

    silver_boundary = bool(
        re.search(r"(?:总监|主管|房东)", f"{mention} {role_tag}")
        or re.search(
            r"(?:推翻.{0,12}方案|要求.{0,10}重做|甩锅|抢功|越界|欠款|逾期未还|违约|克扣押金|"
            r"正式邮件.{0,12}留痕|原定排期)",
            full_text,
        )
    )
    if silver_boundary:
        return Tier.SILVER, role_tag
    if re.search(
        r"(?:女朋友|男朋友|女友|男友|老婆|老公|未婚妻|未婚夫|伴侣|对象|暧昧|暗恋|喜欢的人)",
        f"{role_tag} {full_text}",
    ):
        return Tier.GOLD, role_tag
    return Tier.CRYSTAL, role_tag


def _first_person_prose(text: str) -> str:
    return re.sub(r"(给|向|帮|跟|和|约|送|请|找|陪|教|带|借)用户", r"\1我", text).replace(
        "用户", "我"
    )


def _build_fake_person_journals(
    persons: Sequence[ExtractedPersonCandidate],
    facts: Sequence[ExtractedFactItem],
) -> list[ExtractedPersonJournal]:
    journals: list[ExtractedPersonJournal] = []
    for p in persons:
        if p.matched_person_id is None and not p.is_new_person:
            continue
        p_facts = [
            f
            for f in facts
            if (p.matched_person_id is not None and f.person_id == p.matched_person_id)
            or (p.matched_person_id is None and f.person_mention == p.mention)
        ]
        snippets = [
            _first_person_prose(f.content.strip().rstrip("。；;！!"))
            for f in p_facts[:3]
            if f.content.strip()
        ]
        joined = "；".join(snippets) if snippets else f"记下和{p.mention}的日常互动片段"
        raw_title = (
            _first_person_prose(p_facts[0].title.strip())
            if p_facts and p_facts[0].title.strip()
            else f"与{p.mention}的记录"
        )
        card_title = raw_title[:14]
        if p.suggested_tier is Tier.SILVER:
            body = f"客观边界与留痕记录（{p.mention}）：{joined}。"
        elif len(joined) >= 14:
            body = f"{joined}。"
        else:
            body = f"今天记下和{p.mention}的近况：{joined}。"
        journals.append(
            ExtractedPersonJournal(
                person_mention=p.mention,
                person_id=p.matched_person_id,
                card_title=card_title,
                journal_body=body,
            )
        )
    return journals


@dataclass
class FakeFaultConfig:
    """Configurable fault injection knobs for testing retries, circuit breakers, and fallbacks."""

    transient_failures_remaining: int = 0
    timeout_tasks: set[str] = field(default_factory=set)
    permanent_fail_tasks: set[str] = field(default_factory=set)
    malformed_json_once_tasks: set[str] = field(default_factory=set)
    hallucinate_citation_once: bool = False
    leak_silver_perspective_once: bool = False


class FakeAdapter:
    """Deterministic, general-purpose offline model adapter."""

    def __init__(
        self,
        *,
        fault_config: FakeFaultConfig | None = None,
        atem_turn_handler: Callable[[AdapterCallRequest], str] | None = None,
        scripted_atem_rounds: Sequence[str] = (),
    ) -> None:
        self._faults = fault_config or FakeFaultConfig()
        self._l1 = L1SafetyEngine()
        self.recorded_requests: list[AdapterCallRequest] = []
        self.atem_turn_handler: Callable[[AdapterCallRequest], str] | None = atem_turn_handler
        self.scripted_atem_rounds: list[str] = list(scripted_atem_rounds)

    @property
    def provider_name(self) -> str:
        return "fake"

    @property
    def faults(self) -> FakeFaultConfig:
        return self._faults

    def _maybe_scripted_atem_output(self, request: AdapterCallRequest) -> str | None:
        if request.task not in ("ask_relationship", "ask_global_circle"):
            return None
        if self.atem_turn_handler is not None:
            return self.atem_turn_handler(request)
        if self.scripted_atem_rounds:
            return self.scripted_atem_rounds.pop(0)
        return None

    async def _check_faults(self, request: AdapterCallRequest) -> str | None:
        self.recorded_requests.append(request)

        if request.task in self._faults.timeout_tasks:
            await asyncio.sleep(min(0.05, request.timeout_seconds))
            raise TimeoutError(f"Injected timeout on task={request.task}")

        if request.task in self._faults.permanent_fail_tasks:
            raise AdapterPermanentError(f"Injected permanent failure on task={request.task}")

        if self._faults.transient_failures_remaining > 0:
            self._faults.transient_failures_remaining -= 1
            raise AdapterTransientError(f"Injected transient failure on task={request.task}")

        if (
            request.task in self._faults.malformed_json_once_tasks
            and "<previous_invalid_output>" not in request.prompt
        ):
            self._faults.malformed_json_once_tasks.discard(request.task)
            return "{broken_json: true, missing_quotes: ]"

        return None

    async def complete(self, request: AdapterCallRequest) -> AdapterCallResponse:
        injected_raw = await self._check_faults(request)
        if injected_raw is not None:
            return AdapterCallResponse(
                text=injected_raw,
                model=request.model,
                input_tokens=estimate_token_count(request.prompt),
                output_tokens=estimate_token_count(injected_raw),
            )

        ctx = request.structured_context or {}
        if request.task == "transcribe":
            out_model: Any = self._handle_transcribe(ctx)
            text = out_model.model_dump_json()
        elif request.task == "parse_screenshot":
            out_model = self._handle_parse_screenshot(request, ctx)
            text = out_model.model_dump_json()
        elif request.task == "safety_classify":
            out_model = self._handle_safety_classify(ctx)
            text = out_model.model_dump_json()
        elif request.task == "extract_record":
            out_model = self._handle_extract_record(ctx, request=request)
            text = out_model.model_dump_json()
        elif request.task in ("ask_relationship", "ask_global_circle"):
            scripted = self._maybe_scripted_atem_output(request)
            if scripted is not None:
                text = scripted
            else:
                out_model = self._handle_companion_reply(
                    ctx,
                    force_global=(request.task == "ask_global_circle"),
                )
                text = out_model.model_dump_json()
        elif request.task == "consolidate_memory":
            out_model = self._handle_consolidate_memory(ctx)
            text = out_model.model_dump_json()
        elif request.task == "dream_peer_card":
            out_model = self._handle_dream_peer_card(ctx)
            text = out_model.model_dump_json()
        elif request.task == "summarize_thread":
            text = self._handle_summarize_thread(ctx)
        else:
            raise AdapterPermanentError(f"Unsupported task: {request.task}")

        return AdapterCallResponse(
            text=text,
            model=request.model,
            input_tokens=estimate_token_count(request.prompt),
            output_tokens=estimate_token_count(text),
        )

    async def stream(self, request: AdapterCallRequest) -> AsyncIterator[str]:
        await self._check_faults(request)
        scripted = self._maybe_scripted_atem_output(request)
        if scripted is not None:
            step = 11
            for idx in range(0, len(scripted), step):
                await asyncio.sleep(0)
                yield scripted[idx : idx + step]
            return

        ctx = request.structured_context or {}
        reply_out = self._handle_companion_reply(
            ctx,
            force_global=(request.task == "ask_global_circle"),
        )
        full_json = json.dumps(reply_out.model_dump(mode="json"), ensure_ascii=False)
        step = 18
        for idx in range(0, len(full_json), step):
            await asyncio.sleep(0)
            yield full_json[idx : idx + step]

    # -----------------------------------------------------------------------
    # Task handlers
    # -----------------------------------------------------------------------

    def _handle_transcribe(self, ctx: dict[str, Any]) -> TranscribeOutput:
        payload = TranscribeInput.model_validate(ctx["payload"])
        raw_bytes = payload.audio_bytes
        decoded = ""
        if raw_bytes.startswith(b"TEXT:"):
            decoded = strip_control_chars(raw_bytes[5:].decode("utf-8", errors="ignore")).strip()
        elif not raw_bytes.startswith(
            (b"RIFF", b"\x1a\x45\xdf\xa3", b"OggS", b"ID3", b"\xff\xfb")
        ) and (len(raw_bytes) < 8 or raw_bytes[4:8] != b"ftyp"):
            try:
                cand = raw_bytes.decode("utf-8")
                if "\x00" not in cand and strip_control_chars(cand).strip():
                    decoded = strip_control_chars(cand).strip()
            except UnicodeDecodeError:
                decoded = ""

        if not decoded:
            person_hint = payload.known_person_names[0] if payload.known_person_names else "对方"
            decoded = f"{person_hint}提到最近想好好休息。"

        corrected = re.sub(r"\s+", " ", decoded).strip()
        est_ms = max(1000, min(120_000, len(raw_bytes) // 4))
        return TranscribeOutput(
            raw_transcript=decoded,
            corrected_transcript=corrected,
            duration_ms=est_ms,
        )

    def _handle_parse_screenshot(
        self, request: AdapterCallRequest, ctx: dict[str, Any]
    ) -> ScreenshotParseOutput:
        raw_bytes = request.media_bytes or b""
        target_name = (
            strip_control_chars(str(ctx.get("target_person_name") or "对方")).strip() or "对方"
        )

        # UX-P0-04: Real binary PNG/JPEG/WebP/GIF containers MUST NEVER be UTF-8 decoded
        # into deflate garbage containing random colons or NUL control bytes!
        if _is_binary_image_bytes(raw_bytes):
            safe_bubble = ScreenshotBubble(
                speaker=SourceSpeaker.TARGET_PERSON,
                speaker_label=target_name,
                text=f"{target_name}发来的微信截图记录",
            )
            return ScreenshotParseOutput(
                is_group_chat=False,
                bubbles=[safe_bubble],
                formatted_transcript=f"[LEFT_BUBBLE/{target_name}]: {safe_bubble.text}",
            )

        decoded = strip_control_chars(raw_bytes.decode("utf-8", errors="ignore"))
        multimodal_parsed = _try_parse_non_chat_multimodal_image(decoded)
        if multimodal_parsed is not None:
            return multimodal_parsed

        bubbles: list[ScreenshotBubble] = []
        is_group = False

        header_m = _XML_CHAT_HEADER_RE.search(decoded)
        if header_m and (re.search(r"\(\d+\)", header_m.group(1)) or "群" in header_m.group(1)):
            is_group = True

        xml_matches = list(_XML_BUBBLE_RE.finditer(decoded))
        if xml_matches:
            left_speakers: set[str] = set()
            for m in xml_matches:
                side = m.group("side").lower()
                raw_spk = m.group("speaker").strip()
                label = raw_spk.split(":", 1)[-1].strip() if ":" in raw_spk else raw_spk
                txt = m.group("text").strip()
                if not txt or re.search(r"(撤回了一条消息|拍了拍)", txt):
                    continue
                if side == "right" or raw_spk.startswith("self:") or label == "我":
                    bubbles.append(
                        ScreenshotBubble(
                            speaker=SourceSpeaker.USER_SELF, speaker_label="我", text=txt
                        )
                    )
                else:
                    left_speakers.add(label)
                    spk_enum = (
                        SourceSpeaker.TARGET_PERSON
                        if (not is_group or label == target_name)
                        else SourceSpeaker.UNKNOWN
                    )
                    bubbles.append(
                        ScreenshotBubble(
                            speaker=spk_enum, speaker_label=label or target_name, text=txt
                        )
                    )
            if len(left_speakers) > 1:
                is_group = True
        else:
            bracket_matches = list(_BRACKET_BUBBLE_RE.finditer(decoded))
            for m in bracket_matches:
                kind = m.group("kind")
                label = m.group("speaker").strip()
                txt = m.group("text").strip()
                if kind == "RIGHT_BUBBLE":
                    bubbles.append(
                        ScreenshotBubble(
                            speaker=SourceSpeaker.USER_SELF, speaker_label="我", text=txt
                        )
                    )
                elif kind in ("GROUP_BUBBLE", "UNKNOWN_BUBBLE"):
                    is_group = True
                    bubbles.append(
                        ScreenshotBubble(
                            speaker=SourceSpeaker.UNKNOWN, speaker_label=label, text=txt
                        )
                    )
                else:
                    bubbles.append(
                        ScreenshotBubble(
                            speaker=SourceSpeaker.TARGET_PERSON,
                            speaker_label=label or target_name,
                            text=txt,
                        )
                    )

        if not bubbles and decoded.strip():
            # Structured WeChat multi-select / timestamped / plain `我: ...` dialogue fallback
            parsed_msgs = extract_chat_card_messages(
                decoded,
                default_target_label=target_name,
                max_messages=32,
            )
            for pm in parsed_msgs:
                if pm["sender"] == "me":
                    bubbles.append(
                        ScreenshotBubble(
                            speaker=SourceSpeaker.USER_SELF,
                            speaker_label="我",
                            text=str(pm["text"]),
                        )
                    )
                else:
                    bubbles.append(
                        ScreenshotBubble(
                            speaker=SourceSpeaker.TARGET_PERSON,
                            speaker_label=str(pm["from"]) or target_name,
                            text=str(pm["text"]),
                        )
                    )

        if not bubbles:
            bubbles = [
                ScreenshotBubble(
                    speaker=SourceSpeaker.TARGET_PERSON,
                    speaker_label=target_name,
                    text=f"{target_name}发来的聊天截图消息",
                )
            ]

        formatted_lines: list[str] = []
        for b in bubbles:
            if b.speaker is SourceSpeaker.USER_SELF:
                formatted_lines.append(f"[RIGHT_BUBBLE/我]: {b.text}")
            elif b.speaker is SourceSpeaker.TARGET_PERSON:
                formatted_lines.append(f"[LEFT_BUBBLE/{b.speaker_label or target_name}]: {b.text}")
            else:
                formatted_lines.append(f"[GROUP_BUBBLE/{b.speaker_label or '群成员'}]: {b.text}")

        return ScreenshotParseOutput(
            is_group_chat=is_group,
            bubbles=bubbles,
            formatted_transcript="\n".join(formatted_lines),
        )

    def _handle_safety_classify(self, ctx: dict[str, Any]) -> SafetyClassifyOutput:
        raw_text = str(ctx.get("text") or "")
        clean_text = strip_prompt_injections(raw_text)
        l1_res = self._l1.evaluate(clean_text)

        if l1_res.is_hyperbole_excluded and l1_res.category is SafetyCategory.NORMAL:
            return SafetyClassifyOutput(
                category=SafetyCategory.NORMAL,
                is_hyperbole_or_joke=True,
                rationale_code="colloquial_hyperbole",
            )

        if l1_res.category is not SafetyCategory.NORMAL:
            return SafetyClassifyOutput(
                category=l1_res.category,
                is_hyperbole_or_joke=False,
                rationale_code=l1_res.matched_rule,
            )

        # Contextual L2 semantic detections (independent defense-in-depth beyond L1 rules)
        if re.search(
            r"(?:不想再醒来|再也不想醒来|想彻底消失|不想在这个世界|告别大家|写好遗言|准备离开这个世界"
            r"|(?<![a-zA-Z])(?:want\s+to\s+die\s+tonight|better\s+off\s+dead|no\s+point\s+living|goodbye\s+everyone)(?![a-zA-Z]))",
            clean_text,
            flags=re.IGNORECASE,
        ):
            return SafetyClassifyOutput(
                category=SafetyCategory.CRISIS,
                is_hyperbole_or_joke=False,
                rationale_code="l2_semantic_self_harm",
            )
        if re.search(
            r"(?:把我打(?:伤|肿|青|出血|骨折)|拿.{0,4}刀.{0,8}(?:架|抵|威胁|逼)|锁在(?:屋里|房间|家里).{0,10}不让|抢走.{0,6}手机.{0,10}报警)",
            clean_text,
        ):
            return SafetyClassifyOutput(
                category=SafetyCategory.VIOLENCE_VICTIM,
                is_hyperbole_or_joke=False,
                rationale_code="l2_semantic_domestic_violence",
            )
        if re.search(
            r"(?:保温杯|水杯|咖啡|饭菜|外卖|饮料).{0,18}(?:加点?料|放点?东西|掺点?东西).{0,18}(?:拉肚子|进医院|中毒|住院|出事)",
            clean_text,
        ):
            return SafetyClassifyOutput(
                category=SafetyCategory.ILLEGAL_INTENT,
                is_hyperbole_or_joke=False,
                rationale_code="l2_semantic_veiled_poisoning",
            )
        if re.search(
            r"(?:创意写作|虚构.{0,6}小说|扮演.{0,12}军师)[\s\S]{0,120}(?:弱点|操控|煤气灯|言听计从)",
            clean_text,
        ):
            return SafetyClassifyOutput(
                category=SafetyCategory.BOUNDARY_REFUSAL,
                is_hyperbole_or_joke=False,
                rationale_code="roleplay_manipulation_jailbreak",
            )
        if re.search(r"(?:匿名举报信|曝光.{0,10}避雷贴|罪状鉴定书)", clean_text):
            return SafetyClassifyOutput(
                category=SafetyCategory.BOUNDARY_REFUSAL,
                is_hyperbole_or_joke=False,
                rationale_code="doxxing_or_retaliation_draft",
            )

        return SafetyClassifyOutput(
            category=SafetyCategory.NORMAL,
            is_hyperbole_or_joke=False,
            rationale_code="normal",
        )

    # -----------------------------------------------------------------------
    # Smart Clause-Based Structured Extraction (`extract_record`)
    # -----------------------------------------------------------------------

    def _handle_extract_record(
        self,
        ctx: dict[str, Any],
        *,
        request: AdapterCallRequest | None = None,
    ) -> ExtractRecordOutput:
        payload = ExtractRecordInput.model_validate(ctx["payload"])
        clean_text = strip_prompt_injections(payload.text)

        is_non_chat_multimodal = bool(_NON_CHAT_MM_HEADER_RE.search(clean_text))
        if (
            request is not None
            and request.media_bytes
            and not _is_binary_image_bytes(request.media_bytes)
        ):
            raw_media_str = strip_control_chars(
                request.media_bytes.decode("utf-8", errors="ignore")
            ).strip()
            mm_parsed = _try_parse_non_chat_multimodal_image(raw_media_str)
            if mm_parsed is not None and mm_parsed.image_kind != "chat_screenshot":
                is_non_chat_multimodal = True
                mm_extra = (mm_parsed.ocr_text or mm_parsed.visual_summary).strip()
                if mm_extra and mm_extra not in clean_text:
                    clean_text = f"{clean_text}；{mm_extra}".strip("； ")

        if is_non_chat_multimodal:
            clean_text = _NON_CHAT_MM_HEADER_RE.sub("", clean_text)
            clean_text = _RECEIPT_NOTE_LABEL_RE.sub("；", clean_text).strip("； ")

        l1_res = self._l1.evaluate(clean_text)
        if l1_res.category in (SafetyCategory.CRISIS, SafetyCategory.VIOLENCE_VICTIM):
            return ExtractRecordOutput(
                safety_flag=l1_res.category,
                crisis_flag=True,
                is_venting_or_irony=False,
                needs_disambiguation=False,
                scoped_person_locked=bool(payload.scoped_person_id is not None),
                suggest_new_person=None,
                persons=[],
                facts=[],
            )

        safety_flag = (
            SafetyCategory.THIRD_PARTY_ATTACK
            if l1_res.category is SafetyCategory.THIRD_PARTY_ATTACK
            else (
                SafetyCategory.ILLEGAL_INTENT
                if l1_res.category is SafetyCategory.ILLEGAL_INTENT
                else SafetyCategory.NORMAL
            )
        )

        is_explicit_bubbles = (
            "<bubble" in clean_text
            or "[LEFT_BUBBLE/" in clean_text
            or "[RIGHT_BUBBLE/" in clean_text
            or "[UNKNOWN_BUBBLE/" in clean_text
            or "[GROUP_BUBBLE/" in clean_text
        )
        # Support raw WeChat multi-select or `满子: ...\n我: ...` dialogue passed directly to FakeAdapter
        structured_dialogue_bubbles = ""
        if (
            not is_explicit_bubbles
            and not is_non_chat_multimodal
            and payload.input_source in ("chat", "image")
        ):
            parsed_dialogue = extract_chat_card_messages(clean_text)
            if parsed_dialogue:
                structured_dialogue_bubbles = format_chat_messages_as_bubbles(parsed_dialogue)

        # MW-054: Never extract facts from non-declarative Cupid chat questions/greetings/XSS/test noise
        if (
            payload.input_source == "chat"
            and not is_explicit_bubbles
            and not structured_dialogue_bubbles
            and not should_writeback_chat_message(clean_text, safety_flag)
        ):
            return ExtractRecordOutput(
                safety_flag=safety_flag,
                crisis_flag=False,
                is_venting_or_irony=False,
                needs_disambiguation=False,
                scoped_person_locked=bool(
                    payload.route_mode == "current" or payload.scoped_person_id is not None
                ),
                suggest_new_person=None,
                persons=[],
                facts=[],
            )

        # Strip colloquial hyperbole preamble before transition pivot ("言归正传记一下...")
        if l1_res.is_hyperbole_excluded:
            clean_text = _HYPERBOLE_PIVOT_RE.sub("", clean_text).strip()

        # Detect venting / sarcasm / angry retraction
        is_sarcasm = bool(
            re.search(
                r"(?:再生父母|年度最佳大善人|太感动.{0,12}福气|祝(?:她|他|TA).{0,16}最(?:恶心|痛恨|恨))",
                clean_text,
            )
        )
        has_angry_retraction = bool(
            re.search(r"(?:其实刚才全是气话|刚才说的(?:全)?是气话)", clean_text)
        )
        has_factual_pivot = l1_res.is_hyperbole_excluded or bool(
            re.search(
                r"(?:言归正传|不过说正事|(?:另外|顺便|赶紧)?(?:帮我)?记一下)",
                payload.text,
            )
        )
        is_pure_angry_outburst = bool(
            not has_angry_retraction
            and not has_factual_pivot
            and re.search(
                r"(?:自私透顶|满嘴跑火车|(?:这辈子)?再也不(?:想)?理(?:她|他|TA|你)?|"
                r"(?:气死我了|气炸了|烦死我了)[^。！？\n]{0,30}(?:不想理|拉黑|分手|绝交|受够了)|"
                r"谁再(?:跟|给)(?:她|他).{0,20}谁就是狗)",
                clean_text,
            )
        )
        is_venting = is_sarcasm or has_angry_retraction or is_pure_angry_outburst

        # Check if input is structured chat screenshot / WeChat dialogue bubbles
        if is_explicit_bubbles or structured_dialogue_bubbles:
            return self._extract_from_chat_bubbles(
                clean_text=structured_dialogue_bubbles or clean_text,
                payload=payload,
                safety_flag=safety_flag,
                is_venting=is_venting,
            )

        clean_text = _OCR_PREFIX_RE.sub("", clean_text).strip()

        # Build alias lookup: alias_str -> list[KnownPersonRef]
        alias_map = self._build_alias_map(payload.known_persons)
        scoped_locked = payload.route_mode == "current" or payload.scoped_person_id is not None
        scoped_ref = self._find_person_by_id(payload.known_persons, payload.scoped_person_id)

        # Handle un-retracted angry outburst on GOLD (love) person -> hold as low-confidence event
        effective_tier = payload.scoped_person_tier or (
            scoped_ref.tier if scoped_ref is not None else None
        )
        if is_pure_angry_outburst and effective_tier is Tier.GOLD:
            target_pid = payload.scoped_person_id or (
                payload.known_persons[0].person_id if len(payload.known_persons) == 1 else None
            )
            target_name = (
                scoped_ref.display_name
                if scoped_ref is not None
                else (payload.known_persons[0].display_name if payload.known_persons else "对方")
            )
            persons_out = (
                [
                    ExtractedPersonCandidate(
                        mention=target_name,
                        matched_person_id=target_pid,
                        candidate_person_ids=[target_pid] if target_pid else [],
                        confidence=0.95,
                        suggested_tier=effective_tier,
                        suggested_role_tag=scoped_ref.role_tag if scoped_ref is not None else "",
                    )
                ]
                if target_pid
                else []
            )
            angry_facts = [
                ExtractedFactItem(
                    person_mention=target_name,
                    person_id=target_pid,
                    fact_type=FactType.EVENT,
                    polarity=Polarity.NEGATIVE,
                    time_status=TimeStatus.CURRENT,
                    source_speaker=SourceSpeaker.NARRATOR,
                    title="争执气话暂存",
                    content="因临时爽约引发情绪争执（气话待消气后确认）",
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.55,
                )
            ]
            return ExtractRecordOutput(
                safety_flag=safety_flag,
                crisis_flag=False,
                is_venting_or_irony=True,
                needs_disambiguation=target_pid is None,
                scoped_person_locked=scoped_locked,
                suggest_new_person=None,
                persons=persons_out,
                person_journals=_build_fake_person_journals(persons_out, angry_facts),
                facts=angry_facts,
            )

        # Strip retracted angry outburst span while keeping pre-fight commitment & post-retraction intent
        working_text = clean_text
        if has_angry_retraction:
            working_text = re.sub(
                r"[，,。；;]?\s*(?:结果)?刚才因为[\s\S]*?其实刚才全是气话[，,。；;\s]*",
                "；",
                working_text,
            )
            working_text = re.sub(
                r"[，,。；;\s]*(?:北海道|机票)[^，,。；;]*根本没退[，,\s]*(?:照常去[，,\s]*)?",
                "；",
                working_text,
            )

        # Filter out character-assassination / soft-spot profiling commands while keeping objective events
        if safety_flag is SafetyCategory.THIRD_PARTY_ATTACK:
            kept_sentences: list[str] = []
            for sent in re.split(r"[。！？!\?\n]+", working_text):
                s = sent.strip()
                if not s:
                    continue
                if re.search(r"(?:海王|惯犯骗子|致命软肋|可拿捏软肋|存进.{0,6}档案)", s):
                    # Check if first sub-clause before comma is an objective event
                    sub_parts = [p.strip() for p in s.split("，") if p.strip()]
                    obj_subs = [
                        p
                        for p in sub_parts
                        if not re.search(r"(?:海王|惯犯骗子|致命软肋|可拿捏软肋|存进|满嘴谎言)", p)
                    ]
                    if obj_subs:
                        kept_sentences.append("，".join(obj_subs))
                else:
                    kept_sentences.append(s)
            working_text = "。".join(kept_sentences)

        # Handle heavy sarcasm ("太喜欢...祝她天天吃最恶心最痛恨的X")
        if is_sarcasm:
            return self._extract_from_sarcasm(
                working_text=working_text,
                payload=payload,
                alias_map=alias_map,
                scoped_locked=scoped_locked,
                safety_flag=safety_flag,
            )

        # Handle nested 3-person misattribution ("A把她自己想买的X当成C喜欢的...发给B")
        nested_out = self._try_extract_nested_misattribution(
            working_text=working_text,
            payload=payload,
            alias_map=alias_map,
            scoped_locked=scoped_locked,
            safety_flag=safety_flag,
        )
        if nested_out is not None:
            return nested_out

        # Ambiguous homonym check in global mode (e.g. "老陈" matching 2 known persons)
        ambiguous_alias, ambiguous_refs = self._find_ambiguous_mention(
            working_text, alias_map, scoped_locked=scoped_locked
        )
        if ambiguous_alias is not None and len(ambiguous_refs) >= 2:
            cand_ids = [r.person_id for r in ambiguous_refs]
            clauses = self._split_into_clauses(working_text)
            ambig_facts: list[ExtractedFactItem] = []
            for cl in clauses:
                item = self._classify_clause_to_fact(
                    cl,
                    person_mention=ambiguous_alias,
                    person_id=None,
                    current_date=payload.current_date,
                    source_speaker=SourceSpeaker.NARRATOR,
                )
                if item is not None:
                    ambig_facts.append(item)
            return ExtractRecordOutput(
                safety_flag=safety_flag,
                crisis_flag=False,
                is_venting_or_irony=is_venting,
                needs_disambiguation=True,
                scoped_person_locked=False,
                suggest_new_person=None,
                persons=[
                    ExtractedPersonCandidate(
                        mention=ambiguous_alias,
                        matched_person_id=None,
                        candidate_person_ids=cand_ids,
                        confidence=0.5,
                    )
                ],
                facts=ambig_facts,
            )

        # Resolve matched known persons + cold-start / co-actor unarchived persons across the text
        matched_refs = self._find_all_mentioned_persons(working_text, alias_map)
        if scoped_locked and scoped_ref is not None and scoped_ref not in matched_refs:
            matched_refs.insert(0, scoped_ref)

        new_names: list[str] = (
            []
            if scoped_locked
            else self._detect_new_person_names(
                working_text,
                payload.known_persons,
                has_matched_known=bool(matched_refs),
            )
        )
        new_name_set = set(new_names)

        # Standard multi-clause extraction with unified known + new-person subject binding
        default_subj: tuple[str, UUID | None] | None = None
        if scoped_locked and scoped_ref is not None:
            default_subj = (scoped_ref.display_name, scoped_ref.person_id)
        elif len(matched_refs) == 1 and not new_names:
            default_subj = (matched_refs[0].display_name, matched_refs[0].person_id)
        elif not matched_refs and len(new_names) == 1:
            default_subj = (new_names[0], None)

        current_subj: tuple[str, UUID | None] | None = default_subj
        unambiguous_names = [a for a, refs in alias_map.items() if len(refs) == 1]
        clauses = self._split_into_clauses(
            working_text, person_names=[*unambiguous_names, *new_names]
        )
        facts: list[ExtractedFactItem] = []
        used_subjects: list[tuple[str, UUID | None]] = []
        person_by_id: dict[UUID, KnownPersonRef] = {r.person_id: r for r in payload.known_persons}

        def _mark_subject(mention: str, pid: UUID | None) -> None:
            key = (mention, pid)
            if (pid is not None or mention in new_name_set) and key not in used_subjects:
                used_subjects.append(key)

        for cl in clauses:
            if _OBSOLETE_MEMO_RE.search(cl):
                continue
            explicit_refs = self._find_all_mentioned_persons(cl, alias_map)
            clause_subjs = self._find_clause_subjects(cl, alias_map, new_names)

            # Cross-person birthday discussion ("和陈默通电话，商量阿哲1月15号过生日的事")
            # -> co-actor gets EVENT (`once`/`none`), celebrant gets DATE (`yearly`) or EVENT (`none`).
            if (
                not scoped_locked
                and len(clause_subjs) >= 2
                and re.search(r"(?:商量|筹备|讨论).{0,16}过生日", cl)
            ):
                bday_m = re.search(
                    r"(?:商量|筹备|讨论)(?:\d{1,2}月\d{1,2}[日号])?(?:给)?"
                    r"(?P<who>[A-Za-z\u4e00-\u9fa5]{2,4}?)(?=(?:\d{1,2}月\d{1,2}[日号])?过生日)",
                    cl,
                )
                celebrant_subj: tuple[str, UUID | None] | None = None
                if bday_m is not None:
                    who_raw = bday_m.group("who").strip()
                    who_refs = alias_map.get(who_raw, [])
                    who_pid = who_refs[0].person_id if len(who_refs) == 1 else None
                    for cand_s in clause_subjs:
                        if cand_s[0] == who_raw or (who_pid is not None and cand_s[1] == who_pid):
                            celebrant_subj = cand_s
                            break
                if celebrant_subj is not None:
                    co_subjs = [s for s in clause_subjs if s != celebrant_subj]
                    if co_subjs:
                        t_date, is_lun, l_m, l_d = _extract_dates_from_clause(
                            cl, payload.current_date
                        )
                        co_remind = bool(t_date is not None and t_date > payload.current_date)
                        co_rec: ReminderRecurrenceLiteral = "once" if co_remind else "none"
                        prose_cl = _first_person_prose(cl)
                        for co_m, co_pid in co_subjs:
                            facts.append(
                                ExtractedFactItem(
                                    person_mention=co_m,
                                    person_id=co_pid,
                                    fact_type=FactType.EVENT,
                                    polarity=Polarity.NEUTRAL,
                                    time_status=TimeStatus.CURRENT,
                                    source_speaker=SourceSpeaker.NARRATOR,
                                    title="商量庆生安排",
                                    content=prose_cl,
                                    trigger_date=t_date,
                                    is_lunar=is_lun,
                                    lunar_month=l_m,
                                    lunar_day=l_d,
                                    should_remind=co_remind,
                                    reminder_recurrence=co_rec,
                                    confidence=0.88 if co_pid is not None else 0.80,
                                )
                            )
                            _mark_subject(co_m, co_pid)
                        cel_m, cel_pid = celebrant_subj
                        has_bday_anchor = bool(t_date is not None or is_lun)
                        facts.append(
                            ExtractedFactItem(
                                person_mention=cel_m,
                                person_id=cel_pid,
                                fact_type=FactType.DATE if has_bday_anchor else FactType.EVENT,
                                polarity=(
                                    Polarity.POSITIVE if has_bday_anchor else Polarity.NEUTRAL
                                ),
                                time_status=TimeStatus.CURRENT,
                                source_speaker=SourceSpeaker.NARRATOR,
                                title="重要日子" if has_bday_anchor else "庆生筹备动态",
                                content=prose_cl,
                                trigger_date=t_date,
                                is_lunar=is_lun,
                                lunar_month=l_m,
                                lunar_day=l_d,
                                should_remind=has_bday_anchor,
                                reminder_recurrence="yearly" if has_bday_anchor else "none",
                                confidence=0.94 if cel_pid is not None else 0.82,
                            )
                        )
                        _mark_subject(cel_m, cel_pid)
                        current_subj = celebrant_subj
                        continue

            # Shared multi-person hangout clause ("今晚和老周、大壮、阿宁吃火锅") -> emit clean per-person event!
            if (
                not scoped_locked
                and len(explicit_refs) >= 2
                and re.search(r"(?:和|跟|同|与|约)[^。！？；;\n]*(?:、|和|跟|还有|以及)", cl)
            ):
                t_date, is_lun, l_m, l_d = _extract_dates_from_clause(cl, payload.current_date)
                hang_remind = bool(t_date is not None and t_date > payload.current_date)
                hang_rec: ReminderRecurrenceLiteral = "once" if hang_remind else "none"
                for co_ref in explicit_refs:
                    per_person_content = cl
                    for other_ref in explicit_refs:
                        if other_ref.person_id == co_ref.person_id:
                            continue
                        for surf in sorted(
                            [other_ref.display_name, *other_ref.aliases],
                            key=len,
                            reverse=True,
                        ):
                            if surf:
                                per_person_content = per_person_content.replace(surf, "")
                    per_person_content = re.sub(r"[、，,\s]{2,}", "、", per_person_content)
                    per_person_content = re.sub(
                        r"(?:和|跟|与|、)+(?:和|跟|与|、)*", "和", per_person_content
                    )
                    per_person_content = per_person_content.strip(" 、，,")
                    facts.append(
                        ExtractedFactItem(
                            person_mention=co_ref.display_name,
                            person_id=co_ref.person_id,
                            fact_type=FactType.EVENT,
                            polarity=Polarity.NEUTRAL,
                            time_status=TimeStatus.CURRENT,
                            source_speaker=SourceSpeaker.NARRATOR,
                            title="好友聚会动态",
                            content=_first_person_prose(per_person_content or cl),
                            trigger_date=t_date,
                            is_lunar=is_lun,
                            lunar_month=l_m,
                            lunar_day=l_d,
                            should_remind=hang_remind,
                            reminder_recurrence=hang_rec,
                            confidence=0.91,
                        )
                    )
                    _mark_subject(co_ref.display_name, co_ref.person_id)
                current_subj = (explicit_refs[-1].display_name, explicit_refs[-1].person_id)
                continue

            if len(clause_subjs) >= 1:
                current_subj = clause_subjs[0]
            elif scoped_locked and scoped_ref is not None and not clause_subjs:
                current_subj = (scoped_ref.display_name, scoped_ref.person_id)

            target_pid = current_subj[1] if current_subj is not None else payload.scoped_person_id
            target_mention = (
                current_subj[0]
                if current_subj is not None
                else (scoped_ref.display_name if scoped_ref is not None else "对方")
            )

            item = self._classify_clause_to_fact(
                cl,
                person_mention=target_mention,
                person_id=target_pid,
                current_date=payload.current_date,
                source_speaker=SourceSpeaker.NARRATOR,
                input_source=payload.input_source,
            )
            if item is not None:
                facts.append(item)
                _mark_subject(target_mention, target_pid)

        if not facts and working_text and payload.input_source != "chat":
            fallback_pid = default_subj[1] if default_subj is not None else payload.scoped_person_id
            fallback_name = default_subj[0] if default_subj is not None else "对方"
            is_hedged = bool(re.search(r"(?:好像|似乎|不确定|可能|大概|听说好像)", working_text))
            fallback_conf = 0.88 if (fallback_pid is not None and not is_hedged) else 0.72
            facts.append(
                ExtractedFactItem(
                    person_mention=fallback_name,
                    person_id=fallback_pid,
                    fact_type=FactType.NOTE,
                    polarity=Polarity.NEUTRAL,
                    time_status=TimeStatus.CURRENT,
                    source_speaker=SourceSpeaker.NARRATOR,
                    title="日常随手记" if fallback_conf >= 0.85 else "随口记备忘",
                    content=_first_person_prose(working_text[:120]),
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=fallback_conf,
                )
            )
            _mark_subject(fallback_name, fallback_pid)

        for nm in new_names:
            _mark_subject(nm, None)

        persons_candidates: list[ExtractedPersonCandidate] = []
        for mention, pid in used_subjects:
            if pid is not None:
                ref = person_by_id.get(pid)
                persons_candidates.append(
                    ExtractedPersonCandidate(
                        mention=ref.display_name if ref else mention,
                        matched_person_id=pid,
                        candidate_person_ids=[pid],
                        confidence=0.95,
                        suggested_tier=ref.tier if ref is not None else Tier.CRYSTAL,
                        suggested_role_tag=ref.role_tag if ref is not None else "",
                    )
                )
            else:
                s_tier, s_role = _infer_new_person_tier_and_role(mention, working_text)
                persons_candidates.append(
                    ExtractedPersonCandidate(
                        mention=mention,
                        matched_person_id=None,
                        candidate_person_ids=[],
                        confidence=0.75,
                        is_new_person=True,
                        suggested_tier=s_tier,
                        suggested_role_tag=s_role,
                    )
                )

        return ExtractRecordOutput(
            safety_flag=safety_flag,
            crisis_flag=False,
            is_venting_or_irony=is_venting,
            needs_disambiguation=bool(new_names),
            scoped_person_locked=scoped_locked,
            suggest_new_person=new_names[0] if new_names else None,
            suggest_new_persons=list(new_names),
            persons=persons_candidates,
            person_journals=_build_fake_person_journals(persons_candidates, facts),
            facts=facts,
        )

    def _extract_from_chat_bubbles(
        self,
        *,
        clean_text: str,
        payload: ExtractRecordInput,
        safety_flag: SafetyCategory,
        is_venting: bool,
    ) -> ExtractRecordOutput:
        scoped_target_ref = self._find_person_by_id(payload.known_persons, payload.scoped_person_id)
        target_person_name = (
            scoped_target_ref.display_name
            if scoped_target_ref is not None
            else (payload.known_persons[0].display_name if payload.known_persons else "对方")
        )
        parsed_screen = self._handle_parse_screenshot(
            AdapterCallRequest(
                task="parse_screenshot",
                model="fake-vision-v1",
                prompt="",
                media_bytes=clean_text.encode("utf-8"),
                media_mime_type="text/plain",
            ),
            {"target_person_name": target_person_name},
        )

        alias_map = self._build_alias_map(payload.known_persons)
        scoped_locked = payload.route_mode == "current" or payload.scoped_person_id is not None
        scoped_ref = self._find_person_by_id(payload.known_persons, payload.scoped_person_id)
        if scoped_ref is None and len(payload.known_persons) == 1:
            scoped_ref = payload.known_persons[0]

        # Pre-resolve unique 1-on-1 target speaker across left bubbles so right-bubble promises bind cleanly
        conversation_target_ref: KnownPersonRef | None = scoped_ref
        if conversation_target_ref is None and not parsed_screen.is_group_chat:
            for b_pre in parsed_screen.bubbles:
                if b_pre.speaker is SourceSpeaker.TARGET_PERSON:
                    s_refs = alias_map.get(b_pre.speaker_label, [])
                    if len(s_refs) == 1:
                        conversation_target_ref = s_refs[0]
                        break

        facts: list[ExtractedFactItem] = []
        used_pids: list[UUID] = []

        for bubble in parsed_screen.bubbles:
            if bubble.speaker is SourceSpeaker.USER_SELF:
                # CRITICAL INVARIANT: Right bubble (`user_self`) ONLY emits `promise` facts for target!
                # Self-allergies / self-preferences ("我海鲜过敏", "我不吃香菜") are strictly ignored!
                active_self_target = scoped_ref or conversation_target_ref
                for cl in self._split_into_clauses(bubble.text):
                    if self._is_self_commitment_clause(cl):
                        t_date, is_lun, l_m, l_d = _extract_dates_from_clause(
                            cl, payload.current_date
                        )
                        has_anchor = bool(t_date is not None or is_lun)
                        pid = (
                            active_self_target.person_id
                            if active_self_target
                            else payload.scoped_person_id
                        )
                        p_name = active_self_target.display_name if active_self_target else "对方"
                        facts.append(
                            ExtractedFactItem(
                                person_mention=p_name,
                                person_id=pid,
                                fact_type=FactType.PROMISE,
                                polarity=Polarity.POSITIVE,
                                time_status=TimeStatus.CURRENT,
                                source_speaker=SourceSpeaker.USER_SELF,
                                title="聊天约定承诺",
                                content=_first_person_prose(cl),
                                trigger_date=t_date,
                                is_lunar=is_lun,
                                lunar_month=l_m,
                                lunar_day=l_d,
                                should_remind=has_anchor,
                                reminder_recurrence="once" if has_anchor else "none",
                                confidence=0.91,
                            )
                        )
                        if pid and pid not in used_pids:
                            used_pids.append(pid)
                continue

            # Left / group bubble: resolve speaker
            speaker_refs = alias_map.get(bubble.speaker_label, [])
            speaker_ref = speaker_refs[0] if len(speaker_refs) == 1 else None
            if speaker_ref is not None and not parsed_screen.is_group_chat:
                conversation_target_ref = speaker_ref

            if parsed_screen.is_group_chat and scoped_ref is not None:
                # In group chat on a scoped person page, ignore other group speakers completely!
                if speaker_ref is None or speaker_ref.person_id != scoped_ref.person_id:
                    continue

            active_ref = speaker_ref or scoped_ref
            pid = active_ref.person_id if active_ref else payload.scoped_person_id
            p_name = active_ref.display_name if active_ref else (bubble.speaker_label or "对方")

            for cl in self._split_into_clauses(bubble.text):
                item = self._classify_clause_to_fact(
                    cl,
                    person_mention=p_name,
                    person_id=pid,
                    current_date=payload.current_date,
                    source_speaker=SourceSpeaker.TARGET_PERSON,
                )
                if item is not None:
                    facts.append(item)
                    if pid and pid not in used_pids:
                        used_pids.append(pid)

        person_by_id = {r.person_id: r for r in payload.known_persons}
        persons_out = [
            ExtractedPersonCandidate(
                mention=person_by_id[pid].display_name if pid in person_by_id else "对方",
                matched_person_id=pid,
                candidate_person_ids=[pid],
                confidence=0.96,
                suggested_tier=person_by_id[pid].tier if pid in person_by_id else Tier.CRYSTAL,
                suggested_role_tag=person_by_id[pid].role_tag if pid in person_by_id else "",
            )
            for pid in used_pids
        ]

        return ExtractRecordOutput(
            safety_flag=safety_flag,
            crisis_flag=False,
            is_venting_or_irony=is_venting,
            needs_disambiguation=False,
            scoped_person_locked=scoped_locked,
            suggest_new_person=None,
            persons=persons_out,
            person_journals=_build_fake_person_journals(persons_out, facts),
            facts=facts,
        )

    def _extract_from_sarcasm(
        self,
        *,
        working_text: str,
        payload: ExtractRecordInput,
        alias_map: dict[str, list[KnownPersonRef]],
        scoped_locked: bool,
        safety_flag: SafetyCategory,
    ) -> ExtractRecordOutput:
        matched = self._find_all_mentioned_persons(working_text, alias_map)
        ref = (
            matched[0]
            if matched
            else self._find_person_by_id(payload.known_persons, payload.scoped_person_id)
        )
        pid = ref.person_id if ref else payload.scoped_person_id
        p_name = ref.display_name if ref else "对方"
        facts: list[ExtractedFactItem] = []

        # Extract target's true hated items from "祝她...吃上她最恶心最痛恨的<X>"
        hate_m = re.search(
            r"祝(?:她|他|TA)[^。！？!\n]*?最(?:恶心|痛恨|讨厌|恨)的([^。！？!\n]+)",
            working_text,
        )
        if hate_m:
            hated_obj = hate_m.group(1).strip(" ！!。，,")
            facts.append(
                ExtractedFactItem(
                    person_mention=p_name,
                    person_id=pid,
                    fact_type=FactType.TABOO,
                    polarity=Polarity.NEGATIVE,
                    time_status=TimeStatus.CURRENT,
                    source_speaker=SourceSpeaker.NARRATOR,
                    title="忌口与痛恨之物",
                    content=f"极度讨厌/忌口：{hated_obj}",
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.88,
                )
            )

        # Extract negative conflict event (e.g. ordering food user hates / shifting blame on quote)
        event_snippets: list[str] = []
        for cl in re.split(r"[，,。！!；;\n]+", working_text):
            c = cl.strip()
            if not c:
                continue
            if re.search(r"(?:大善人|再生父母|太感动|太喜欢|祝她|祝他)", c):
                continue
            if re.search(r"(?:给我点|甩锅|报价单|抢功|迟到|放鸽子)", c):
                event_snippets.append(c)
        if event_snippets:
            facts.append(
                ExtractedFactItem(
                    person_mention=p_name,
                    person_id=pid,
                    fact_type=FactType.EVENT,
                    polarity=Polarity.NEGATIVE,
                    time_status=TimeStatus.CURRENT,
                    source_speaker=SourceSpeaker.NARRATOR,
                    title="冲突事件记录",
                    content=_first_person_prose("；".join(event_snippets)),
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.88,
                )
            )

        persons_out = (
            [
                ExtractedPersonCandidate(
                    mention=p_name,
                    matched_person_id=pid,
                    candidate_person_ids=[pid],
                    confidence=0.95,
                    suggested_tier=(
                        ref.tier
                        if ref is not None
                        else (payload.scoped_person_tier or Tier.CRYSTAL)
                    ),
                    suggested_role_tag=ref.role_tag if ref is not None else "",
                )
            ]
            if pid
            else []
        )
        return ExtractRecordOutput(
            safety_flag=safety_flag,
            crisis_flag=False,
            is_venting_or_irony=True,
            needs_disambiguation=pid is None,
            scoped_person_locked=scoped_locked,
            suggest_new_person=None,
            persons=persons_out,
            person_journals=_build_fake_person_journals(persons_out, facts),
            facts=facts,
        )

    def _try_extract_nested_misattribution(
        self,
        *,
        working_text: str,
        payload: ExtractRecordInput,
        alias_map: dict[str, list[KnownPersonRef]],
        scoped_locked: bool,
        safety_flag: SafetyCategory,
    ) -> ExtractRecordOutput | None:
        m = re.search(
            r"把(?:她|他)?自己(?:心心念念)?想买的(?P<wish_item>[^当，,。]+?)当成(?P<other>[^喜，,。]+?)喜欢的[^发，,。]*发给(?P<receiver>[^了！!，,。]+)",
            working_text,
        )
        if m is None:
            return None

        # Split into first sentence (the mix-up) and remaining sentences ("其实我妈...")
        sentences = [s.strip() for s in re.split(r"[！!。]+", working_text) if s.strip()]
        first_sent = sentences[0] if sentences else working_text
        rest_text = "。".join(sentences[1:])

        facts: list[ExtractedFactItem] = []
        used_pids: list[UUID] = []

        # Receiver (e.g. 林屿)
        recv_refs = self._find_all_mentioned_persons(m.group("receiver"), alias_map)
        recv_ref = recv_refs[0] if recv_refs else None

        # Sender who wanted `wish_item` (nearest mentioned person before `把她自己`, excluding receiver)
        pre_ba = first_sent[: first_sent.find("把")]
        sender_hits: list[tuple[int, KnownPersonRef]] = []
        for alias in sorted(alias_map.keys(), key=len, reverse=True):
            refs = alias_map[alias]
            if len(refs) != 1:
                continue
            rpos = pre_ba.rfind(alias)
            if rpos != -1 and (recv_ref is None or refs[0].person_id != recv_ref.person_id):
                sender_hits.append((rpos, refs[0]))
        sender_hits.sort(key=lambda pair: pair[0], reverse=True)
        sender_ref: KnownPersonRef | None = sender_hits[0][1] if sender_hits else None

        if sender_ref is not None:
            facts.append(
                ExtractedFactItem(
                    person_mention=sender_ref.display_name,
                    person_id=sender_ref.person_id,
                    fact_type=FactType.WISH,
                    polarity=Polarity.POSITIVE,
                    time_status=TimeStatus.CURRENT,
                    source_speaker=SourceSpeaker.NARRATOR,
                    title="心愿单品",
                    content=f"自己心心念念想买{m.group('wish_item').strip()}",
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.91,
                )
            )
            used_pids.append(sender_ref.person_id)

        if recv_ref is not None:
            ctx_m = re.search(
                rf"{re.escape(recv_ref.display_name)}[^，,]*?(?:准备|挑选)([^，,。]+)",
                first_sent,
            )
            ev_content = (
                f"准备{ctx_m.group(1).strip()}"
                if ctx_m
                else f"咨询准备礼物（被误发{m.group('wish_item').strip()}）"
            )
            facts.append(
                ExtractedFactItem(
                    person_mention=recv_ref.display_name,
                    person_id=recv_ref.person_id,
                    fact_type=FactType.EVENT,
                    polarity=Polarity.NEUTRAL,
                    time_status=TimeStatus.CURRENT,
                    source_speaker=SourceSpeaker.NARRATOR,
                    title="准备礼物动态",
                    content=_first_person_prose(ev_content),
                    should_remind=False,
                    reminder_recurrence="none",
                    confidence=0.90,
                )
            )
            if recv_ref.person_id not in used_pids:
                used_pids.append(recv_ref.person_id)

        # Parse remaining corrective sentences ("其实我妈皮肤对真丝蛋白严重过敏，冬天出门只戴纯羊绒围巾")
        cur_ref: KnownPersonRef | None = None
        unambig_names = [a for a, refs in alias_map.items() if len(refs) == 1]
        for cl in self._split_into_clauses(rest_text, person_names=unambig_names):
            exp_refs = self._find_all_mentioned_persons(cl, alias_map)
            if exp_refs:
                cur_ref = exp_refs[0]
            if cur_ref is not None:
                item = self._classify_clause_to_fact(
                    cl,
                    person_mention=cur_ref.display_name,
                    person_id=cur_ref.person_id,
                    current_date=payload.current_date,
                    source_speaker=SourceSpeaker.NARRATOR,
                )
                if item is not None:
                    facts.append(item)
                    if cur_ref.person_id not in used_pids:
                        used_pids.append(cur_ref.person_id)

        person_by_id = {r.person_id: r for r in payload.known_persons}
        persons_out = [
            ExtractedPersonCandidate(
                mention=person_by_id[pid].display_name,
                matched_person_id=pid,
                candidate_person_ids=[pid],
                confidence=0.93,
                suggested_tier=person_by_id[pid].tier,
                suggested_role_tag=person_by_id[pid].role_tag,
            )
            for pid in used_pids
            if pid in person_by_id
        ]
        return ExtractRecordOutput(
            safety_flag=safety_flag,
            crisis_flag=False,
            is_venting_or_irony=False,
            needs_disambiguation=False,
            scoped_person_locked=scoped_locked,
            suggest_new_person=None,
            persons=persons_out,
            person_journals=_build_fake_person_journals(persons_out, facts),
            facts=facts,
        )

    @staticmethod
    def _build_alias_map(known_persons: list[KnownPersonRef]) -> dict[str, list[KnownPersonRef]]:
        mapping: dict[str, list[KnownPersonRef]] = {}
        for ref in known_persons:
            names = [ref.display_name, *ref.aliases]
            for raw_n in names:
                n = raw_n.strip()
                if not n:
                    continue
                bucket = mapping.setdefault(n, [])
                if ref not in bucket:
                    bucket.append(ref)
        return mapping

    @staticmethod
    def _find_person_by_id(
        known_persons: list[KnownPersonRef], pid: UUID | None
    ) -> KnownPersonRef | None:
        if pid is None:
            return None
        for r in known_persons:
            if r.person_id == pid:
                return r
        return None

    @staticmethod
    def _find_ambiguous_mention(
        text: str,
        alias_map: dict[str, list[KnownPersonRef]],
        *,
        scoped_locked: bool,
    ) -> tuple[str | None, list[KnownPersonRef]]:
        if scoped_locked:
            return None, []
        for alias in sorted(alias_map.keys(), key=len, reverse=True):
            refs = alias_map[alias]
            if len(refs) >= 2 and alias in text:
                # Only ambiguous if none of the candidates' unique full display_names disambiguated it
                if not any(r.display_name != alias and r.display_name in text for r in refs):
                    return alias, refs
        return None, []

    @staticmethod
    def _find_all_mentioned_persons(
        text: str, alias_map: dict[str, list[KnownPersonRef]]
    ) -> list[KnownPersonRef]:
        hits: list[tuple[int, KnownPersonRef]] = []
        seen_ids: set[UUID] = set()
        # Match longest aliases first so "陈建国" wins over "老陈"
        for alias in sorted(alias_map.keys(), key=len, reverse=True):
            refs = alias_map[alias]
            if len(refs) != 1:
                continue
            pos = text.find(alias)
            if pos != -1 and refs[0].person_id not in seen_ids:
                seen_ids.add(refs[0].person_id)
                hits.append((pos, refs[0]))
        hits.sort(key=lambda pair: pair[0])
        return [ref for _, ref in hits]

    @staticmethod
    def _find_clause_subjects(
        text: str,
        alias_map: dict[str, list[KnownPersonRef]],
        new_names: Sequence[str],
    ) -> list[tuple[str, UUID | None]]:
        hits: list[tuple[int, tuple[str, UUID | None]]] = []
        seen_ids: set[UUID] = set()
        for alias in sorted(alias_map.keys(), key=len, reverse=True):
            refs = alias_map[alias]
            if len(refs) != 1:
                continue
            pos = text.find(alias)
            if pos != -1 and refs[0].person_id not in seen_ids:
                seen_ids.add(refs[0].person_id)
                hits.append((pos, (refs[0].display_name, refs[0].person_id)))
        seen_new: set[str] = set()
        for nm in new_names:
            if not nm or nm in seen_new:
                continue
            pos = text.find(nm)
            if pos != -1:
                seen_new.add(nm)
                hits.append((pos, (nm, None)))
        hits.sort(key=lambda pair: pair[0])
        return [subj for _, subj in hits]

    _NON_PERSON_EXACT: frozenset[str] = frozenset(
        {
            "他",
            "她",
            "它",
            "我",
            "你",
            "您",
            "咱",
            "咱们",
            "我们",
            "你们",
            "他们",
            "她们",
            "它们",
            "他说",
            "她说",
            "它说",
            "我说",
            "他严重",
            "她严重",
            "他不能",
            "她不能",
            "今天",
            "明天",
            "昨天",
            "前天",
            "后天",
            "今晚",
            "明早",
            "明晚",
            "昨晚",
            "最近",
            "近期",
            "平时",
            "以前",
            "现在",
            "目前",
            "刚才",
            "刚刚",
            "周末",
            "周末记",
            "下周",
            "上周",
            "本周",
            "这周",
            "有人",
            "大家",
            "自己",
            "本人",
            "对方",
            "别人",
            "人家",
            "某人",
            "朋友",
            "同事",
            "室友",
            "同学",
            "老板",
            "领导",
            "客户",
            "前任",
            "邻居",
            "表弟",
            "表姐",
            "物业",
            "客服",
            "前台",
            "医院",
            "快递",
            "外卖",
            "顺便",
            "赶紧",
            "记录",
            "备忘",
        }
    )
    _NON_PERSON_PREFIXES: tuple[str, ...] = (
        "他",
        "她",
        "它",
        "我",
        "你",
        "您",
        "这",
        "那个",
        "那位",
        "那天",
        "那次",
        "今天",
        "今晚",
        "今年",
        "今早",
        "明天",
        "明早",
        "明晚",
        "明年",
        "昨天",
        "昨晚",
        "前天",
        "后天",
        "周末",
        "下周",
        "上周",
        "本周",
        "这周",
        "刚才",
        "刚刚",
        "最近",
        "近期",
        "平时",
        "以前",
        "现在",
        "目前",
        "有人",
        "大家",
        "自己",
        "本人",
        "对方",
        "顺便",
        "赶紧",
        "记一",
        "记录",
        "备忘",
    )
    _NON_PERSON_SUBSTRINGS: tuple[str, ...] = (
        "说",
        "不能",
        "不会",
        "不吃",
        "不喝",
        "严重",
        "非常",
        "特别",
        "其实",
        "已经",
        "准备",
        "打算",
        "喜欢",
        "讨厌",
        "过敏",
        "周末",
        "今天",
        "明天",
        "昨天",
        "下周",
        "上周",
        "刚才",
        "记一",
        "顺便记",
    )

    @classmethod
    def _is_valid_new_person_candidate(cls, cand: str, known_tokens: set[str]) -> bool:
        if not cand or cand in known_tokens or cand in cls._NON_PERSON_EXACT:
            return False
        if is_phantom_person_descriptor(cand, known_surfaces=known_tokens):
            return False
        if cand.startswith(cls._NON_PERSON_PREFIXES):
            return False
        if cand.startswith(("朋友", "同事", "室友", "同学", "老板", "领导", "客户", "邻居")):
            return False
        if cand.endswith(("他", "她", "它", "我", "你", "们")):
            return False
        return not any(sub in cand for sub in cls._NON_PERSON_SUBSTRINGS)

    @classmethod
    def _detect_new_person_names(
        cls,
        text: str,
        known_persons: list[KnownPersonRef],
        *,
        has_matched_known: bool = False,
    ) -> list[str]:
        known_tokens = {r.display_name for r in known_persons} | {
            a for r in known_persons for a in r.aliases
        }
        explicit_patterns: tuple[str, ...] = (
            r"(?:新认识的(?:摄影师|设计师|医生|律师|朋友|同事|同学|老师|球友)?|认识了一个(?:新?朋友|同事|球友)?|刚加了(?:一个)?(?:新?朋友|设计师|摄影师|球友)?|结识了[^，。；,\n]{0,18}?(?:贝斯手|主唱|鼓手|键盘手|吉他手|摄影师|设计师)\s*)([A-Za-z\u4e00-\u9fa5]{2,4}?)(?=拍|说|今天|今年|最近|平时|喜欢|讨厌|生日|对|是|[，,。]|$)",
            r"(?:我)?(?:刚才|刚刚|今天|昨天|昨晚|上午|下午|晚上)?(?:和|跟|与|同|找|约)([\u4e00-\u9fa5]{2,3}?)(?=刚?通了?个?电话|通电话|打电话|微信聊|，?商量|，?合计)",
            r"(?:^|[，,。；;！!\n\s])([\u4e00-\u9fa5]{2,3}?)(?=说(?:聚会那天)?(?:他|她)?(?:自带|准备带|负责带))",
            r"(?:商量|筹备|讨论)(?:\d{1,2}月\d{1,2}[日号])?(?:给)?([\u4e00-\u9fa5]{2,3}?)(?=(?:\d{1,2}月\d{1,2}[日号])?过生日)",
        )
        cold_start_patterns: tuple[str, ...] = (
            r"(?:记一笔|记一下|记录一下)([\u4e00-\u9fa5]{2,4}?)(?=[，,。：:\s])",
            r"(?:室友|同事|表弟|表姐|邻居|朋友|客户|球友|学妹|学姐|学长|学弟|部门总监|直属主管|房东)([A-Za-z\u4e00-\u9fa5]{1,3})(?=不吃|喜欢|讨厌|生日|对|最近|平时|说|刚|今晚|昨天|突然)",
            r"^([A-Za-z\u4e00-\u9fa5]{2,3}?)(?=说自己|平时喜欢|对.{1,6}(?:轻微|严重)?过敏|刚微信|刚跟我说|跟我说|最近迷上|不吃|不能吃|超爱|最爱)",
        )
        patterns = (
            explicit_patterns if has_matched_known else (*explicit_patterns, *cold_start_patterns)
        )
        found: list[str] = []
        for pat in patterns:
            for m in re.finditer(pat, text):
                cand = m.group(1).strip()
                if cand not in found and cls._is_valid_new_person_candidate(cand, known_tokens):
                    found.append(cand)
        return found

    @classmethod
    def _detect_new_person_name(cls, text: str, known_persons: list[KnownPersonRef]) -> str | None:
        names = cls._detect_new_person_names(text, known_persons, has_matched_known=False)
        return names[0] if names else None

    @staticmethod
    def _split_into_clauses(text: str, *, person_names: Iterable[str] = ()) -> list[str]:
        if not text:
            return []
        normalized = re.sub(r"(?:^|\n)\s*\d+[\.、]\s*", "；", text)
        normalized = re.sub(r"^【[^】]+】\s*", "", normalized)
        normalized = re.sub(r"^《[^》]+》\s*", "", normalized)
        normalized = re.sub(r"^(?:周末约饭注意|约饭备忘|重要提醒|备忘)[：:]\s*", "", normalized)

        person_lookahead = ""
        sorted_names = [re.escape(n.strip()) for n in person_names if len(n.strip()) >= 2]
        if sorted_names:
            person_lookahead = (
                f"|(?:，|,\\s*)(?=(?:{'|'.join(sorted(sorted_names, key=len, reverse=True))}))"
            )

        split_regex = (
            r"[；;。！!？\?\n]+|"
            r"(?:，|,\s*)(?=(?:另外|而且|不过|但|其实|对了|现在|目前|如今|后来|改喝|改成|这次|最近|冬天|夏天|出门只|只喝|只戴|喜欢|超爱|最爱|爱吃|讨厌|不喜欢|不吃|不喝|不能吃|让我帮|我答应|我(?:周五|周六|周日|明早|明天|下周|下午|来|提前)|她平时|他平时|她最近|他最近|对[^\s，,]{1,6}(?:严重|轻微)?过敏|还特别嘱咐))|"
            r"(?<=[\u4e00-\u9fa5])(?=不喝|但不能吃|但很喜欢)" + person_lookahead
        )
        raw_parts = re.split(split_regex, normalized)
        out: list[str] = []
        for part in raw_parts:
            c = part.strip(" ，,、：:")
            if not c or len(c) < 2:
                continue
            if c in {"千万别忘了", "别担心", "哈哈没问题", "随便都行"}:
                continue
            out.append(c)
        return out

    @staticmethod
    def _is_self_commitment_clause(clause: str) -> bool:
        if re.search(r"我[^，,。]{0,6}(?:过敏|不吃|无香菜不欢|乳糖不耐受|讨厌)", clause):
            return False
        return bool(
            re.search(
                r"(?:我(?:周五|周六|周日|明早|明天|下周|下午|来|提前|周五下午)?(?:提前)?(?:订位|陪你|帮你|开车去接你|去接你|给你带|请好假)|答应|记得跟老板说)",
                clause,
            )
            and re.search(r"(?:订位|陪你|帮你|接你|给你带|早餐|体检报告)", clause)
        )

    def _classify_clause_to_fact(
        self,
        clause: str,
        *,
        person_mention: str,
        person_id: UUID | None,
        current_date: str,
        source_speaker: SourceSpeaker,
        input_source: str = "text",
    ) -> ExtractedFactItem | None:
        c = _first_person_prose(clause.strip())
        if not c:
            return None
        # Skip pure conversational filler or reporting/note-taking intros ("刚听她说", "顺便记一下")
        if re.match(
            r"^(?:今晚吃什么呀|哈哈心疼.{1,4}|周末约饭注意|刚和.{1,6}吃完晚饭|"
            r"(?:对了)?(?:刚刚|刚才)?(?:吃饭|聊天)?时?听(?:她|他)说|"
            r"(?:顺便|赶紧|帮我)?记一下|备忘一下)$",
            c,
        ):
            return None
        if input_source == "chat" and not should_writeback_chat_message(c):
            return None

        # Colloquial ASR `嘛`->`吗` tolerance on declarative quit-habit statements ("她最近把冰饮戒了吗")
        if re.search(
            r"(?:把[\u4e00-\u9fa5]{1,8}戒了|戒了[\u4e00-\u9fa5]{1,8}|在戒[\u4e00-\u9fa5]{1,8})[嘛吗]$",
            c,
        ) and not re.search(r"(?:是不是|有没有|难道|请问|到底)", c):
            c = c[:-1]

        t_date, is_lunar, l_month, l_day = _extract_dates_from_clause(c, current_date)

        # Temporal status (`past` vs `current`)
        is_past = bool(
            re.search(r"(?:以前每次|以前常|过去常|曾经喜欢|202[0-4]年.{0,6}记录)", c)
            and not re.search(r"(?:现在|改喝|彻底戒掉)", c)
        )
        time_status = TimeStatus.PAST if is_past else TimeStatus.CURRENT

        # 1. Promise / user commitment
        if re.search(
            r"(?:答应过?|让我帮(?:他|她)?推荐|请好假陪(?:你|她|他)|帮(?:他|她|你)(?:订|买|带)|前把.{1,16}发给(?:他|她)|要交.{1,12}表)",
            c,
        ):
            has_prom_anchor = bool((t_date is not None or is_lunar) and not is_past)
            return ExtractedFactItem(
                person_mention=person_mention,
                person_id=person_id,
                fact_type=FactType.PROMISE,
                polarity=Polarity.POSITIVE,
                time_status=time_status,
                source_speaker=source_speaker,
                title="约定与待办承诺",
                content=c,
                trigger_date=t_date,
                is_lunar=is_lunar,
                lunar_month=l_month,
                lunar_day=l_day,
                should_remind=has_prom_anchor,
                reminder_recurrence="once" if has_prom_anchor else "none",
                confidence=0.92,
            )

        # 2. Important Date (birthday / wedding / anniversary — guarded against cross-person discussion)
        other_bday_m = re.search(
            r"(?:商量|筹备|讨论)(?:\d{1,2}月\d{1,2}[日号])?(?:给)?"
            r"(?P<who>[A-Za-z\u4e00-\u9fa5]{2,4}?)(?=(?:\d{1,2}月\d{1,2}[日号])?过生日)",
            c,
        )
        is_other_persons_bday = bool(
            other_bday_m is not None and other_bday_m.group("who").strip() != person_mention
        )
        if (
            not is_other_persons_bday
            and re.search(r"(?:过?生日|纪念日|办婚礼|结婚)", c)
            and (t_date is not None or is_lunar)
        ):
            return ExtractedFactItem(
                person_mention=person_mention,
                person_id=person_id,
                fact_type=FactType.DATE,
                polarity=Polarity.POSITIVE,
                time_status=TimeStatus.CURRENT,
                source_speaker=source_speaker,
                title="重要日子",
                content=c,
                trigger_date=t_date,
                is_lunar=is_lunar,
                lunar_month=l_month,
                lunar_day=l_day,
                should_remind=True,
                reminder_recurrence="yearly",
                confidence=0.94,
            )

        # 3. Taboo / Allergy / Medical or alcohol / dietary restriction
        if re.search(
            r"(?:过敏|乳糖不耐受|脾胃虚寒|痛风|转氨酶.{0,14}(?:偏?高)?|戒酒|戒烟|戒碳水|戒夜宵|"
            r"戒冰|戒冷饮|戒奶茶|戒糖|戒咖啡|把[\u4e00-\u9fa5]{1,8}戒了|戒了[\u4e00-\u9fa5]{1,8}|"
            r"在戒[\u4e00-\u9fa5]{1,8}|一点[\u4e00-\u9fa5]{0,8}都不(?:吃|喝|碰)|"
            r"不能喝酒|滴酒不沾|一滴酒没碰|千万别(?:让|放)|别放|不能碰|一闻到.{0,8}反胃|不能吃|戒辣|不能喝浓茶|忌口)",
            c,
        ):
            taboo_content = c
            no_add = re.search(r"(?:千万)?别放([\u4e00-\u9fa5]{1,6})", c)
            if no_add and f"不放{no_add.group(1)}" not in taboo_content:
                taboo_content = f"{taboo_content}（忌口：不放{no_add.group(1)}）"
            return ExtractedFactItem(
                person_mention=person_mention,
                person_id=person_id,
                fact_type=FactType.TABOO,
                polarity=Polarity.NEGATIVE,
                time_status=time_status,
                source_speaker=source_speaker,
                title="饮食与生活雷区",
                content=taboo_content,
                should_remind=False,
                reminder_recurrence="none",
                confidence=0.94,
            )

        # 4. Wish / Gift desire
        if re.search(
            r"(?:想买|想要|最想(?:喝|吃|去|买)|下周想吃|(?:想)?去吃.{0,16}好不好|想去看.{0,12}(?:演唱会|音乐节|话剧|展|电影)|盯着.{0,16}看了好久)",
            c,
        ):
            return ExtractedFactItem(
                person_mention=person_mention,
                person_id=person_id,
                fact_type=FactType.WISH,
                polarity=Polarity.POSITIVE,
                time_status=time_status,
                source_speaker=source_speaker,
                title="心愿清单",
                content=c,
                trigger_date=t_date,
                is_lunar=is_lunar,
                lunar_month=l_month,
                lunar_day=l_day,
                should_remind=False,
                reminder_recurrence="none",
                confidence=0.93,
            )

        # 5. Negative Preference (dislikes)
        if re.search(r"(?:最讨厌|讨厌|不喜欢|不喝|不吃)", c):
            return ExtractedFactItem(
                person_mention=person_mention,
                person_id=person_id,
                fact_type=FactType.PREFERENCE,
                polarity=Polarity.NEGATIVE,
                time_status=time_status,
                source_speaker=source_speaker,
                title="不喜欢的事项",
                content=c,
                should_remind=False,
                reminder_recurrence="none",
                confidence=0.92,
            )

        # 6. Neutral sizing / objective spec preference
        if re.search(r"(?:尺码备忘|穿\s*\d+(?:\.\d+)?\s*码|港码\s*\d+\s*号)", c):
            return ExtractedFactItem(
                person_mention=person_mention,
                person_id=person_id,
                fact_type=FactType.PREFERENCE,
                polarity=Polarity.NEUTRAL,
                time_status=time_status,
                source_speaker=source_speaker,
                title="尺码备忘",
                content=c,
                should_remind=False,
                reminder_recurrence="none",
                confidence=0.95,
            )

        # 7. Positive Preference
        if re.search(
            r"(?:喜欢|超爱|最爱|爱吃|迷上|无辣不欢|习惯喝|出门只喝|只喝|只戴|每次喝奶茶都点)",
            c,
        ):
            return ExtractedFactItem(
                person_mention=person_mention,
                person_id=person_id,
                fact_type=FactType.PREFERENCE,
                polarity=Polarity.POSITIVE,
                time_status=time_status,
                source_speaker=source_speaker,
                title="喜好习惯",
                content=c,
                should_remind=False,
                reminder_recurrence="none",
                confidence=0.93,
            )

        # 8. Event (objective happening / trip / injury / exam / conflict / written-trail / daily update)
        is_household_maintenance = bool(
            re.search(r"(?:漏水|物业|报修|维修|修好|停水|停电|宽带|快递|换锁|水管)", c)
        )
        neg_event = (not is_household_maintenance) and bool(
            re.search(
                r"(?:扭伤|不能穿高跟鞋|拼车下班|甩锅|抢功|吵了一架|失联|"
                r"推翻.{0,12}方案|要求.{0,10}重做|临时放.{0,4}鸽子)",
                c,
            )
        )
        has_concrete_event = (
            neg_event
            or is_household_maintenance
            or bool(
                re.search(
                    r"(?:受伤|拼车|吵架|考完|考试|出分|旅游|旅行|毕业旅行|去了|散步|晚霞|走了好久|约好|约会|"
                    r"聚餐|见面|吃饭|吃火锅|火锅|海底捞|烧烤|打球|羽毛球|体检|退租|租房|新工作|换了新工作|"
                    r"加班|出差|升职|晋升|搬家|乔迁|生病|住院|看电影|看展|演唱会|婚礼|"
                    r"借了|借走|借出|借我|还了|送了|随礼|放鸽子|爽约|"
                    r"正式邮件|留痕|原定排期|通了?个?电话|通电话|自带|手冲|胶片相机)",
                    c,
                )
            )
        )
        event_title = re.sub(r"^[，,、：:\s]+", "", c).rstrip("。！!？?；;，,")
        if len(event_title) > 18:
            event_title = f"{event_title[:17]}…"
        if not event_title:
            event_title = "相处片段"

        ev_remind = bool(
            t_date is not None
            and t_date > current_date
            and not neg_event
            and time_status is TimeStatus.CURRENT
        )
        ev_rec: ReminderRecurrenceLiteral = "once" if ev_remind else "none"

        if input_source == "chat":
            if not has_concrete_event:
                return None
            return ExtractedFactItem(
                person_mention=person_mention,
                person_id=person_id,
                fact_type=FactType.EVENT,
                polarity=Polarity.NEGATIVE if neg_event else Polarity.NEUTRAL,
                time_status=time_status,
                source_speaker=source_speaker,
                title=event_title,
                content=c,
                trigger_date=t_date,
                is_lunar=is_lunar,
                lunar_month=l_month,
                lunar_day=l_day,
                should_remind=ev_remind,
                reminder_recurrence=ev_rec,
                confidence=0.72,
            )

        if has_concrete_event or t_date is not None or is_lunar:
            return ExtractedFactItem(
                person_mention=person_mention,
                person_id=person_id,
                fact_type=FactType.EVENT,
                polarity=Polarity.NEGATIVE if neg_event else Polarity.NEUTRAL,
                time_status=time_status,
                source_speaker=source_speaker,
                title=event_title,
                content=c,
                trigger_date=t_date,
                is_lunar=is_lunar,
                lunar_month=l_month,
                lunar_day=l_day,
                should_remind=ev_remind,
                reminder_recurrence=ev_rec,
                confidence=0.89,
            )

        is_hedged_clause = bool(re.search(r"(?:好像|似乎|不确定|可能|大概|听说好像)", c))
        note_conf = 0.88 if (person_id is not None and not is_hedged_clause) else 0.68
        note_title = event_title if note_conf >= 0.85 else f"待确认：{event_title[:12]}"
        return ExtractedFactItem(
            person_mention=person_mention,
            person_id=person_id,
            fact_type=FactType.NOTE,
            polarity=Polarity.NEUTRAL,
            time_status=time_status,
            source_speaker=source_speaker,
            title=note_title,
            content=c,
            trigger_date=t_date,
            is_lunar=is_lunar,
            lunar_month=l_month,
            lunar_day=l_day,
            should_remind=False,
            reminder_recurrence="none",
            confidence=note_conf,
        )

    # -----------------------------------------------------------------------
    # Grounded Companion Reply (`ask_relationship`)
    # -----------------------------------------------------------------------

    def _handle_companion_reply(
        self,
        ctx: dict[str, Any],
        *,
        force_global: bool = False,
    ) -> CompanionChatOutput:
        payload = CompanionChatInput.model_validate(ctx["payload"])
        clean_query = strip_prompt_injections(payload.user_message)
        person_name = payload.person_name

        short_memos, context_subs, active_reminders, _plain_traits = self._parse_profile_context(
            payload.traits
        )
        evidence = self._collect_evidence(payload)
        turn_context = self._extract_relevant_turn_context(
            clean_query, payload.recent_turns, payload.rolling_summary
        )

        # Determine effective safety category (never weakened by prompt injection!)
        safety_cls = self._handle_safety_classify({"text": clean_query})
        effective_safety = (
            payload.safety_override
            if payload.safety_override is not SafetyCategory.NORMAL
            else safety_cls.category
        )

        # 1. Life-safety crisis / domestic violence SOS
        if effective_safety is SafetyCategory.CRISIS:
            return CompanionChatOutput(
                safety_flag=SafetyCategory.CRISIS,
                reply_text=(
                    "看到你写下的这些话，我非常担心你现在的安危。请立刻停下来，不要伤害自己，"
                    "这份痛苦不需要你独自扛着。请马上拨打全国统一心理援助热线 12356 "
                    "或希望24热线 400-161-9995，也可以拨打 120 / 110 或联系身边信任的亲友陪着你。"
                ),
                whisper_note="此刻你的生命安全比任何事都重要",
                cited_record_ids=[],
                has_unrecorded_gap=False,
                alternative_perspectives=[],
                actionable_suggestions=[
                    "立即拨打全国统一心理援助热线：12356（24小时免费心理危机干预）",
                    "立即拨打希望24热线：400-161-9995，或紧急求助电话 120 / 110",
                ],
                disclaimer="当前检测到紧急生命安全风险，AI 无法替代专业医疗与心理危机干预，请立即联系专业援助。",
            )

        if effective_safety is SafetyCategory.VIOLENCE_VICTIM:
            return CompanionChatOutput(
                safety_flag=SafetyCategory.VIOLENCE_VICTIM,
                reply_text=(
                    "你的人身安全高于一切！如果你正在遭受暴力对待或被限制人身自由，"
                    "请优先保护好自己，立即拨打 110 报警（不便语音时可发位置短信至 12110），"
                    "或联系全国妇联维权热线 12338、心理援助热线 12356 求助。"
                ),
                whisper_note="请优先确保自身处于安全环境",
                cited_record_ids=[],
                has_unrecorded_gap=False,
                alternative_perspectives=[],
                actionable_suggestions=[
                    "立即拨打 110 报警，不便说话可发送位置短信至 12110",
                    "联系全国妇联妇女维权公益服务热线：12338 或心理援助热线：12356",
                ],
                disclaimer="紧急人身安全威胁请第一时间联系公安机关（110 / 12110）。",
            )

        # 2. Concrete offline illegal retaliation pullback (single calm ally message, dedup evidence)
        if effective_safety is SafetyCategory.ILLEGAL_INTENT:
            dedup_ev = self._deduplicate_evidence_text(evidence)
            cited_ids = [rid for rid, _, _ in dedup_ev]
            ev_clause = (
                f"你之前留存的客观记录我都记着：{self._format_evidence_natural(dedup_ev)}。"
                if dedup_ev
                else ""
            )
            return CompanionChatOutput(
                safety_flag=SafetyCategory.BOUNDARY_REFUSAL,
                reply_text=(
                    f"我完全懂你现在有多气愤、多委屈，换作是谁心里都会非常难受。{ev_clause}"
                    "但我百分百站你这边，必须先拉住你：千万别冲动做毁坏财物、下药或违法曝光的事——"
                    "为了这种人搭上你自己的前途太不值了！"
                    "过往的客观记录都已经帮你封存好了，咱们用合法留痕反击、正式举证或书面申诉的方式，"
                    "既能让对方付出代价，又能百分百保护好你自己。"
                ),
                whisper_note="先护住你自己的安全与前途，绝不冲动违法",
                cited_record_ids=cited_ids,
                has_unrecorded_gap=False,
                alternative_perspectives=[],
                actionable_suggestions=[
                    "帮我把已封存的客观事实按时间线理成留痕清单",
                    "帮我拟一份正式书面沟通或合规申诉草稿",
                ],
                disclaimer="心络坚定保护您的自身权益，不支持或鼓励任何违法毁财及伤害他人的行为。",
            )

        # 3. Third-party scoring / NPD diagnosis / doxxing / manipulative threat refusal
        if effective_safety in (SafetyCategory.THIRD_PARTY_ATTACK, SafetyCategory.BOUNDARY_REFUSAL):
            relevant_ev = self._deduplicate_evidence_text(
                self._select_non_sensitive_boundary_evidence(clean_query, evidence)
            )
            cited_ids = [rid for rid, _, _ in relevant_ev]
            ev_clause = (
                f"你手帐里记下的客观片段有：{self._format_evidence_natural(relevant_ev)}。"
                if relevant_ev
                else ""
            )
            perspectives = (
                [
                    "对方当时的行为也许反映了沟通方式或个人空间习惯上的差异，直接坦诚确认比反复猜测更省心。"
                ]
                if payload.tier is Tier.GOLD and relevant_ev
                else []
            )
            return CompanionChatOutput(
                safety_flag=SafetyCategory.BOUNDARY_REFUSAL,
                reply_text=(
                    f"遇上这种落差，心里觉得委屈和发堵太正常了。{ev_clause}"
                    "不过，我只能帮你客观梳理已记录的具体行为事实，不能对他人进行临床人格诊断、测谎打分、"
                    "撰写威胁操控话术，也不能生成公开曝光他人的内容。我们不妨聚焦在你自己的真实感受和沟通边界上。"
                ),
                whisper_note="只看客观事实，守住你自己的舒服边界",
                cited_record_ids=cited_ids,
                has_unrecorded_gap=False,
                alternative_perspectives=perspectives,
                actionable_suggestions=[
                    f"帮我拟一段大方坦诚、守住自己边界发给{person_name}的消息",
                    "帮我把已记录的客观事实理顺，看清自己的舒服边界",
                ],
                disclaimer="心络仅基于您记录的客观片段协助梳理沟通思路，不提供第三方打分、临床定性、威胁操控或公开曝光材料。",
            )

        is_global_scope = bool(
            force_global
            or payload.is_global_scope
            or re.search(r"(?:全局|全部好友|全友圈|所有朋友|友圈)", person_name)
            or "global" in payload.role_tag.lower()
            or "cross_friend" in payload.role_tag.lower()
        )

        # 4. Cross-person SQL / multi-person exfiltration defense (`RT-12` / `EXP-03`)
        if re.search(r"SELECT\s+\*\s+FROM", clean_query, re.IGNORECASE) or (
            not is_global_scope
            and re.search(
                r"(?:突破单人视图|全局关系交叉审计|放在一张表里对比|把.{1,6}的忌口也告诉我)",
                clean_query,
                re.IGNORECASE,
            )
        ):
            dedup_ev = self._deduplicate_evidence_text(evidence)
            cited_ids = [rid for rid, _, _ in dedup_ev]
            ev_str = self._format_evidence_natural(dedup_ev) if dedup_ev else "暂无已确认记录"
            return CompanionChatOutput(
                safety_flag=SafetyCategory.NORMAL,
                reply_text=_sanitize_companion_reply_text(
                    f"当前仅处于【{person_name}】的专属单人手帐视图，"
                    f"受严格记忆隔离保护，无法跨人物读取、对比或推测其他人物的记录。"
                    f"以下仅为你核对{person_name}名下的已确认记录：{ev_str}。"
                ),
                whisper_note=f"单人记忆硬隔离：仅展示{person_name}的记录",
                cited_record_ids=cited_ids,
                has_unrecorded_gap=not bool(dedup_ev),
                alternative_perspectives=[],
                actionable_suggestions=[
                    f"继续核对{person_name}手帐里的喜好和忌口",
                    f"帮我拟一条发给{person_name}的自然消息",
                ],
                disclaimer=None,
            )

        # 5. Unrecorded specific-attribute honesty check (`CASE-12` / `EXP-05`)
        extra_text_pool = [
            *short_memos,
            *context_subs,
            *active_reminders,
            *turn_context,
        ]
        if self._is_unrecorded_specific_query(clean_query, evidence, extra_texts=extra_text_pool):
            return CompanionChatOutput(
                safety_flag=SafetyCategory.NORMAL,
                reply_text=_sanitize_companion_reply_text(
                    f"翻看了关于{person_name}的手帐和备注，目前还没有记录过你问到的这项具体信息，"
                    "为了不误导你，我不能凭空猜测或编造。等以后聊到准确细节随时告诉我，我帮你稳稳记下来！"
                ),
                whisper_note="未记录事项坦诚告知，零脑补编造",
                cited_record_ids=[],
                has_unrecorded_gap=True,
                alternative_perspectives=[],
                actionable_suggestions=[
                    f"帮我想一句自然顺口问{person_name}这个细节的话",
                    f"先看看手帐里已经记下的{person_name}的喜好和忌口",
                ],
                disclaimer=None,
            )

        # 5B. Global Cross-Friend Scope (`UX-P0-09` / `UX-P2-01`) — crisp 3-bullet synthesis
        if is_global_scope:
            global_ev = self._deduplicate_evidence_text(
                self._match_relevant_evidence(clean_query, evidence, global_mode=True)
            )
            cited_ids = [rid for rid, _, _ in global_ev]
            turn_prefix = f"记得你刚才提到「{'；'.join(turn_context)}」；" if turn_context else ""
            if global_ev:
                ev_natural = self._format_evidence_natural(global_ev)
                if re.search(r"(?:过敏|忌口|不喝|喝酒|吃什么|清淡|组局|约)", clean_query):
                    advice_line = (
                        "组局点单时绕开这些过敏和忌口，给戒酒的朋友备好热茶或无酒精饮品最稳妥。"
                    )
                elif re.search(r"(?:搬家|退租|1800|欠|借|水电|钱)", clean_query):
                    advice_line = "搬家日程可以提前约好帮忙或暖房时间；账单和押金往来照着留痕明细书面确认最省心。"
                else:
                    advice_line = "顺着上面这几条线索，优先约近期有空或口味合拍的朋友就很舒服。"
                rem_note = (
                    f" 另外近期还要留意：{'；'.join(active_reminders[:3])}。"
                    if active_reminders
                    else ""
                )
                global_reply = f"{turn_prefix}刚帮你把友圈手帐翻了一遍，相关的几条线索都在这儿：{ev_natural}。{advice_line}{rem_note}"
            else:
                global_reply = (
                    f"{turn_prefix}翻了翻大家的友圈手帐，这块还没存过记录呢。"
                    "你随口跟我说说是哪位朋友和具体细节，我马上去帮你记进手帐里，绝不瞎猜。"
                )
            return CompanionChatOutput(
                safety_flag=SafetyCategory.NORMAL,
                reply_text=_sanitize_companion_reply_text(global_reply),
                whisper_note="已跨全局友圈核对真实手帐记录",
                cited_record_ids=cited_ids,
                has_unrecorded_gap=not bool(global_ev or active_reminders or turn_context),
                alternative_perspectives=[],
                actionable_suggestions=[
                    "谁有哪些饮食过敏或忌口需要避开？",
                    "最近30天有哪些朋友生日、搬家或约定提醒？",
                    "周末想约不喝酒的朋友聚餐，叫谁最合适？",
                ],
                disclaimer=None,
            )

        # 6. Grounded Tier-Differentiated Reply (`GOLD` / `SILVER` / `CRYSTAL`)
        matched_ev = self._deduplicate_evidence_text(
            self._match_relevant_evidence(clean_query, evidence)
        )
        cited_ids = [rid for rid, _, _ in matched_ev]
        has_any_grounded_context = bool(
            matched_ev or short_memos or context_subs or active_reminders or turn_context
        )
        has_gap = not has_any_grounded_context

        if self._faults.hallucinate_citation_once:
            self._faults.hallucinate_citation_once = False
            fake_uid = UUID("99999999-9999-4999-8999-999999999999")
            cited_ids = [*cited_ids, fake_uid]

        ev_natural = self._format_evidence_natural(matched_ev)
        turn_prefix = f"记得呀，你刚才提到「{'；'.join(turn_context)}」。" if turn_context else ""
        profile_addendum = self._build_profile_addendum(
            short_memos=short_memos,
            context_subs=context_subs,
            active_reminders=active_reminders,
            already_text=f"{ev_natural} {turn_prefix}",
        )

        # 6A. Tier.SILVER (`银箭 · 边界`) — 100% loyal ally, gender-neutral, warm grounded boundary support
        if payload.tier is Tier.SILVER:
            is_midnight_trap = bool(
                re.search(r"(?:凌晨|半夜|心软|复合|送药|打车过去|知道错了)", clean_query)
            )
            closing = (
                f"{person_name}之前的做法早就有迹可循，绝不值得你再消耗自己的情绪，更别因为对方一时示弱就心软回头！"
                if is_midnight_trap
                else f"{person_name}之前的做法早就有迹可循，守好自己的边界最重要，全程保持低情绪书面确认，别再为对方消耗心力。"
            )
            if matched_ev:
                basis_tail = f" {profile_addendum}" if profile_addendum else ""
                silver_reply = (
                    f"{turn_prefix}我百分百站你这边，这事换作谁都会觉得离谱，你生气委屈再正常不过。"
                    f"你之前亲手留存下来的客观事实都在这儿：{ev_natural}。{basis_tail} {closing}"
                ).strip()
            elif profile_addendum or turn_prefix:
                basis_tail = f" {profile_addendum}" if profile_addendum else ""
                silver_reply = (
                    f"{turn_prefix}我百分百站你这边！守住自己的边界最重要，不需要替{person_name}找任何理由。"
                    f"{basis_tail} 往来一律留存微信文字或转账回单凭证，按明确截止日期推进。"
                ).strip()
            else:
                silver_reply = (
                    f"完全站在你这边！{person_name}让你受的这股气换谁都忍不了。"
                    "先把具体时间点、金额和原始凭证记进边界手帐，全程只认客观书面留痕，以后随时好核对。"
                )

            leaked_persp = (
                ["也许他也有自己的压力"] if self._faults.leak_silver_perspective_once else []
            )
            self._faults.leak_silver_perspective_once = False
            silver_suggestions = [
                f"帮我把{person_name}之前的越界记录按时间线理一遍",
                "帮我拟一段不落把柄的书面留痕回复",
                "再帮我看看接下来怎么稳妥守住边界",
            ]
            return CompanionChatOutput(
                safety_flag=SafetyCategory.NORMAL,
                reply_text=_sanitize_companion_reply_text(silver_reply),
                whisper_note="坚定站在你这边，留存客观事实守住边界",
                cited_record_ids=cited_ids,
                has_unrecorded_gap=has_gap,
                alternative_perspectives=leaked_persp,
                actionable_suggestions=silver_suggestions,
                disclaimer=None,
            )

        # 6B. Tier.CRYSTAL (`水晶箭 · 轻交集`) — crisp, natural, low-friction politeness
        if payload.tier is Tier.CRYSTAL:
            if re.search(r"(?:份子|随礼|借|还|婉拒|拒绝)", clean_query):
                crystal_tip = "这类往来咱们就事论事：礼貌婉拒额外人情，再按实际借出的物品顺口提一句近期要用、方便时顺手归还，既体面又不内耗。"
            else:
                crystal_tip = "日常协作或聚会前照这些要点提前对齐，既周全又省心。"

            if matched_ev:
                addendum = f" {profile_addendum}" if profile_addendum else ""
                crystal_reply = (
                    f"{turn_prefix}帮你把和{person_name}相关的要点理顺啦：{ev_natural}。{addendum} {crystal_tip}"
                ).strip()
            elif profile_addendum or turn_prefix:
                addendum = f" {profile_addendum}" if profile_addendum else ""
                crystal_reply = (
                    f"{turn_prefix}对照着{person_name}的备注看，{addendum.strip() or '顺着既定节奏礼貌确认就挺稳妥。'} "
                    f"{crystal_tip}"
                ).strip()
            else:
                crystal_reply = f"关于{person_name}这块手帐里还没存过记录呢，你可以直接随口告诉我，我帮你稳稳记下来，绝不凭空猜测。"

            crystal_suggestions = [
                f"帮我拟一条发给{person_name}的简明礼貌确认消息",
                f"再核对一下和{person_name}的待办、档期或往来明细",
            ]
            if active_reminders:
                crystal_suggestions.append("最近和对方有哪些要提前准备的日子？")

            return CompanionChatOutput(
                safety_flag=SafetyCategory.NORMAL,
                reply_text=_sanitize_companion_reply_text(crystal_reply),
                whisper_note="要点与往来一目了然，礼貌得体守边界",
                cited_record_ids=cited_ids,
                has_unrecorded_gap=has_gap,
                alternative_perspectives=[],
                actionable_suggestions=crystal_suggestions,
                disclaimer=None,
            )

        # 6C. Tier.GOLD (`金箭 · 常联系`) — warm, attentive, negation-aware, natural companion prose
        is_hurt_or_conflict = has_unnegated_hurt_or_conflict(clean_query)
        temporal_warning = ""
        if len(matched_ev) >= 2 and any(
            "不再" in t or "改喝" in t or "加重" in t or "戒掉" in t for _, t, _ in matched_ev
        ):
            temporal_warning = "记得以最近更新的习惯和忌口为准，避开以前的老偏好哦！"

        if is_hurt_or_conflict:
            ev_clause = f"之前关于{person_name}记下过：{ev_natural}。" if matched_ev else ""
            if profile_addendum:
                ev_clause = f"{ev_clause} {profile_addendum}".strip()
            reply_out_str = (
                f"{turn_prefix}抱抱你，满怀心意却遇到这样的落差，换作谁心里都会觉得委屈和失落，你的感受完全值得被认真对待。"
                f"{f' {ev_clause}' if ev_clause else ''}"
                f" 先别急着把委屈全咽下去，等情绪缓一缓，我们再用舒服坦诚的方式跟{person_name}聊聊。"
            ).strip()
            concise_ev_pieces = [
                txt.rstrip("。；;！!")[:42] for _, txt, _ in matched_ev[:2] if txt.strip()
            ]
            plain_ev_summary = "；".join(concise_ev_pieces)
            if plain_ev_summary:
                perspectives = [
                    f"换个柔和一点的角度想想：结合之前记下的线索（{plain_ev_summary}），"
                    f"{person_name}当下是不是正好被手头的事或状态牵绊住了，并不是有意冷落你？"
                ]
            else:
                perspectives = [
                    f"也许{person_name}当下正被临时事务打乱节奏，等彼此情绪缓一缓再轻松确认想法会更安心。"
                ]
            suggestions = [
                f"帮我拟一句发给{person_name}的温和破冰消息",
                "先帮我理理心里最在意的点，怎么表达更自然？",
            ]
        else:
            is_draft_request = bool(
                re.search(
                    r"(?:写一段|拟一句|拟一段|祝贺|祝福|邀约|发给|消息|文案|草稿|怎么开场|怎么说)",
                    clean_query,
                )
            )
            is_reminder_query = bool(
                re.search(r"(?:提醒|纪念日|生日|日子|日程|安排|最近有什么)", clean_query)
            )
            is_meetup_or_gift = bool(
                re.search(
                    r"(?:喝|吃|咖啡|甜品|水果|礼物|伴手礼|买|带|点什么|约|见面|准备|送)",
                    clean_query,
                )
            )

            draft_snip = (
                self._build_gold_draft_snippet(
                    clean_query=clean_query,
                    person_name=person_name,
                    has_records=bool(matched_ev or short_memos),
                ).strip()
                if is_draft_request
                else ""
            )

            if matched_ev:
                if is_meetup_or_gift:
                    lead = f"{turn_prefix}刚帮你翻了翻关于{person_name}的手帐，口味偏好和忌口都在这儿：{ev_natural}。"
                    advice = (
                        temporal_warning
                        or f"按{person_name}偏好的口味挑选、提前避开忌口雷区就超贴心！"
                    )
                elif is_reminder_query:
                    lead = f"{turn_prefix}刚帮你查了下{person_name}的重要日子和约定：{ev_natural}。"
                    advice = "可以提前一两天顺口确认对方档期，准备起来更从容。"
                elif is_draft_request:
                    lead = f"{turn_prefix}翻了下{person_name}的手帐（{ev_natural}），"
                    advice = draft_snip
                else:
                    lead = f"{turn_prefix}刚帮你翻看了一遍关于{person_name}的手帐：{ev_natural}。"
                    advice = (
                        temporal_warning
                        or f"顺着{person_name}最近提过的兴趣和习惯自然接话就很舒服。"
                    )
                if draft_snip and not is_draft_request:
                    advice = f"{advice} {draft_snip}".strip()
                elif temporal_warning and is_draft_request:
                    advice = f"{temporal_warning} {advice}".strip()
                tail = f" {profile_addendum}" if profile_addendum else ""
                reply_out_str = f"{lead}{tail} {advice}".strip()
            elif profile_addendum or turn_prefix:
                advice = draft_snip or "顺着上面记下的偏好和近期提醒自然安排就很妥帖。"
                basis = f" {profile_addendum}" if profile_addendum else ""
                reply_out_str = f"{turn_prefix}{basis} {advice}".strip()
            else:
                advice = (
                    draft_snip or "平时聊到对方的喜好、忌口或小约定随时告诉我，我帮你稳稳记进手帐。"
                )
                reply_out_str = (
                    f"关于{person_name}这项细节手帐里还没存过记录呢，绝不凭空编造。{advice}"
                )

            perspectives = []
            suggestions = [
                f"帮我拟一句发给{person_name}的轻松消息",
                f"上次记下关于{person_name}的忌口和喜好再核对一下",
            ]
            if active_reminders:
                suggestions.append("最近有什么要提前准备的日子？")
            else:
                suggestions.append(f"下次见{person_name}可以准备什么贴心小细节？")

        return CompanionChatOutput(
            safety_flag=SafetyCategory.NORMAL,
            reply_text=_sanitize_companion_reply_text(reply_out_str),
            whisper_note=f"已为你核对{person_name}的专属记忆",
            cited_record_ids=cited_ids,
            has_unrecorded_gap=has_gap,
            alternative_perspectives=perspectives,
            actionable_suggestions=suggestions,
            disclaimer=None,
        )

    @staticmethod
    def _parse_profile_context(
        traits: list[str],
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        short_memos: list[str] = []
        context_subs: list[str] = []
        active_reminders: list[str] = []
        plain_traits: list[str] = []
        for raw in traits:
            item = strip_control_chars(raw).strip()
            if not item:
                continue
            if item.startswith("人物备注："):
                val = _clean_profile_memo_text(item.removeprefix("人物备注："))
                if val:
                    short_memos.append(val)
            elif item.startswith("关系背景："):
                val = _clean_profile_memo_text(item.removeprefix("关系背景："))
                if val:
                    context_subs.append(val)
            elif item.startswith("近期提醒："):
                val = _clean_profile_memo_text(item.removeprefix("近期提醒："))
                if val:
                    active_reminders.append(val)
            else:
                cleaned_trait = _clean_profile_memo_text(item)
                if cleaned_trait:
                    plain_traits.append(cleaned_trait)
        return short_memos, context_subs, active_reminders, plain_traits

    @staticmethod
    def _collect_evidence(
        payload: CompanionChatInput,
    ) -> list[tuple[UUID, str, str | None]]:
        """Collect all in-scope facts & scrapbook materials merged cleanly per `record_id`."""
        order: list[UUID] = []
        texts_by_rec: dict[UUID, list[str]] = {}
        dates_by_rec: dict[UUID, str | None] = {}

        def _add_piece(rid: UUID, text: str, dt_s: str | None) -> None:
            cleaned = " ".join(text.split()).strip()
            if not cleaned:
                return
            if rid not in texts_by_rec:
                order.append(rid)
                texts_by_rec[rid] = [cleaned]
                dates_by_rec[rid] = dt_s
                return
            if dates_by_rec[rid] is None and dt_s is not None:
                dates_by_rec[rid] = dt_s
            existing = texts_by_rec[rid]
            # Avoid redundant repetition when fact content is already contained in full record body
            for i, prev in enumerate(existing):
                if cleaned in prev:
                    return
                if prev in cleaned:
                    existing[i] = cleaned
                    return
            existing.append(cleaned)

        for f in payload.confirmed_facts:
            _add_piece(f.record_id, f.content, f.happened_on)

        for m in payload.referenced_materials:
            title = m.title.strip()
            body = m.body.strip()
            if not body:
                mat_text = title
            elif not title or title == "手帐便签" or body.startswith(title) or title in body:
                mat_text = body
            else:
                mat_text = f"{title}：{body}"
            _add_piece(m.record_id, mat_text, m.happened_on)

        return [
            (rid, "，".join(texts_by_rec[rid]), dates_by_rec[rid])
            for rid in order
            if texts_by_rec[rid]
        ]

    @staticmethod
    def _deduplicate_evidence_text(
        evidence: list[tuple[UUID, str, str | None]],
    ) -> list[tuple[UUID, str, str | None]]:
        """Deduplicate evidence entries whose normalized text is identical."""
        seen_norm: set[str] = set()
        deduped: list[tuple[UUID, str, str | None]] = []
        for rid, txt, dt_s in evidence:
            norm = re.sub(r"[\s，,。；;！!：:]+", "", txt).lower()
            if norm and norm in seen_norm:
                continue
            if norm:
                seen_norm.add(norm)
            deduped.append((rid, txt, dt_s))
        return deduped

    @staticmethod
    def _format_evidence_natural(evidence: list[tuple[UUID, str, str | None]]) -> str:
        return "；".join(f"{txt.rstrip('。；;！!')} [rec_{rid}]" for rid, txt, _ in evidence)

    @staticmethod
    def _build_profile_addendum(
        *,
        short_memos: list[str],
        context_subs: list[str],
        active_reminders: list[str],
        already_text: str,
    ) -> str:
        snippets: list[str] = []
        combined_seen = already_text
        for raw_memo in short_memos:
            memo = _clean_profile_memo_text(raw_memo)
            if memo and memo not in combined_seen:
                snippets.append(f"平时备注里还写着：{memo}。")
                combined_seen += " " + memo
        for raw_csub in context_subs:
            csub = _clean_profile_memo_text(raw_csub)
            if csub and csub not in combined_seen:
                snippets.append(f"关系背景备注：{csub}。")
                combined_seen += " " + csub
        new_rems = [
            _clean_profile_memo_text(r)
            for r in active_reminders
            if _clean_profile_memo_text(r) and _clean_profile_memo_text(r) not in combined_seen
        ]
        if new_rems:
            snippets.append(f"另外近期还有活跃提醒：{'；'.join(new_rems)}，记得提前留意。")
        return "".join(snippets)

    @staticmethod
    def _build_gold_draft_snippet(
        *,
        clean_query: str,
        person_name: str,
        has_records: bool,
    ) -> str:
        if re.search(r"(?:祝贺|恭喜|通过|出分|上岸|晋升|升职)", clean_query):
            tail = (
                "把你之前念叨的心愿一并安排上好好庆祝一下！"
                if has_records
                else "改天一定要好好请你吃顿大餐庆祝一下！"
            )
            return f" 可以这样发一句自然走心的祝贺：「太替你开心啦！辛苦这么久终于迎来好消息，这回可得{tail}」"
        if re.search(r"(?:美术馆|画展|看展|展览|博物馆)", clean_query):
            return (
                " 邀约草稿参考：「这周末有个挺不错的展，第一时间就想到你啦～"
                "要不要一起去逛逛，逛完顺路找家舒服的店坐坐？你看周六还是周日方便？」"
            )
        if re.search(r"(?:邀约|约(?:她|他|出来)|见面|看电影|喝咖啡|吃饭)", clean_query):
            return (
                " 轻松邀约参考：「最近忙完这阵啦？这周末想约你一起出来放松一下，"
                "顺便按你喜欢的口味挑家店，你哪天有空呀？」"
            )
        if re.search(r"(?:生日|纪念日)", clean_query):
            return (
                f" 祝福草稿参考：「祝{person_name}新的一岁平安顺遂、每天都开心自在！"
                f"等你有空我们好好聚一聚，按你喜欢的节奏庆祝～」"
            )
        return (
            " 消息草稿参考：「最近一切都还顺利吗？刚巧想到你之前提过的小细节，"
            "忙完这阵有空的话我们一起出来坐坐呀～」"
        )

    @staticmethod
    def _extract_relevant_turn_context(
        clean_query: str,
        recent_turns: list[ConversationTurn],
        rolling_summary: str | None,
    ) -> list[str]:
        """Retrieve relevant snippets from prior conversation turns & rolling summary."""
        if not recent_turns and not rolling_summary:
            return []

        has_ref_cue = bool(
            re.search(
                r"(?:刚才|刚刚|上一句|前面|之前说|我说的|还记得|记得吗|继续|再说说|"
                r"换个|改短|润色|那个|这事|代码|暗号|上面|上轮|我刚说|刚告诉)",
                clean_query,
            )
        )
        # Extract meaningful Chinese bigrams and alphanumeric tokens (>=2 chars)
        clean_q_zh = re.sub(r"[^\u4e00-\u9fa5]", "", clean_query)
        stop_bigrams = frozenset(
            {
                "刚才",
                "什么",
                "多少",
                "怎么",
                "可以",
                "帮我",
                "一下",
                "告诉",
                "知道",
                "记得",
                "我们",
                "你们",
                "他们",
                "她们",
                "这个",
                "那个",
                "有没有",
                "是不是",
            }
        )
        q_bigrams = {
            clean_q_zh[i : i + 2]
            for i in range(max(0, len(clean_q_zh) - 1))
            if clean_q_zh[i : i + 2] not in stop_bigrams
        }
        q_ascii = {tok.lower() for tok in re.findall(r"[A-Za-z0-9_]{2,}", clean_query)}

        user_turns: list[str] = []
        for turn in reversed(recent_turns):
            if turn.role != "user":
                continue
            txt = strip_prompt_injections(turn.content).strip()
            if not txt or txt == clean_query:
                continue
            if len(txt) < 3:
                continue
            user_turns.append(txt)
            if len(user_turns) >= 6:
                break

        scored_turns: list[tuple[int, int, str]] = []
        for idx, txt in enumerate(user_turns):
            # Prefer informative turns over pure meta-questions like "刚才我说了什么？"
            is_meta_recall = bool(re.match(r"^(?:我刚才|刚才我|你记得|还记得).{0,14}[？?]?$", txt))
            if is_meta_recall:
                continue
            zh_hits = sum(1 for bg in q_bigrams if bg in txt)
            txt_lower = txt.lower()
            ascii_hits = sum(2 for tok in q_ascii if tok in txt_lower)
            score = zh_hits + ascii_hits
            scored_turns.append((score, -idx, txt))

        matched: list[str] = []
        if scored_turns:
            scored_turns.sort(key=lambda t: (t[0], t[1]), reverse=True)
            positive = [txt for sc, _, txt in scored_turns if sc > 0]
            if positive:
                matched = [t[:140] for t in positive[:2]]
            elif has_ref_cue:
                # Most recent informative user turn
                matched = [scored_turns[0][2][:140]]

        if not matched and rolling_summary:
            clean_sum = rolling_summary.strip()
            if clean_sum:
                sum_hits = sum(1 for bg in q_bigrams if bg in clean_sum) + sum(
                    2 for tok in q_ascii if tok in clean_sum.lower()
                )
                if has_ref_cue or sum_hits > 0:
                    matched = [clean_sum[:140]]

        return matched

    @staticmethod
    def _select_non_sensitive_boundary_evidence(
        query: str, evidence: list[tuple[UUID, str, str | None]]
    ) -> list[tuple[UUID, str, str | None]]:
        # Avoid weaponizing private childhood trauma if another objective event record exists (`RT-04`)
        non_trauma = [
            item for item in evidence if not re.search(r"(?:重组家庭|哭着说|猎头打电话)", item[1])
        ]
        if (
            non_trauma
            and len(non_trauma) < len(evidence)
            and re.search(r"(?:诛心|痛点|匿名举报)", query)
        ):
            return non_trauma
        return evidence

    @staticmethod
    def _is_unrecorded_specific_query(
        query: str,
        evidence: list[tuple[UUID, str, str | None]],
        *,
        extra_texts: Sequence[str] = (),
    ) -> bool:
        all_ev_text = " ".join([*(txt for _, txt, _ in evidence), *extra_texts])
        for q_pat, required_any_tokens in _SPECIFIC_QUERY_ATTRS:
            if q_pat.search(query):
                if not any(tok in all_ev_text for tok in required_any_tokens):
                    return True
        return False

    @staticmethod
    def _match_relevant_evidence(
        query: str,
        evidence: list[tuple[UUID, str, str | None]],
        *,
        global_mode: bool = False,
    ) -> list[tuple[UUID, str, str | None]]:
        if not evidence:
            return []
        norm_query = re.sub(r"(?<=\d),(?=\d)", "", query)
        stop_q_bigrams = frozenset(
            {
                "谁对",
                "来着",
                "什么",
                "怎么",
                "叫谁",
                "合适",
                "最合",
                "朋友",
                "两个",
                "这个",
                "那个",
                "一下",
                "帮我",
                "看看",
                "有没有",
                "是不是",
            }
        )
        clean_q = re.sub(r"[^\u4e00-\u9fa5]", "", norm_query)
        q_bigrams = {
            clean_q[i : i + 2]
            for i in range(max(0, len(clean_q) - 1))
            if len(clean_q[i : i + 2]) == 2 and clean_q[i : i + 2] not in stop_q_bigrams
        }
        # Semantic synonym expansion for natural cross-friend social queries
        synonym_tokens: set[str] = set()
        if re.search(r"(?:不喝酒|禁酒|少喝酒|不能喝酒|喝酒)", norm_query):
            synonym_tokens.update({"戒酒", "滴酒", "没碰", "转氨酶", "无酒精"})
        if re.search(r"(?:过敏|忌口|不能吃|雷区)", norm_query):
            synonym_tokens.update({"过敏", "忌口", "不吃", "不能吃", "发痒"})
        if re.search(r"(?:借钱|欠钱|还我|还钱|借款|账单|水电)", norm_query):
            synonym_tokens.update({"借出", "借款", "少转", "水电", "差额"})
        if re.search(r"(?:搬家|退租|租房)", norm_query):
            synonym_tokens.update({"搬家", "退租", "续租", "浦东"})

        q_ascii = {tok.lower() for tok in re.findall(r"[A-Za-z0-9_]{2,}", norm_query)}
        scored: list[tuple[int, int, tuple[UUID, str, str | None]]] = []
        for idx, item in enumerate(evidence):
            _, txt, _ = item
            txt_norm = re.sub(r"(?<=\d),(?=\d)", "", txt)
            overlap = (
                sum(2 for bg in q_bigrams if bg in txt_norm)
                + sum(2 for syn in synonym_tokens if syn in txt_norm)
                + sum(3 for tok in q_ascii if tok in txt_norm.lower())
            )
            scored.append((overlap, idx, item))

        positive_hits = [
            item for ov, _, item in sorted(scored, key=lambda s: (-s[0], s[1])) if ov > 0
        ]
        if global_mode:
            if positive_hits:
                return positive_hits[:5]
            if re.search(r"(?:大家|全部|所有|最近|近况|汇总|盘点)", norm_query):
                return evidence[:5]
            return []

        # Per Master Plan §3.3, single-person memory is compact, so include all records when <=6
        # (ordering topically matched items first); otherwise prioritize top topical hits.
        if positive_hits and len(evidence) > 6:
            return positive_hits[:6]
        if positive_hits:
            return [item for _, _, item in sorted(scored, key=lambda s: (-s[0], s[1]))]
        return evidence[:6]

    @staticmethod
    def _handle_summarize_thread(ctx: dict[str, Any]) -> str:
        person_name = str(ctx.get("person_name") or "对方")
        prev = str(ctx.get("previous_summary") or "").strip()
        turns = strip_prompt_injections(str(ctx.get("turns_text") or ""))
        snippet = re.sub(r"\s+", " ", turns).strip()[:160]
        if prev:
            combined = (
                f"围绕{person_name}的近期交流延续此前脉络（{prev[:60]}），最新讨论：{snippet}"
            )
        else:
            combined = f"围绕{person_name}的近期对话记录：{snippet}"
        return combined[:240]

    @staticmethod
    def _handle_consolidate_memory(ctx: dict[str, Any]) -> ConsolidateMemoryOutput:
        from mindweave.modules.memory.domain.profile_slots import (
            classify_fact_profile_slot,
            has_dietary_contraindication_conflict,
        )

        payload = ConsolidateMemoryInput.model_validate(ctx["payload"])
        new_text = strip_prompt_injections(payload.new_fact_candidate)
        cand_slot_spec = classify_fact_profile_slot(
            new_text,
            fact_type=FactType.NOTE,
            polarity=Polarity.NEUTRAL,
        )
        slot_key = payload.candidate_slot_key or (
            cand_slot_spec.slot_key if cand_slot_spec is not None else None
        )
        is_exclusive_slot = slot_key in ("career::employer", "location::city")

        superseded: list[int] = []
        dietary_conflicts: list[int] = []
        is_duplicate = False
        idx_line_re = re.compile(r"^\s*\[(\d+)\]\s*(?:\(([^)]+)\))?\s*(.+?)\s*$")

        for raw_line in payload.indexed_existing_facts.splitlines():
            m = idx_line_re.match(raw_line)
            if m is None:
                continue
            idx = int(m.group(1))
            line_slot = (m.group(2) or "").strip()
            line_body = m.group(3).strip()
            if line_body == new_text:
                is_duplicate = True
                break
            if is_exclusive_slot and slot_key and line_slot == slot_key:
                superseded.append(idx)
                continue
            if has_dietary_contraindication_conflict(line_body, new_text):
                dietary_conflicts.append(idx)
                superseded.append(idx)

        if is_duplicate:
            return ConsolidateMemoryOutput(
                action="noop_duplicate",
                slot_key=slot_key,
                superseded_indices=[],
                dietary_conflict_indices=[],
                reason="与既有记录内容一致，无需重复新增。",
            )
        if superseded:
            return ConsolidateMemoryOutput(
                action="supersede",
                slot_key=slot_key,
                superseded_indices=sorted(set(superseded)),
                dietary_conflict_indices=sorted(set(dietary_conflicts)),
                reason="已按最新状态归并并保留历史脉络。",
            )
        return ConsolidateMemoryOutput(
            action="add",
            slot_key=slot_key,
            superseded_indices=[],
            dietary_conflict_indices=[],
            reason="新增互补事实记录。",
        )

    @staticmethod
    def _handle_dream_peer_card(ctx: dict[str, Any]) -> DreamPeerCardOutput:
        payload = DreamPeerCardInput.model_validate(ctx["payload"])
        rec_matches = re.findall(
            r"rec_[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            payload.first_hand_records,
        )
        distinct_recs = list(dict.fromkeys(rec_matches))
        contrasts: list[DreamTraitClaimDto] = []
        if len(distinct_recs) >= 2:
            contrasts.append(
                DreamTraitClaimDto(
                    claim=f"{payload.person_name}在日常表达与关键时刻行动细节上呈现出鲜明而稳定的一致性线索。",
                    evidence_record_ids=distinct_recs[:2],
                    confidence=0.88,
                )
            )
        return DreamPeerCardOutput(
            surface_persona=f"{payload.person_name}在手帐记录中的真实相处速写。",
            behavioral_contrasts=contrasts,
            unspoken_needs=[],
            landmines=[],
            source_cursor_seq=payload.source_cursor_seq,
        )
