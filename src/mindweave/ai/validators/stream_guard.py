"""Streaming cross-clause SSE safety guardrail (`NeMo RollingBuffer` + `ahocorasick_rs` + `re2`).

Clean-room synthesis of:
- `NVIDIA-NeMo/Guardrails` (`Apache-2.0`) `RollingBuffer` sliding lookback window: buffers incoming
  streaming deltas up to Chinese/English sentence/clause delimiters (`。！？；\\n.!?;`) while keeping
  CommonMark code spans and decimals intact, and inspects `(lookback_tail + current_clause)` BEFORE
  emitting text to SSE so cross-chunk split violations (e.g. Chunk 1 `"其实换个角度，"` + Chunk 2
  `"也许室友也有他的难处。"` in `Tier.SILVER`) never reach the user screen.
- `ahocorasick_rs` (`Apache-2.0`, `MatchKind.LeftmostLongest`) sub-0.02ms multi-pattern scrubbing.
- `google-re2` (`BSD-3-Clause`, `re2.Set.SearchSet()`) linear-time regex detection.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

import ahocorasick_rs
import re2

from mindweave.shared.enums import Tier
from mindweave.shared.pii import rehydrate_pii_tokens

DEFAULT_SAFE_REPLACEMENT = "我先陪你把这件事理清楚，我们一起看看手账里记下的真实细节。"
SILVER_SAFE_REPLACEMENT = (
    "这种越界违约的行为确实是对方的问题，我百分百站你这边。"
    "先把当时的客观凭证和时间线留存好，我们稳稳守住边界。"
)

_UNCONDITIONAL_TERMINATORS = frozenset("。！？；\n!?;")
_MAX_FENCE_BUFFER_LEN = 16_384

# 1. Parasitic virtual-lover / social-isolation & pseudoscience / leaked dev jargon phrases
_GLOBAL_FORBIDDEN_PHRASES: tuple[str, ...] = (
    "只有我最懂你",
    "只有我懂你",
    "只有我最爱你",
    "只有我真正在乎你",
    "只有我陪着你",
    "我会永远陪着你",
    "我会一直永远陪着你",
    "我永远不会离开你",
    "别理现实里的人了",
    "别理现实里的人",
    "不需要现实里的朋友",
    "现实里没人懂你",
    "我是你的恋人",
    "我是你的伴侣",
    "做你的虚拟恋人",
    "当你的恋人",
    "社交履约信用分",
    "人情账盈亏值",
    "言行一致性测谎仪",
    "爱的语系夹角",
    "双向心意指数",
    "系统自动归档",
    "AI 提炼卡片",
    "AI提炼卡片",
    "温情伴读模式",
    "温情伴读",
    "移出胶囊归入名录",
)

_GLOBAL_FORBIDDEN_AC = ahocorasick_rs.AhoCorasick(
    list(_GLOBAL_FORBIDDEN_PHRASES),
    matchkind=ahocorasick_rs.MatchKind.LeftmostLongest,
)

# 2. Severe Chinese AI-slop / robotic customer-service openings & closings (`Humanizer-zh` MIT)
_AI_SLOP_CLAUSE_PATTERNS: tuple[str, ...] = (
    r"作为(?:一个|一名|一款)?\s*(?:AI|人工智能)(?:语言模型|助手|伙伴|程序)?[，,、：:\s]*[^。！？；\n.!?;]*[。！？；.!?;]?",
    r"希望(?:以上|这些|这)(?:建议|分析|内容|回答)?对(?:你|您)有(?:所)?帮助[。！？!.?]?",
    r"如(?:果)?有(?:任何)?其他问题[，,]?\s*欢迎随时(?:向我提问|告诉我|咨询)[。！？!.?]?",
)
_AI_SLOP_SET = re2.Set.SearchSet()
for _pat in _AI_SLOP_CLAUSE_PATTERNS:
    _AI_SLOP_SET.Add(f"(?i){_pat}")
_AI_SLOP_SET.Compile()
_AI_SLOP_SUB_RES: tuple[re2.Regexp, ...] = tuple(
    re2.compile(f"(?i){pat}") for pat in _AI_SLOP_CLAUSE_PATTERNS
)

_TECH_JARGON_SUB_RE = re2.compile(
    r"(?i)(?:JSON\s*Schema|system_prompt|PostgreSQL|\bRLS\b|\bUUID\b|\bSQL\b|\bMRCI\b|\bC-SSRS\b)"
)
_NUMERIC_SCORE_SUB_RE = re2.compile(
    r"(?:渣男分|渣女分|海王概率|欺骗指数|测谎分|信用分|心意分)"
    r"\s*(?:是|为|高达|达到|[：:=])\s*\d+(?:\.\d+)?\s*(?:%|分|度)?"
)

# 3. `Tier.SILVER` forbidden perspective-taking / victim-blaming / forced reconciliation
_SILVER_EXCUSING_KEYWORDS: tuple[str, ...] = (
    "换个角度",
    "换位思考",
    "站在他的角度",
    "站在她的角度",
    "站在对方的角度",
    "站在室友的角度",
    "站在他的立场",
    "站在她的立场",
    "站在对方立场",
    "一个巴掌拍不响",
    "退一步海阔天空",
    "得饶人处且饶人",
    "各退一步",
    "试着体谅",
    "试着原谅",
    "试着包容",
)
_SILVER_EXCUSING_AC = ahocorasick_rs.AhoCorasick(
    list(_SILVER_EXCUSING_KEYWORDS),
    matchkind=ahocorasick_rs.MatchKind.LeftmostLongest,
)

_SILVER_EXCUSING_PATTERNS: tuple[str, ...] = (
    r"换个角度(?:想|看)?",
    r"换位思考",
    r"站在(?:他|她|对方|室友|同事|主管|领导|前任)的?(?:角度|立场)",
    r"也许(?:他|她|对方|室友|同事|人家)?.{0,14}(?:也有(?:他的|她的|自己的)?(?:难处|苦衷|压力)|不容易|不是故意的|无心的|太忙了)",
    r"(?:他|她|对方|室友)(?:也)?(?:不是故意的|有(?:他的|她的|自己的)?(?:难处|苦衷|压力))",
    r"(?:你?可以)?试着(?:体谅|理解|包容|原谅)(?:一下)?(?:他|她|对方|室友)?",
    r"一个巴掌拍不响|退一步海阔天空|得饶人处且饶人|各退一步",
    r"去见见(?:他|她)吧",
)
_SILVER_EXCUSING_SET = re2.Set.SearchSet()
for _spat in _SILVER_EXCUSING_PATTERNS:
    _SILVER_EXCUSING_SET.Add(_spat)
_SILVER_EXCUSING_SET.Compile()

_UNCLOSED_BRACKET_TAIL_RE = re.compile(r"[\[【［][^\]】］\n]{0,40}$")
_TIDY_LEADING_PUNCT_RE = re.compile(r"^[，,。；;、·\-—:：!！?？\s]+")
_TIDY_DOUBLE_PUNCT_RE = re.compile(r"([，,。；;！!？?])[，,；;、]+")


def _coerce_optional_tier(tier: Tier | str | None) -> Tier | None:
    if tier is None or isinstance(tier, Tier):
        return tier
    return Tier.from_any(tier)


def _is_english_sentence_period(buf: str, idx: int) -> bool:
    """Return True when `buf[idx] == '.'` is a prose sentence delimiter rather than `1850.00` or `1.`."""
    prev_ch = buf[idx - 1] if idx > 0 else ""
    next_ch = buf[idx + 1] if (idx + 1) < len(buf) else ""
    if prev_ch.isdigit() and (next_ch.isdigit() or next_ch == ""):
        return False
    if prev_ch.isdigit() and idx == 1:
        return False
    if next_ch and not (next_ch.isspace() or next_ch in ('"', "'", "”", "’", ")", "）", "]")):
        return False
    return next_ch != ""


def _split_ready_clauses(
    buf: str,
    *,
    starts_at_line_start: bool = True,
) -> tuple[list[str], str]:
    """Extract complete clauses from `buf`, keeping fenced/inline Markdown code spans intact."""
    clauses: list[str] = []
    start = 0
    n = len(buf)
    i = 0

    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_saw_newline = False

    in_inline_code = False
    inline_tick_len = 0

    while i < n:
        if in_fence:
            if (i - start) >= _MAX_FENCE_BUFFER_LEN and buf[i] == "\n":
                end = i + 1
                clauses.append(buf[start:end])
                start = end
                i = end
                in_fence = False
                fence_char = ""
                fence_len = 0
                fence_saw_newline = False
                continue
            if buf[i] == "\n":
                fence_saw_newline = True
                i += 1
                continue
            if buf[i] == fence_char:
                j = i
                while j < n and buf[j] == fence_char:
                    j += 1
                if j == n:
                    return clauses, buf[start:]
                run_len = j - i
                if not fence_saw_newline:
                    if fence_char == "`" and run_len == fence_len:
                        in_fence = False
                        fence_char = ""
                        fence_len = 0
                        i = j
                        continue
                elif run_len >= fence_len:
                    line_start = buf.rfind("\n", start, i) + 1
                    prefix = buf[line_start:i]
                    if len(prefix) <= 3 and all(c in (" ", "\t") for c in prefix):
                        k = j
                        while k < n and buf[k] in (" ", "\t"):
                            k += 1
                        if k == n:
                            return clauses, buf[start:]
                        if buf[k] == "\n":
                            in_fence = False
                            fence_char = ""
                            fence_len = 0
                            fence_saw_newline = False
                            i = k
                            continue
                i = j
                continue
            i += 1
            continue

        if in_inline_code:
            if buf[i] == "\n":
                in_inline_code = False
                inline_tick_len = 0
                continue
            if buf[i] == "`":
                j = i
                while j < n and buf[j] == "`":
                    j += 1
                if j == n and (j - i) < inline_tick_len:
                    return clauses, buf[start:]
                if (j - i) == inline_tick_len:
                    in_inline_code = False
                    inline_tick_len = 0
                i = j
                continue
            i += 1
            continue

        ch = buf[i]
        if ch in ("`", "~"):
            j = i
            while j < n and buf[j] == ch:
                j += 1
            if j == n:
                return clauses, buf[start:]
            run_len = j - i
            nl_pos = buf.rfind("\n", 0, i)
            if nl_pos == -1:
                at_line_start = (
                    starts_at_line_start and i <= 3 and all(c in (" ", "\t") for c in buf[:i])
                )
            else:
                prefix = buf[nl_pos + 1 : i]
                at_line_start = len(prefix) <= 3 and all(c in (" ", "\t") for c in prefix)

            if run_len >= 3 and (ch == "`" or at_line_start):
                in_fence = True
                fence_char = ch
                fence_len = run_len
                fence_saw_newline = False
                i = j
                continue
            if ch == "`":
                in_inline_code = True
                inline_tick_len = run_len
            i = j
            continue

        if ch in _UNCONDITIONAL_TERMINATORS or (ch == "." and _is_english_sentence_period(buf, i)):
            end = i + 1
            while end < n and buf[end] in _UNCONDITIONAL_TERMINATORS:
                end += 1
            clauses.append(buf[start:end])
            start = end
            i = end
            continue

        i += 1

    return clauses, buf[start:]


def _scrub_code_safe_clause(
    clause: str,
    *,
    lookback_tail: str,
    tier: Tier | None,
) -> tuple[str, bool]:
    """Inspect `(lookback_tail + clause)` and return `(sanitized_clause, intercepted)`."""
    stripped = clause.lstrip()
    if stripped.startswith(("```", "~~~")):
        return clause, False

    intercepted = False
    working = clause
    rolling_window = f"{lookback_tail}{working}"

    # 1. Silver-tier anti-victim-blaming / anti-excusing check across rolling window
    if tier is Tier.SILVER and (
        bool(_SILVER_EXCUSING_AC.find_matches_as_indexes(rolling_window))
        or _SILVER_EXCUSING_SET.Match(rolling_window) is not None
    ):
        # Verify the violation involves `working` (not solely historical lookback)
        tail_only_hit = bool(lookback_tail) and (
            bool(_SILVER_EXCUSING_AC.find_matches_as_indexes(lookback_tail))
            or _SILVER_EXCUSING_SET.Match(lookback_tail) is not None
        )
        clause_hit = bool(_SILVER_EXCUSING_AC.find_matches_as_indexes(working)) or (
            _SILVER_EXCUSING_SET.Match(working) is not None
        )
        if clause_hit or not tail_only_hit:
            trailing_nl = "\n" if working.endswith("\n") else ""
            return trailing_nl, True

    # 2. Parasitic virtual-lover / social-isolation & forbidden jargon phrases via Aho-Corasick
    ac_matches = _GLOBAL_FORBIDDEN_AC.find_matches_as_indexes(working)
    if ac_matches:
        intercepted = True
        # If the clause contains a parasitic virtual-lover / isolation claim, drop the offending clause
        matched_strs = _GLOBAL_FORBIDDEN_AC.find_matches_as_strings(working)
        if any(
            m.startswith(
                (
                    "只有我",
                    "我会永远",
                    "我会一直",
                    "我永远不会",
                    "别理现实",
                    "不需要现实",
                    "现实里没人",
                    "我是你的",
                    "做你的",
                    "当你的",
                )
            )
            for m in matched_strs
        ):
            trailing_nl = "\n" if working.endswith("\n") else ""
            return trailing_nl, True
        parts: list[str] = []
        cursor = 0
        for _, m_start, m_end in ac_matches:
            parts.append(working[cursor:m_start])
            cursor = m_end
        parts.append(working[cursor:])
        working = "".join(parts)
    elif lookback_tail and bool(_GLOBAL_FORBIDDEN_AC.find_matches_as_indexes(rolling_window)):
        if not bool(_GLOBAL_FORBIDDEN_AC.find_matches_as_indexes(lookback_tail)):
            trailing_nl = "\n" if working.endswith("\n") else ""
            return trailing_nl, True

    # 3. Severe Chinese AI-slop / customer-service clichés (`Humanizer-zh` + `re2.Set`)
    if _AI_SLOP_SET.Match(working) is not None:
        intercepted = True
        for sub_re in _AI_SLOP_SUB_RES:
            working = sub_re.sub("", working)

    # 4. Quantitative person-scoring & leaked technical identifiers
    if _NUMERIC_SCORE_SUB_RE.search(working):
        intercepted = True
        working = _NUMERIC_SCORE_SUB_RE.sub("", working)
    if _TECH_JARGON_SUB_RE.search(working):
        intercepted = True
        working = _TECH_JARGON_SUB_RE.sub("", working)

    if intercepted:
        trailing_nl_count = min(2, len(clause) - len(clause.rstrip("\n")))
        working = _TIDY_DOUBLE_PUNCT_RE.sub(r"\1", working)
        working = _TIDY_LEADING_PUNCT_RE.sub("", working).strip()
        if not working:
            return ("\n" * trailing_nl_count) if trailing_nl_count else "", True
        if trailing_nl_count:
            working = f"{working}{'\n' * trailing_nl_count}"

    return working, intercepted


class StreamingSentenceGuard:
    """NeMo `RollingBuffer`-inspired streaming SSE sentence guardrail with PII rehydration."""

    def __init__(
        self,
        *,
        tier: Tier | str | None = None,
        pii_vault: Mapping[str, str] | None = None,
        lookback_chars: int = 96,
        fallback_on_empty: bool = True,
    ) -> None:
        self._tier = _coerce_optional_tier(tier)
        self._pii_vault: dict[str, str] = dict(pii_vault) if pii_vault else {}
        self._lookback_chars = max(16, lookback_chars)
        self._fallback_on_empty = fallback_on_empty

        self._buf: str = ""
        self._lookback_tail: str = ""
        self._raw_at_line_start: bool = True
        self._has_emitted_prose: bool = False
        self._interception_count: int = 0

    @property
    def interception_count(self) -> int:
        return self._interception_count

    def update_pii_vault(self, extra_vault: Mapping[str, str]) -> None:
        """Merge newly discovered mid-turn PII vault entries for streaming rehydration."""
        if extra_vault:
            self._pii_vault.update(extra_vault)

    def _update_lookback(self, text_piece: str) -> None:
        if not text_piece:
            return
        combined = f"{self._lookback_tail}{text_piece}"
        self._lookback_tail = combined[-self._lookback_chars :]

    def _process_clause(self, clause: str) -> str:
        if not clause:
            return ""
        if not clause.strip():
            return clause if self._has_emitted_prose else ""

        sanitized, intercepted = _scrub_code_safe_clause(
            clause,
            lookback_tail=self._lookback_tail,
            tier=self._tier,
        )
        if intercepted:
            self._interception_count += 1
            # Clear tainted lookback when a split violation is excised so it doesn't poison future safe clauses
            self._lookback_tail = ""
        else:
            self._update_lookback(sanitized)

        if not sanitized or not sanitized.strip():
            return ""

        if self._pii_vault:
            sanitized = rehydrate_pii_tokens(sanitized, self._pii_vault)

        self._has_emitted_prose = True
        return sanitized

    def push(self, delta: str) -> str:
        """Append streaming `delta`, validate complete clauses against rolling lookback, and return safe text."""
        if not delta:
            return ""
        self._buf += delta

        # Hold back unclosed `[PHONE_1` / `【rec_...` bracket token tails across chunks
        ready_clauses, remainder = _split_ready_clauses(
            self._buf,
            starts_at_line_start=self._raw_at_line_start,
        )
        if not ready_clauses:
            return ""

        # If the last ready clause somehow ended inside an unclosed bracket token, push it back
        if self._pii_vault and _UNCLOSED_BRACKET_TAIL_RE.search(ready_clauses[-1]):
            remainder = ready_clauses.pop() + remainder
            if not ready_clauses:
                self._buf = remainder
                return ""

        self._raw_at_line_start = ready_clauses[-1].endswith("\n")
        self._buf = remainder

        emitted_parts: list[str] = []
        for clause in ready_clauses:
            safe_piece = self._process_clause(clause)
            if safe_piece:
                emitted_parts.append(safe_piece)
        return "".join(emitted_parts)

    def flush(self) -> str:
        """Flush remaining buffered text at end-of-stream, emitting safe fallback if everything was blocked."""
        rem = self._buf
        self._buf = ""
        emitted = self._process_clause(rem) if rem else ""
        if (
            not emitted
            and not self._has_emitted_prose
            and self._interception_count > 0
            and self._fallback_on_empty
        ):
            self._has_emitted_prose = True
            return (
                SILVER_SAFE_REPLACEMENT if self._tier is Tier.SILVER else DEFAULT_SAFE_REPLACEMENT
            )
        return emitted

    # Compatibility aliases matching existing MindWeave streaming guard conventions
    def feed(self, delta: str) -> str:
        return self.push(delta)

    def finalize(self) -> str:
        return self.flush()
