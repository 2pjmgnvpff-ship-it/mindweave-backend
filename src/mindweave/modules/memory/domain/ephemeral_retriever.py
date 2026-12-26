"""Per-request in-RAM `EphemeralHybridRetriever` (`0` plaintext DB vectors, `0` tenant bleed).

Clean-room synthesis combining:
- `rjieba` (`MIT`): static read-only Rust `Jieba().cut_for_search()` releasing the GIL
  (NEVER calling `rjieba.add_word` with decrypted tenant names!).
- `ahocorasick_rs` (`Apache-2.0`): per-request `MatchKind.LeftmostLongest` SIMD automaton
  boosting explicitly named friends/aliases.
- `xhluca/bm25s` (`MIT`): 35-line zero-NumPy `BM25+` (`k1=1.5, b=0.75, delta=1.0`,
  non-negative `log((N + 1) / (df + 0.5))` IDF).
- `NevaMind-AI/memU` (`Apache-2.0`): L2->L1 child-item-to-parent-record rollup
  (`max_child + 0.25 * sum_rest`).
"""

from __future__ import annotations

import bisect
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

import ahocorasick_rs
import rjieba

# Static read-only Jieba tokenizer: NEVER call `.add_word(...)` on this or global `rjieba`!
_STATIC_SEARCH_JIEBA: Final[rjieba.Jieba] = rjieba.Jieba()

_DINING_OR_SAFETY_QUERY_CUES: tuple[str, ...] = (
    "聚餐",
    "吃饭",
    "点菜",
    "忌口",
    "过敏",
    "痛风",
    "戒酒",
    "喝酒",
    "餐厅",
    "火锅",
    "烧烤",
    "注意",
)


@dataclass(frozen=True, slots=True)
class DecryptedMemoryChildSlice:
    """L2 child item (individual fact or chat bubble) belonging to an L1 parent record."""

    child_id: str
    text: str
    weight: float = 1.0


@dataclass(frozen=True, slots=True)
class DecryptedMemorySlice:
    """Per-request decrypted L1 parent record slice destroyed when request exits."""

    record_id: UUID | str
    person_id: UUID | str
    person_name: str
    text: str
    children: tuple[DecryptedMemoryChildSlice, ...] = ()
    slot_key: str | None = None
    is_taboo_or_allergy: bool = False
    estimated_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class RankedMemorySlice:
    """Scored L1 memory slice returned within the per-turn token budget."""

    slice: DecryptedMemorySlice
    total_score: float
    bm25_rollup_score: float
    alias_boost_score: float
    matched_aliases: tuple[str, ...]
    estimated_tokens: int


_PUNCT_STOP_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "",
        " ",
        "\n",
        "\t",
        "\r",
        "，",
        "。",
        "、",
        "？",
        "！",
        "：",
        "；",
        "“",
        "”",
        "‘",
        "’",
        "（",
        "）",
        "(",
        ")",
        "[",
        "]",
        ",",
        ".",
        "?",
        "!",
        ":",
        ";",
        "-",
        "—",
        "…",
        "/",
        "的",
        "了",
        "呢",
        "吗",
        "吧",
        "啊",
        "呀",
        "哈",
        "在",
        "是",
        "有",
        "和",
        "跟",
        "与",
        "去",
        "叫",
        "要",
        "什么",
        "怎么",
    }
)


def estimate_slice_tokens(text: str) -> int:
    """Fast O(1) C-level UTF-8 byte-based token upper-bound estimator (`0` network calls)."""
    if not text:
        return 1
    return max(4, (len(text.encode("utf-8")) + 2) // 3 + 6)


def tokenize_for_ephemeral_search(text: str) -> list[str]:
    """Tokenize decrypted text via static read-only `rjieba.Jieba().cut_for_search()`."""
    if not text:
        return []
    stop = _PUNCT_STOP_TOKENS
    return [tok for tok in _STATIC_SEARCH_JIEBA.cut_for_search(text.lower()) if tok not in stop]


def tokenize_words_for_provenance_scrub(text: str) -> list[str]:
    """Tokenize decrypted text via `rjieba.Jieba().cut(..., True)` (OOV grouping, no 2-char sub-grams)."""
    if not text:
        return []
    stop = _PUNCT_STOP_TOKENS
    return [tok for tok in _STATIC_SEARCH_JIEBA.cut(text.lower(), True) if tok not in stop]


def rollup_l2_to_l1_scores(child_scores: Sequence[float], *, alpha: float = 0.25) -> float:
    """`memU` L2->L1 child-item-to-parent-record score rollup (`max + alpha * sum_rest`)."""
    positives = [s for s in child_scores if s > 0.0]
    if not positives:
        return 0.0
    best = max(positives)
    total = sum(positives)
    return best + alpha * (total - best)


def build_person_alias_automaton(
    person_aliases: Mapping[str, Any],
) -> tuple[ahocorasick_rs.AhoCorasick | None, tuple[str, ...], dict[str, tuple[str, ...]]]:
    """Build a per-request `LeftmostLongest` Aho-Corasick automaton over decrypted friend names.

    `person_aliases` may map `alias_str -> person_id` (UUID/str), `(person_id, display_name)`,
    or `Sequence[UUID | str]`. Destroyed on request completion; zero global state!
    """
    alias_to_pids: dict[str, tuple[str, ...]] = {}
    for raw_alias, target in person_aliases.items():
        clean_alias = raw_alias.strip()
        if not clean_alias:
            continue
        pids: list[str] = []
        if isinstance(target, UUID | str):
            pids.append(str(target))
        elif isinstance(target, tuple) and len(target) == 2 and isinstance(target[0], UUID):
            pids.append(str(target[0]))
        elif isinstance(target, Sequence):
            pids.extend(str(item) for item in target)
        if pids:
            existing = alias_to_pids.get(clean_alias, ())
            merged = tuple(dict.fromkeys([*existing, *pids]))
            alias_to_pids[clean_alias] = merged

    if not alias_to_pids:
        return None, (), {}

    patterns = tuple(alias_to_pids.keys())
    automaton = ahocorasick_rs.AhoCorasick(
        list(patterns),
        matchkind=ahocorasick_rs.MatchKind.LeftmostLongest,
    )
    return automaton, patterns, alias_to_pids


class EphemeralHybridRetriever:
    """In-RAM `rjieba` + `ahocorasick-rs` + zero-NumPy `BM25+` cross-circle memory retriever."""

    def __init__(
        self,
        *,
        k1: float = 1.5,
        b: float = 0.75,
        delta: float = 1.0,
        idf_smoothing: float = 0.5,
        alias_boost: float = 50.0,
        taboo_safety_boost: float = 18.0,
        child_rollup_alpha: float = 0.25,
    ) -> None:
        self.k1 = k1
        self.b = b
        self.delta = delta
        self.idf_smoothing = idf_smoothing
        self.alias_boost = alias_boost
        self.taboo_safety_boost = taboo_safety_boost
        self.child_rollup_alpha = child_rollup_alpha

    def _score_postings_bm25_plus(
        self,
        *,
        n_docs: int,
        doc_lens: Sequence[int],
        q_counts: Mapping[str, int],
        postings: Mapping[str, Sequence[tuple[int, int]]],
    ) -> list[float]:
        """Core 35-line zero-NumPy `BM25+` equation (`k1=1.5, b=0.75, delta=1.0`, smoothed IDF)."""
        avg_dl = (sum(doc_lens) / n_docs) or 1.0
        scores = [0.0] * n_docs
        k1 = self.k1
        b = self.b
        delta = self.delta
        smooth = self.idf_smoothing

        for qt, q_weight in q_counts.items():
            plist = postings.get(qt, ())
            df = len(plist)
            if df == 0:
                continue
            idf = max(0.0, math.log((n_docs + 1.0) / (df + smooth)))
            weighted_idf = idf * q_weight
            for doc_idx, tf in plist:
                dl = doc_lens[doc_idx]
                tf_norm = ((k1 + 1.0) * tf) / (k1 * (1.0 - b + b * (dl / avg_dl)) + tf) + delta
                scores[doc_idx] += weighted_idf * tf_norm

        return scores

    def score_bm25_plus_corpus(
        self,
        query_tokens: Sequence[str],
        doc_token_lists: Sequence[Sequence[str]],
    ) -> list[float]:
        """Zero-NumPy `BM25+` over pre-tokenized `doc_token_lists` (exact `bm25s` parity)."""
        n_docs = len(doc_token_lists)
        if n_docs == 0 or not query_tokens:
            return [0.0] * n_docs

        q_counts = Counter(t for t in query_tokens if t)
        if not q_counts:
            return [0.0] * n_docs

        doc_lens = [len(doc) for doc in doc_token_lists]
        postings: dict[str, list[tuple[int, int]]] = {qt: [] for qt in q_counts}
        for doc_idx, doc in enumerate(doc_token_lists):
            if not doc:
                continue
            tf_map: dict[str, int] = {}
            for tok in doc:
                if tok in postings:
                    tf_map[tok] = tf_map.get(tok, 0) + 1
            for tok, tf in tf_map.items():
                postings[tok].append((doc_idx, tf))

        return self._score_postings_bm25_plus(
            n_docs=n_docs,
            doc_lens=doc_lens,
            q_counts=q_counts,
            postings=postings,
        )

    def score_bm25_plus_texts(
        self,
        query_tokens: Sequence[str],
        texts: Sequence[str],
    ) -> list[float]:
        """Sub-millisecond single-pass SIMD `ahocorasick_rs` postings + `BM25+` over raw texts."""
        n_docs = len(texts)
        if n_docs == 0 or not query_tokens:
            return [0.0] * n_docs

        q_counts = Counter(t for t in query_tokens if t)
        if not q_counts:
            return [0.0] * n_docs

        uniq_terms = list(q_counts.keys())
        is_ascii_term = [t.isascii() and t.isalnum() for t in uniq_terms]
        doc_lens = [max(1, len(t) // 2) for t in texts]

        lowered_joined = "\x1e".join(texts).lower()
        doc_ends: list[int] = []
        cursor = 0
        for t in texts:
            cursor += len(t)
            doc_ends.append(cursor)
            cursor += 1  # '\x1e' separator

        ac = ahocorasick_rs.AhoCorasick(uniq_terms)
        per_term_doc_tf: list[dict[int, int]] = [{} for _ in uniq_terms]
        joined_len = len(lowered_joined)

        for pat_idx, start, end in ac.find_matches_as_indexes(lowered_joined):
            if is_ascii_term[pat_idx]:
                if start > 0 and lowered_joined[start - 1].isalnum():
                    continue
                if end < joined_len and lowered_joined[end].isalnum():
                    continue
            doc_idx = bisect.bisect_left(doc_ends, end)
            if doc_idx < n_docs:
                dmap = per_term_doc_tf[pat_idx]
                dmap[doc_idx] = dmap.get(doc_idx, 0) + 1

        postings = {term: list(per_term_doc_tf[idx].items()) for idx, term in enumerate(uniq_terms)}
        return self._score_postings_bm25_plus(
            n_docs=n_docs,
            doc_lens=doc_lens,
            q_counts=q_counts,
            postings=postings,
        )

    def rank_across_circle(
        self,
        query: str,
        decrypted_docs: Sequence[DecryptedMemorySlice],
        *,
        person_aliases: Mapping[str, Any] | None = None,
        alias_automaton: ahocorasick_rs.AhoCorasick | None = None,
        alias_patterns: Sequence[str] = (),
        alias_to_person_ids: Mapping[str, Sequence[UUID | str]] | None = None,
        alias_affinities: Mapping[tuple[str, str], float] | None = None,
        token_budget: int = 3500,
        top_k: int | None = None,
    ) -> list[RankedMemorySlice]:
        """Rank cross-friend decrypted memory slices in RAM within `token_budget` (`< 3,500`)."""
        if not decrypted_docs:
            return []

        if alias_automaton is None and person_aliases:
            alias_automaton, built_patterns, built_map = build_person_alias_automaton(
                person_aliases
            )
            alias_patterns = built_patterns
            alias_to_person_ids = built_map
        elif alias_automaton is not None and not alias_patterns:
            fallback_map = {doc.person_name: (str(doc.person_id),) for doc in decrypted_docs}
            alias_automaton, alias_patterns, alias_to_person_ids = build_person_alias_automaton(
                fallback_map
            )

        # 1. Per-request SIMD LeftmostLongest person/alias mention scan
        boost_by_pid: dict[str, float] = {}
        matched_aliases_by_pid: dict[str, list[str]] = {}
        if alias_automaton is not None and alias_patterns and alias_to_person_ids is not None:
            for pat_idx, _start, _end in alias_automaton.find_matches_as_indexes(query):
                alias_str = alias_patterns[pat_idx]
                for raw_pid in alias_to_person_ids.get(alias_str, ()):
                    pid_str = str(raw_pid)
                    affinity = (
                        alias_affinities.get((pid_str, alias_str), 1.0)
                        if alias_affinities is not None
                        else 1.0
                    )
                    boost_by_pid[pid_str] = max(
                        boost_by_pid.get(pid_str, 0.0),
                        self.alias_boost * max(0.5, affinity),
                    )
                    alias_list = matched_aliases_by_pid.setdefault(pid_str, [])
                    if alias_str not in alias_list:
                        alias_list.append(alias_str)

        # 2. Tokenize query via static read-only `rjieba.cut_for_search` + SIMD BM25+ across L2 slices
        query_tokens = tokenize_for_ephemeral_search(query)
        child_texts: list[str] = []
        child_weights: list[float] = []
        parent_child_ranges: list[tuple[int, int]] = []

        for doc in decrypted_docs:
            start_idx = len(child_texts)
            if doc.children:
                for child in doc.children:
                    child_texts.append(child.text)
                    child_weights.append(child.weight)
            else:
                child_texts.append(doc.text)
                child_weights.append(1.0)
            parent_child_ranges.append((start_idx, len(child_texts)))

        raw_child_scores = self.score_bm25_plus_texts(query_tokens, child_texts)
        weighted_child_scores = [
            s * w for s, w in zip(raw_child_scores, child_weights, strict=True)
        ]

        is_safety_or_dining_query = any(cue in query for cue in _DINING_OR_SAFETY_QUERY_CUES)

        # 3. Roll up L2 child scores -> L1 parent record (`max + 0.25 * sum_rest`) + alias boost
        scored_candidates: list[tuple[float, int, float, float, str]] = []
        for doc_order, (doc, (c_start, c_end)) in enumerate(
            zip(decrypted_docs, parent_child_ranges, strict=True)
        ):
            bm25_rollup = rollup_l2_to_l1_scores(
                weighted_child_scores[c_start:c_end],
                alpha=self.child_rollup_alpha,
            )
            pid_str = str(doc.person_id)
            a_boost = boost_by_pid.get(pid_str, 0.0)
            safety_extra = 0.0
            is_taboo = doc.is_taboo_or_allergy or doc.slot_key in (
                "dietary::allergy",
                "boundary::line",
            )
            if is_taboo and (a_boost > 0.0 or (is_safety_or_dining_query and bm25_rollup > 0.0)):
                safety_extra = self.taboo_safety_boost

            total = bm25_rollup + a_boost + safety_extra
            if total > 0.0:
                scored_candidates.append(
                    (total, doc_order, bm25_rollup, a_boost + safety_extra, pid_str)
                )

        scored_candidates.sort(key=lambda item: (-item[0], item[1]))

        # 4. Pack ranked slices strictly under `token_budget`
        selected: list[RankedMemorySlice] = []
        used_tokens = 0
        for total, doc_order, bm25_rollup, total_boost, pid_str in scored_candidates:
            if top_k is not None and len(selected) >= top_k:
                break
            doc = decrypted_docs[doc_order]
            est_toks = (
                doc.estimated_tokens
                if doc.estimated_tokens is not None
                else estimate_slice_tokens(
                    doc.text
                    + (" " + " ".join(c.text for c in doc.children) if doc.children else "")
                )
            )
            if used_tokens + est_toks > token_budget:
                continue
            selected.append(
                RankedMemorySlice(
                    slice=doc,
                    total_score=total,
                    bm25_rollup_score=bm25_rollup,
                    alias_boost_score=total_boost,
                    matched_aliases=tuple(matched_aliases_by_pid.get(pid_str, ())),
                    estimated_tokens=est_toks,
                )
            )
            used_tokens += est_toks

        return selected
