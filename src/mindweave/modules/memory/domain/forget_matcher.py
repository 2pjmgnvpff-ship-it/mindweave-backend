"""Pure domain precision provenance scrub matcher (zero IO, zero ORM imports).

Prevents single-token, short-ASCII, date-only BM25 fallback, or JSON-key collateral
tombstoning during True Cryptographic Forget (`POST /v1/companion/forget`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

_PURE_NUMERIC_OR_DATE_RE = re.compile(r"^[\d\-/:._年月日号时分秒]+$")
_ASCII_TOKEN_RE = re.compile(r"^[a-z0-9_-]+$", re.IGNORECASE)

_ENGLISH_STOP_WORDS: frozenset[str] = frozenset(
    {
        "about",
        "after",
        "again",
        "also",
        "been",
        "before",
        "being",
        "between",
        "both",
        "could",
        "does",
        "doing",
        "done",
        "down",
        "during",
        "each",
        "even",
        "from",
        "have",
        "having",
        "here",
        "into",
        "just",
        "like",
        "made",
        "make",
        "many",
        "more",
        "most",
        "much",
        "must",
        "need",
        "only",
        "other",
        "over",
        "same",
        "should",
        "some",
        "such",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "under",
        "very",
        "want",
        "well",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "will",
        "with",
        "would",
        "your",
    }
)

_GENERIC_SCRUB_STOP_TERMS: frozenset[str] = frozenset(
    {
        "我们",
        "他们",
        "她们",
        "你们",
        "自己",
        "对方",
        "别人",
        "人家",
        "彼此",
        "大家",
        "好友",
        "朋友",
        "圈子",
        "小圈子",
        "小分队",
        "今天",
        "明天",
        "昨天",
        "前天",
        "后天",
        "今年",
        "明年",
        "去年",
        "上周",
        "下周",
        "本周",
        "这周",
        "上个月",
        "下个月",
        "这个月",
        "周末",
        "周一",
        "周二",
        "周三",
        "周四",
        "周五",
        "周六",
        "周日",
        "星期",
        "春天",
        "夏天",
        "秋天",
        "冬天",
        "三月",
        "早上",
        "上午",
        "中午",
        "下午",
        "晚上",
        "夜里",
        "平时",
        "经常",
        "往往",
        "偶尔",
        "最近",
        "近期",
        "目前",
        "现在",
        "当时",
        "以前",
        "以后",
        "之前",
        "之后",
        "后来",
        "刚才",
        "马上",
        "立刻",
        "每次",
        "总是",
        "一直",
        "已经",
        "正在",
        "打算",
        "准备",
        "筹备",
        "一起",
        "一共",
        "一样",
        "一般",
        "一定",
        "一点",
        "一下",
        "一些",
        "一会儿",
        "有时候",
        "无所谓",
        "差不多",
        "越来越",
        "不知道",
        "不一定",
        "是不是",
        "有没有",
        "好不好",
        "行不行",
        "为什么",
        "怎么样",
        "没关系",
        "关系",
        "不是",
        "没有",
        "还是",
        "就是",
        "但是",
        "不过",
        "可是",
        "只是",
        "因为",
        "所以",
        "因此",
        "由于",
        "于是",
        "虽然",
        "而且",
        "并且",
        "或者",
        "如果",
        "要是",
        "假如",
        "既然",
        "无论",
        "不管",
        "即使",
        "哪怕",
        "只要",
        "只有",
        "除非",
        "否则",
        "不然",
        "然后",
        "其实",
        "果然",
        "居然",
        "竟然",
        "到底",
        "究竟",
        "简直",
        "几乎",
        "大概",
        "也许",
        "可能",
        "肯定",
        "必须",
        "应该",
        "需要",
        "希望",
        "愿意",
        "能够",
        "觉得",
        "知道",
        "认为",
        "发现",
        "看到",
        "听到",
        "想到",
        "记得",
        "忘记",
        "可以",
        "不能",
        "不要",
        "不会",
        "不想",
        "不用",
        "不必",
        "有空",
        "没空",
        "就来",
        "过来",
        "过去",
        "出来",
        "进去",
        "回来",
        "起来",
        "下来",
        "千万",
        "别点",
        "别催",
        "外传",
        "注意",
        "避开",
        "非常",
        "特别",
        "相当",
        "比较",
        "更加",
        "稍微",
        "十分",
        "严重",
        "轻微",
        "喜欢",
        "讨厌",
        "什么",
        "怎么",
        "怎样",
        "多少",
        "几个",
        "这个",
        "那个",
        "这些",
        "那些",
        "这里",
        "那里",
        "这边",
        "那边",
        "这样",
        "那样",
        "这么",
        "那么",
        "时候",
        "地方",
        "现场",
        "事情",
        "这事",
        "问题",
        "状态",
        "结果",
        "安排",
        "聚餐",
        "甜品",
        "私下",
    }
)


def _extract_json_string_values(obj: object) -> str:
    """Recursively collect only string *values* from decoded JSON payloads, skipping all dict keys.

    Prevents forgetting schema field names such as `"title"`, `"summary"`, `"content"`,
    `"status"`, `"personName"`, `"factType"`, or `"pendingReason"` from collaterally wiping
    unrelated encrypted JSON records (`CaptureRow.splits_summary_enc`, `InboxItemRow.payload_enc`).
    """
    parts: list[str] = []

    def _walk(node: object) -> None:
        if isinstance(node, str):
            clean = node.strip()
            if clean:
                parts.append(clean)
        elif isinstance(node, Mapping):
            for val in node.values():
                _walk(val)
        elif isinstance(node, Sequence) and not isinstance(node, bytes | bytearray):
            for item in node:
                _walk(item)

    _walk(obj)
    return " ".join(parts)


def _is_nontrivial_scrub_phrase(raw: str) -> bool:
    clean = raw.strip().lower()
    if len(clean) < 2:
        return False
    if _PURE_NUMERIC_OR_DATE_RE.fullmatch(clean):
        return False
    if clean in _GENERIC_SCRUB_STOP_TERMS:
        return False
    if _ASCII_TOKEN_RE.fullmatch(clean):
        return len(clean) >= 4 and clean not in _ENGLISH_STOP_WORDS
    return True


@dataclass(frozen=True, slots=True)
class _ExplicitDateSpan:
    """Parsed calendar date span extracted from an explicit user `topicQuery`."""

    year: int | None
    month: int
    day: int | None


_EXPLICIT_DATE_SPAN_RE = re.compile(
    r"(?<!\d)(?:"
    r"(?P<iso_y>\d{4})[-/.](?P<iso_m>0?[1-9]|1[0-2])[-/.](?P<iso_d>0?[1-9]|[12]\d|3[01])(?!\d)"
    r"|(?P<cjk_y>\d{4})\s*年\s*(?P<cjk_m>0?[1-9]|1[0-2])\s*月\s*(?P<cjk_d>0?[1-9]|[12]\d|3[01])\s*[日号]"
    r"|(?P<md_m>0?[1-9]|1[0-2])\s*月\s*(?P<md_d>0?[1-9]|[12]\d|3[01])\s*[日号]"
    r"|(?P<ym_cjk_y>\d{4})\s*年\s*(?P<ym_cjk_m>0?[1-9]|1[0-2])\s*月(?!\s*\d+\s*[日号])"
    r"|(?P<ym_iso_y>\d{4})-(?P<ym_iso_m>0?[1-9]|1[0-2])(?![-/.]?\d)"
    r")"
)


def _extract_explicit_date_spans(raw: str) -> tuple[_ExplicitDateSpan, ...]:
    clean = raw.strip()
    if not clean:
        return ()
    spans: list[_ExplicitDateSpan] = []
    for m in _EXPLICIT_DATE_SPAN_RE.finditer(clean):
        gd = m.groupdict()
        year: int | None = None
        month: int
        day: int | None = None
        if gd["iso_m"] is not None and gd["iso_y"] is not None and gd["iso_d"] is not None:
            year, month, day = int(gd["iso_y"]), int(gd["iso_m"]), int(gd["iso_d"])
        elif gd["cjk_m"] is not None and gd["cjk_y"] is not None and gd["cjk_d"] is not None:
            year, month, day = int(gd["cjk_y"]), int(gd["cjk_m"]), int(gd["cjk_d"])
        elif gd["md_m"] is not None and gd["md_d"] is not None:
            month, day = int(gd["md_m"]), int(gd["md_d"])
        elif gd["ym_cjk_m"] is not None and gd["ym_cjk_y"] is not None:
            year, month = int(gd["ym_cjk_y"]), int(gd["ym_cjk_m"])
        elif gd["ym_iso_m"] is not None and gd["ym_iso_y"] is not None:
            year, month = int(gd["ym_iso_y"]), int(gd["ym_iso_m"])
        else:
            continue
        try:
            date(year if year is not None else 2000, month, day if day is not None else 1)
        except ValueError:
            continue
        span = _ExplicitDateSpan(year=year, month=month, day=day)
        if span not in spans:
            spans.append(span)
    return tuple(spans)


def _date_span_matches_searchable_text(span: _ExplicitDateSpan, low_searchable: str) -> bool:
    if not low_searchable:
        return False
    m = span.month
    if span.year is not None and span.day is not None:
        y = span.year
        d = span.day
        pat = rf"(?<!\d)(?:{y}[-/.]0?{m}[-/.]0?{d}(?!\d)|{y}\s*年\s*0?{m}\s*月\s*0?{d}\s*[日号])"
        return bool(re.search(pat, low_searchable))
    if span.year is None and span.day is not None:
        d = span.day
        pat = rf"(?<!\d)(?:\d{{4}}[-/.]0?{m}[-/.]0?{d}(?!\d)|0?{m}\s*月\s*0?{d}\s*[日号])"
        return bool(re.search(pat, low_searchable))
    if span.year is not None and span.day is None:
        y = span.year
        pat = (
            rf"(?<!\d)(?:{y}[-/.]0?{m}"
            rf"(?:[-/.](?:0?[1-9]|[12]\d|3[01])(?!\d)|(?![-/.]?\d))"
            rf"|{y}\s*年\s*0?{m}\s*月)"
        )
        return bool(re.search(pat, low_searchable))
    return False


def _all_date_spans_match(
    spans: Sequence[_ExplicitDateSpan],
    low_searchable: str,
) -> bool:
    return all(_date_span_matches_searchable_text(sp, low_searchable) for sp in spans)


def _raw_explicit_phrase_matches_in_text(phrase: str, low_text: str) -> bool:
    clean = phrase.strip().lower()
    if len(clean) < 2 or not low_text:
        return False
    prefix = ""
    suffix = ""
    first_ch = clean[0]
    last_ch = clean[-1]
    if first_ch.isascii() and (first_ch.isalnum() or first_ch == "_"):
        prefix = r"(?<![a-z0-9_])" if (first_ch.isalpha() or first_ch == "_") else r"(?<!\d)"
    if last_ch.isascii() and (last_ch.isalnum() or last_ch == "_"):
        suffix = r"(?![a-z0-9_])" if (last_ch.isalpha() or last_ch == "_") else r"(?!\d)"
    if prefix or suffix:
        return bool(re.search(f"{prefix}{re.escape(clean)}{suffix}", low_text))
    return clean in low_text


def _explicit_phrase_matches_in_text(
    phrase: str,
    low_text: str,
    *,
    low_content: str | None = None,
) -> bool:
    """Match an explicit user-supplied `topicQuery` phrase with ASCII word, digit & date-span guards."""
    clean = phrase.strip().lower()
    if len(clean) < 2 or not low_text:
        return False
    if _raw_explicit_phrase_matches_in_text(clean, low_text):
        return True
    spans = _extract_explicit_date_spans(clean)
    if not spans or not _all_date_spans_match(spans, low_text):
        return False
    if len(spans) == 1 and _EXPLICIT_DATE_SPAN_RE.fullmatch(clean):
        return True
    rem = _EXPLICIT_DATE_SPAN_RE.sub(" ", clean).strip()
    if rem.startswith("的"):
        rem = rem.removeprefix("的").strip()
    if (
        len(rem) >= 2
        and not any(ch.isspace() for ch in rem)
        and not _PURE_NUMERIC_OR_DATE_RE.fullmatch(rem)
        and rem not in _GENERIC_SCRUB_STOP_TERMS
        and rem not in _ENGLISH_STOP_WORDS
    ):
        target_content = low_content if low_content is not None else low_text
        return _raw_explicit_phrase_matches_in_text(rem, target_content)
    return False


def _format_date_searchable_aliases(d: date | None) -> str:
    """Render ISO and localized date strings so explicit date topics match `happened_on`/`trigger_date`."""
    if d is None:
        return ""
    return (
        f"{d.isoformat()} {d.year}年{d.month}月{d.day}日 {d.year}年{d.month}月{d.day}号 "
        f"{d.month}月{d.day}日 {d.month}月{d.day}号 {d.month:02d}月{d.day:02d}日"
    )


def _term_matches_in_text(term: str, low_text: str) -> bool:
    clean = term.strip().lower()
    if not clean or not low_text:
        return False
    if _PURE_NUMERIC_OR_DATE_RE.fullmatch(clean):
        return False
    if _ASCII_TOKEN_RE.fullmatch(clean):
        if len(clean) < 4 or clean in _ENGLISH_STOP_WORDS:
            return False
        return bool(re.search(rf"(?<![a-z0-9_]){re.escape(clean)}(?![a-z0-9_])", low_text))
    return clean in low_text


def _is_high_specificity_exclusive_term(term: str) -> bool:
    clean = term.strip().lower()
    if not _is_nontrivial_scrub_phrase(clean):
        return False
    if _ASCII_TOKEN_RE.fullmatch(clean):
        return len(clean) >= 5
    non_ascii_len = sum(1 for ch in clean if ord(ch) > 127)
    return non_ascii_len >= 3


@dataclass(frozen=True, slots=True)
class ForgetScrubMatcher:
    """Precision provenance matcher preventing single-token or JSON-key collateral scrubbing."""

    explicit_phrases: tuple[str, ...] = ()
    whole_phrases: tuple[str, ...] = ()
    exclusive_terms: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.explicit_phrases and not self.whole_phrases and not self.exclusive_terms

    @classmethod
    def from_phrases(
        cls,
        phrases: Sequence[str] = (),
        *,
        explicit_phrases: Sequence[str] = (),
        exclusive_terms: Sequence[str] = (),
    ) -> ForgetScrubMatcher:
        norm_explicit = tuple(
            dict.fromkeys(ep.strip().lower() for ep in explicit_phrases if len(ep.strip()) >= 2)
        )
        norm_phrases = tuple(
            dict.fromkeys(p.strip().lower() for p in phrases if _is_nontrivial_scrub_phrase(p))
        )
        norm_terms = tuple(
            dict.fromkeys(
                t.strip().lower() for t in exclusive_terms if _is_nontrivial_scrub_phrase(t)
            )
        )
        return cls(
            explicit_phrases=norm_explicit,
            whole_phrases=norm_phrases,
            exclusive_terms=norm_terms,
        )

    def matches_text(self, text: str) -> bool:
        low_text = text.strip().lower()
        if not low_text or self.is_empty:
            return False
        if any(_explicit_phrase_matches_in_text(ep, low_text) for ep in self.explicit_phrases):
            return True
        if any(_term_matches_in_text(phrase, low_text) for phrase in self.whole_phrases):
            return True
        matched_excl = [tok for tok in self.exclusive_terms if _term_matches_in_text(tok, low_text)]
        if len(matched_excl) >= 2:
            return True
        return any(_is_high_specificity_exclusive_term(tok) for tok in matched_excl)
