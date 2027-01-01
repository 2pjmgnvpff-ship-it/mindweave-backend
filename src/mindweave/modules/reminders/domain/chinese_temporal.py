"""Colloquial Chinese temporal & CNY amount NLP (`cn2an` + `lunar_python` + clean-room `JioNLP`).

Pure domain module (zero FastAPI, SQLAlchemy, HTTP, or vendor SDK dependencies):
- `parse_colloquial_cny_amount`: converts colloquial Chinese amounts (`"一千八百五" -> Decimal("1850.00")`,
  `"[转账] ¥1,850.00" -> Decimal("1850.00")`, `"三百二十五块五毛" -> Decimal("325.50")`).
- `resolve_chinese_colloquial_time`: resolves all 24 solar terms across current & next year via
  `lunar_python.Lunar.fromDate(...).getJieQiTable()` (checking both Chinese keys `"冬至"` and
  cross-year Pinyin keys `"DONG_ZHI"`), plus clean-room `Apache-2.0` `JioNLP` relative weekday,
  relative day, and month-boundary expressions (`"冬至前一天晚八点"`, `"下周三晚八点"`,
  `"这周五下午三点半"`, `"明早九点"`, `"月底"`).
"""

from __future__ import annotations

import calendar
import re
import warnings
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

import cn2an
from lunar_python import Lunar

_SOLAR_TERMS_ZH_TO_PINYIN: dict[str, str] = {
    "立春": "LI_CHUN",
    "雨水": "YU_SHUI",
    "惊蛰": "JING_ZHE",
    "春分": "CHUN_FEN",
    "清明": "QING_MING",
    "谷雨": "GU_YU",
    "立夏": "LI_XIA",
    "小满": "XIAO_MAN",
    "芒种": "MANG_ZHONG",
    "夏至": "XIA_ZHI",
    "小暑": "XIAO_SHU",
    "大暑": "DA_SHU",
    "立秋": "LI_QIU",
    "处暑": "CHU_SHU",
    "白露": "BAI_LU",
    "秋分": "QIU_FEN",
    "寒露": "HAN_LU",
    "霜降": "SHUANG_JIANG",
    "立冬": "LI_DONG",
    "小雪": "XIAO_XUE",
    "大雪": "DA_XUE",
    "冬至": "DONG_ZHI",
    "小寒": "XIAO_HAN",
    "大寒": "DA_HAN",
}

_SOLAR_TERM_NAMES_ALT = "|".join(sorted(_SOLAR_TERMS_ZH_TO_PINYIN.keys(), key=len, reverse=True))
_SOLAR_TERM_RE = re.compile(
    rf"(?P<term>{_SOLAR_TERM_NAMES_ALT})"
    r"(?:(?P<dir>前|后)(?P<offset>\d+|[一二两三四五六七八九十]+)[天日]"
    r"|(?P<eve>前夕|前夜)|(?P<same>当天|当日))?"
)

_WEEKDAY_INDEX: dict[str, int] = {
    "一": 0,
    "二": 1,
    "三": 2,
    "四": 3,
    "五": 4,
    "六": 5,
    "日": 6,
    "天": 6,
    "末": 5,
}

_REL_WEEKDAY_RE = re.compile(
    r"(?P<prefix>下下周|下下星期|下下礼拜|下周|下星期|下礼拜|这周|本周|本星期|这星期|这礼拜|周|星期|礼拜)"
    r"(?P<wd>[一二三四五六日天末])"
)
_EXPLICIT_YMD_RE = re.compile(
    r"(?P<y>20\d{2})\s*[-/.年]\s*(?P<m>1[0-2]|0?[1-9])\s*[-/.月]\s*(?P<d>[12]\d|3[01]|0?[1-9])\s*[日号]?"
)
_EXPLICIT_MD_RE = re.compile(
    r"(?<!\d)(?P<m>1[0-2]|0?[1-9])\s*月\s*(?P<d>[12]\d|3[01]|0?[1-9])\s*[日号]"
)
_DAYS_AFTER_RE = re.compile(r"(?P<num>\d+|[一二两三四五六七八九十]+)\s*天(?:之?后|以?后)")

_CLOCK_SPOKEN_RE = re.compile(
    r"(?P<period>凌晨|早上|早晨|今早|明早|上午|中午|午间|下午|午后|傍晚|晚上|今晚|明晚|夜里|半夜|深夜|早|晚)?"
    r"\s*(?P<hour>\d{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*(?:点钟?|时)"
    r"(?:\s*(?P<half>半)|\s*(?P<quarter>[一三13])\s*刻"
    r"|\s*(?P<minute>\d{1,2}|[零〇一二三四五六七八九十]{1,3})\s*分?)?"
)
_CLOCK_COLON_RE = re.compile(
    r"(?P<period>凌晨|早上|早晨|今早|明早|上午|中午|午间|下午|午后|傍晚|晚上|今晚|明晚|夜里|半夜|深夜|早|晚)?"
    r"\s*(?<!\d)(?P<hour>[01]?\d|2[0-3]):(?P<minute>[0-5]\d)(?!\d)"
)

_PURE_CN_NUMERIC_RE = re.compile(
    r"^[¥￥\s零〇一二两三四五六七八九十百千万亿点块元圆毛角分半\d,.]+$"
)
_PREFIX_MONEY_RE = re.compile(
    r"(?:(?:[¥￥]|RMB|CNY|人民币)|"
    r"(?:转账|红包|收款|付款|借(?:了|给|出|入)?|欠(?:了|我|他|她|款)?|还(?:了|款|我)?|"
    r"收(?:到|了)?|付(?:了)?|押金|房租|定金|垫付|报销|少转|差额)(?:[^\d¥￥\n]{0,6}))"
    r"\s*[¥￥]?\s*(?P<whole>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<frac>\d{1,2}))?"
    r"(?:\s*[块元圆](?:\s*(?P<jiao>\d)\s*[毛角](?:\s*(?P<fen>\d)\s*分)?|\s*(?P<half>半))?)?",
    re.IGNORECASE,
)
_SUFFIX_MONEY_RE = re.compile(
    r"(?<![0-9.-])(?P<whole>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<frac>\d{1,2}))?\s*"
    r"(?:块钱|[块元圆])(?![/月年天时])"
    r"(?:\s*(?P<jiao>\d)\s*[毛角](?:\s*(?P<fen>\d)\s*分)?|\s*(?P<half>半))?"
)


def _safe_cn2an_transform(text: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return str(cn2an.transform(text, "cn2an"))


def _cn_int(token: str) -> int:
    s = token.strip()
    if not s:
        return 0
    if s == "两":
        return 2
    if s.isdigit():
        return int(s)
    transformed = _safe_cn2an_transform(s.replace("两", "二")).strip()
    digits = re.search(r"\d+", transformed)
    return int(digits.group(0)) if digits else 0


def _build_decimal_from_match(m: re.Match[str]) -> Decimal | None:
    whole_raw = (m.group("whole") or "").replace(",", "").strip()
    if not whole_raw:
        return None
    frac_raw = m.groupdict().get("frac")
    val_str = f"{whole_raw}.{frac_raw}" if frac_raw else whole_raw
    try:
        amount = Decimal(val_str)
    except InvalidOperation:
        return None
    jiao = m.groupdict().get("jiao")
    fen = m.groupdict().get("fen")
    half = m.groupdict().get("half")
    if jiao:
        amount += Decimal(int(jiao)) * Decimal("0.10")
    if fen:
        amount += Decimal(int(fen)) * Decimal("0.01")
    if half:
        amount += Decimal("0.50")
    if amount <= Decimal("0"):
        return None
    return amount.quantize(Decimal("0.01"))


def parse_colloquial_cny_amount(text: str) -> Decimal | None:
    """Parse colloquial or formatted Chinese CNY amount into a 2-decimal `Decimal`.

    Examples:
    - `"一千八百五"` -> `Decimal("1850.00")`
    - `"欠了一千八百五"` -> `Decimal("1850.00")`
    - `"[转账] ¥1,850.00"` -> `Decimal("1850.00")`
    - `"三百二十五块五毛"` -> `Decimal("325.50")`
    - `"冬至前一天晚八点带球筒"` -> `None`
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    normalized = _safe_cn2an_transform(cleaned).strip()

    # 1. Contextual currency symbol / monetary verb / CNY unit match
    for pattern in (_PREFIX_MONEY_RE, _SUFFIX_MONEY_RE):
        match = pattern.search(normalized)
        if match is not None:
            parsed = _build_decimal_from_match(match)
            if parsed is not None:
                return parsed

    # 2. Standalone colloquial number string (e.g. `"一千八百五"`, `"2500"`)
    if _PURE_CN_NUMERIC_RE.match(cleaned):
        bare = normalized.lstrip("¥￥").replace(",", "").strip()
        if re.fullmatch(r"\d+(?:\.\d{1,2})?", bare):
            try:
                val = Decimal(bare).quantize(Decimal("0.01"))
                return val if val > Decimal("0") else None
            except InvalidOperation:
                return None

    return None


def _parse_time_of_day(text: str) -> time:
    m = _CLOCK_SPOKEN_RE.search(text)
    period = ""
    hour = 9
    minute = 0

    if m is not None:
        period = (m.group("period") or "").strip()
        hour = _cn_int(m.group("hour"))
        if m.group("half"):
            minute = 30
        elif m.group("quarter"):
            q = _cn_int(m.group("quarter"))
            minute = 45 if q == 3 else 15
        elif m.group("minute"):
            minute = _cn_int(m.group("minute"))
    else:
        mc = _CLOCK_COLON_RE.search(text)
        if mc is not None:
            period = (mc.group("period") or "").strip()
            hour = int(mc.group("hour"))
            minute = int(mc.group("minute"))
        else:
            if any(tok in text for tok in ("今晚", "明晚", "晚上", "傍晚", "夜里")):
                return time(20, 0)
            if "下午" in text or "午后" in text:
                return time(15, 0)
            if "中午" in text:
                return time(12, 0)
            return time(9, 0)

    is_pm = period in ("下午", "午后", "傍晚", "晚上", "今晚", "明晚", "晚", "夜里", "半夜", "深夜")
    if is_pm and 1 <= hour <= 11:
        hour += 12
    elif period in ("中午", "午间") and 1 <= hour <= 3:
        hour += 12
    elif period in ("凌晨", "半夜", "深夜") and hour == 12:
        hour = 0

    hour = min(23, max(0, hour))
    minute = min(59, max(0, minute))
    return time(hour, minute)


def _collect_solar_term_dates(term_zh: str, ref_date: date) -> list[date]:
    pinyin_key = _SOLAR_TERMS_ZH_TO_PINYIN[term_zh]
    found: set[date] = set()
    probe_dates = (
        datetime(ref_date.year, ref_date.month, ref_date.day),
        datetime(ref_date.year, 6, 15),
        datetime(ref_date.year + 1, 6, 15),
    )
    for probe_dt in probe_dates:
        table = Lunar.fromDate(probe_dt).getJieQiTable()
        for key in (term_zh, pinyin_key):
            solar = table.get(key)
            if solar is not None:
                found.add(date(int(solar.getYear()), int(solar.getMonth()), int(solar.getDay())))
    return sorted(found)


def _resolve_date_anchor(
    text: str,
    *,
    ref_naive: datetime,
    resolved_clock: time,
) -> date | None:
    ref_date = ref_naive.date()

    # 1. 24 Solar Terms (`二十四节气`, e.g. `"冬至前一天"`, `"清明后两天"`, `"冬至"`)
    m_term = _SOLAR_TERM_RE.search(text)
    if m_term is not None:
        term_zh = m_term.group("term")
        offset_days = 0
        if m_term.group("eve"):
            offset_days = -1
        elif m_term.group("dir") and m_term.group("offset"):
            delta = _cn_int(m_term.group("offset"))
            offset_days = -delta if m_term.group("dir") == "前" else delta

        for term_date in _collect_solar_term_dates(term_zh, ref_date):
            cand_date = term_date + timedelta(days=offset_days)
            if datetime.combine(cand_date, resolved_clock) >= ref_naive:
                return cand_date

    # 2. Explicit `YYYY-MM-DD` / `YYYY年M月D日`
    m_ymd = _EXPLICIT_YMD_RE.search(text)
    if m_ymd is not None:
        try:
            return date(int(m_ymd.group("y")), int(m_ymd.group("m")), int(m_ymd.group("d")))
        except ValueError:
            return None

    # 3. Explicit `M月D日/号` (supports Chinese month/day after cn2an normalization on a copy)
    norm_md_text = _safe_cn2an_transform(text)
    m_md = _EXPLICIT_MD_RE.search(norm_md_text)
    if m_md is not None:
        month_val = int(m_md.group("m"))
        day_val = int(m_md.group("d"))
        for yr in (ref_date.year, ref_date.year + 1):
            try:
                cand = date(yr, month_val, day_val)
            except ValueError:
                continue
            if datetime.combine(cand, resolved_clock) >= ref_naive:
                return cand

    # 4. Relative Weekdays (`下周三`, `这周五`, `下下周六`, `周末`)
    m_wd = _REL_WEEKDAY_RE.search(text)
    if m_wd is not None:
        prefix = m_wd.group("prefix")
        target_wd = _WEEKDAY_INDEX[m_wd.group("wd")]
        monday_this_week = ref_date - timedelta(days=ref_date.weekday())
        if prefix.startswith("下下"):
            return monday_this_week + timedelta(days=14 + target_wd)
        if prefix.startswith("下"):
            return monday_this_week + timedelta(days=7 + target_wd)
        cand = monday_this_week + timedelta(days=target_wd)
        if prefix in ("周", "星期", "礼拜") and datetime.combine(cand, resolved_clock) < ref_naive:
            cand += timedelta(days=7)
        return cand

    # 5. Relative Days (`今天/今晚`, `明天/明早/明晚`, `后天`, `大后天`, `N天后`)
    if "大后天" in text:
        return ref_date + timedelta(days=3)
    if "后天" in text:
        return ref_date + timedelta(days=2)
    if any(tok in text for tok in ("明天", "明日", "明早", "明晨", "明晚")):
        return ref_date + timedelta(days=1)
    if any(tok in text for tok in ("今天", "今日", "今早", "今晨", "今晚")):
        return ref_date

    m_after = _DAYS_AFTER_RE.search(text)
    if m_after is not None:
        n_days = _cn_int(m_after.group("num"))
        if n_days > 0:
            return ref_date + timedelta(days=n_days)

    # 6. Month-Boundary Expressions (`下个月底/下月底`, `月底/本月底/这个月底`, `下月初`)
    next_year = ref_date.year + (1 if ref_date.month == 12 else 0)
    next_month = 1 if ref_date.month == 12 else ref_date.month + 1
    if "下个月底" in text or "下月底" in text:
        last_day = calendar.monthrange(next_year, next_month)[1]
        return date(next_year, next_month, last_day)
    if "月底" in text:
        last_day = calendar.monthrange(ref_date.year, ref_date.month)[1]
        return date(ref_date.year, ref_date.month, last_day)
    if "下个月初" in text or "下月初" in text:
        return date(next_year, next_month, 1)
    if "下个月中" in text or "下月中" in text:
        return date(next_year, next_month, 15)

    return None


_SPOKEN_TEMPORAL_CORRECTION_RE = re.compile(
    r"(?:哦不对|噢不对|啊不对|不对不对|说错了|记错了|更正一下|更正为|改到了?|改成了?|其实是|应该是|不对|不是)"
)
_BARE_WEEKDAY_HEAD_RE = re.compile(
    r"(?<!下)(?<!这)(?<!本)(?P<unit>周|星期|礼拜)(?P<wd>[一二三四五六日天末])"
)
_BARE_DAY_OF_MONTH_RE = re.compile(
    r"(?<!月)(?<!\d)\s*(?P<day>[12]\d|3[01]|0?[1-9]|[一二三四五六七八九十]{1,3})\s*[日号]"
)


def _has_explicit_time_cue(text: str) -> bool:
    if _CLOCK_SPOKEN_RE.search(text) is not None or _CLOCK_COLON_RE.search(text) is not None:
        return True
    return any(
        tok in text
        for tok in (
            "凌晨",
            "早上",
            "早晨",
            "今早",
            "明早",
            "上午",
            "中午",
            "午间",
            "下午",
            "午后",
            "傍晚",
            "晚上",
            "今晚",
            "明晚",
            "夜里",
            "半夜",
            "深夜",
        )
    )


def _enrich_post_correction_clause(pre_clause: str, post_clause: str) -> str:
    """Inherit week qualifier (`下周`/`下下周`) or month (`M月`) when speaker only corrects the day."""
    enriched = post_clause
    if (
        _REL_WEEKDAY_RE.search(post_clause) is not None
        and not re.search(r"(?:下下|下|这|本)(?:周|星期|礼拜)[一二三四五六日天末]", post_clause)
        and _BARE_WEEKDAY_HEAD_RE.search(post_clause) is not None
    ):
        pre_wds = list(_REL_WEEKDAY_RE.finditer(pre_clause))
        if pre_wds:
            last_prefix = pre_wds[-1].group("prefix")
            week_mod = (
                "下下"
                if last_prefix.startswith("下下")
                else ("下" if last_prefix.startswith("下") else "")
            )
            if week_mod:
                enriched = _BARE_WEEKDAY_HEAD_RE.sub(
                    lambda m: f"{week_mod}{m.group('unit')}{m.group('wd')}",
                    enriched,
                    count=1,
                )

    norm_pre = _safe_cn2an_transform(pre_clause)
    norm_post = _safe_cn2an_transform(enriched)
    if _EXPLICIT_MD_RE.search(norm_post) is None:
        pre_mds = list(_EXPLICIT_MD_RE.finditer(norm_pre))
        m_bare_day = _BARE_DAY_OF_MONTH_RE.search(enriched)
        if pre_mds and m_bare_day is not None:
            inherited_month = pre_mds[-1].group("m")
            enriched = (
                enriched[: m_bare_day.start()]
                + f"{inherited_month}月{m_bare_day.group(0).lstrip()}"
                + enriched[m_bare_day.end() :]
            )
    return enriched


def resolve_chinese_colloquial_time(
    text: str,
    *,
    reference_now: datetime,
) -> datetime | None:
    """Resolve a Chinese colloquial temporal expression relative to `reference_now`.

    Detects spoken self-correction markers (`哦不对`, `不对`, `不是`, `改到`, `改成`, `说错了`,
    `其实是`, `应该是`, `更正一下`) and resolves from the corrected clause after the last
    temporal correction marker first.
    Returns `None` when no concrete temporal anchor exists (e.g. `"改天请你吃饭哈"`, `"下次一定聚"`).
    Preserves `reference_now.tzinfo` on the returned `datetime`.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    ref_naive = reference_now.replace(tzinfo=None)
    full_clock = _parse_time_of_day(cleaned)

    correction_matches = list(_SPOKEN_TEMPORAL_CORRECTION_RE.finditer(cleaned))
    for corr_m in reversed(correction_matches):
        pre_clause = cleaned[: corr_m.start()]
        raw_post = cleaned[corr_m.end() :].strip(" ，,、：:；;")
        if not raw_post:
            continue
        # Bound post-clause before any trailing non-temporal Correction marker we already tried
        enriched_post = _enrich_post_correction_clause(pre_clause, raw_post)
        cand_clock = (
            _parse_time_of_day(enriched_post)
            if _has_explicit_time_cue(enriched_post)
            else full_clock
        )
        cand_date = _resolve_date_anchor(
            enriched_post,
            ref_naive=ref_naive,
            resolved_clock=cand_clock,
        )
        if cand_date is not None:
            combined = datetime.combine(cand_date, cand_clock)
            if reference_now.tzinfo is not None:
                return combined.replace(tzinfo=reference_now.tzinfo)
            return combined

    anchor_date = _resolve_date_anchor(
        cleaned,
        ref_naive=ref_naive,
        resolved_clock=full_clock,
    )
    if anchor_date is None:
        return None

    combined = datetime.combine(anchor_date, full_clock)
    if reference_now.tzinfo is not None:
        return combined.replace(tzinfo=reference_now.tzinfo)
    return combined
