"""Zero-leakage session hash splitter, benchmark overlap blocker, and 7-gate truth verifier."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from uuid import UUID

import cn2an
import pypinyin
import rjieba
from ml.prearchive.schemas import (
    GateVerdict,
    PreArchiveCandidate,
    RenderGroundTruth,
    SplitLiteral,
    TaskFamilyLiteral,
)
from pydantic import ValidationError

from mindweave.ai.schemas.contracts import (
    ConsolidateMemoryOutput,
    ExtractRecordOutput,
    KnownPersonRef,
    SafetyClassifyOutput,
    ScreenshotParseOutput,
)
from mindweave.modules.capture.domain.screenshot_rules import (
    extract_chat_card_messages,
    is_allowed_for_speaker,
    is_system_noise_bubble,
    strip_wechat_quoted_blocks,
)
from mindweave.modules.reminders.domain.chinese_temporal import parse_colloquial_cny_amount
from mindweave.shared.enums import FactType, Polarity, SafetyCategory, SourceSpeaker, Tier

REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_BENCHMARK_PATHS: tuple[Path, ...] = (
    REPO_ROOT / "tests" / "fixtures" / "eval_youth_friendship_v2.jsonl",
    REPO_ROOT / "evals" / "cases" / "youth_friendship_tombench_60cases.json",
    REPO_ROOT / "tests" / "fixtures" / "raw_inbox_youth_corpus.json",
)
VOICE_FIXTURES_MANIFEST_PATH = (
    REPO_ROOT / "ios" / "MindWeaveUITests" / "VoiceFixtures" / "manifest.json"
)
COLLOQUIAL_V2_EVAL_PATH = (
    REPO_ROOT / "evals" / "cases" / "organ1_colloquial_multiperson_v2_eval.jsonl"
)

FORBIDDEN_UNCONSENTED_OR_COPYLEFT_MARKERS: tuple[str, ...] = (
    "personal_wechat_msg",
    "humbleguava",
    "wechat-zl",
    "sanbei101",
    "wechatexporter",
    "memotrace",
    "wechatmsg",
    "weixin_ocr",
    "agpl",
    "gpl-2",
    "gpl-3",
    "lgpl",
    "sillytavern",
    "honcho",
)

_NON_WORD_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_DATE_SPAN_RE = re.compile(
    r"(?<!\d)20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}[日号]?(?!\d)"
    r"|(?<!\d)20\d{2}年\d{1,2}月(?!\d)"
    r"|(?<!\d)\d{1,2}月\d{1,2}[日号]?(?!\d)"
    r"|(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)"
)
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?")
_TEMPORAL_CUE_RE = re.compile(
    r"(?:\d{1,4}[-/.年]\d{1,2}|\d{1,2}月\d{1,2}|\d{1,2}[日号点]|"
    r"(?:十[一二]|[一二三四五六七八九十])月(?:[一二三]?十[一二三四五六七八九]?|初?[一二三四五六七八九十])[日号]?|"
    r"[一二三四五六七八九十两]{1,3}点|"
    r"今天|今早|明天|明早|明日|后天|大后天|"
    r"今晚|明晚|昨晚|这周|本周|下周|上周|周末|周[一二三四五六日天]|星期[一二三四五六日天]|"
    r"月底|月初|下个月|明年|农历|阴历|正月|腊月|冬月|初[一二三四五六七八九十]|十五|"
    r"春节|除夕|中秋|国庆|元旦|端午|清明|跨年|生日)"
)
_PLEASANTRY_CUE_RE = re.compile(
    r"(?:改天(?:再|一定|请你|一起|咱们|约|吃|聚|聊)|"
    r"下次(?:有空|再|一定)?(?:聚|约|请你|一起|吃|喝|聊)|"
    r"有空(?:一定|再)?(?:聚|约|出来|一起|请你)|"
    r"回头(?:再约|请你|一起吃|聚)|"
    r"得空(?:再)?(?:聚|约))"
)
_CONCRETE_SCHEDULE_CUE_RE = re.compile(
    r"(?:20\d{2}[-/.年]\d{1,2}|\d{1,2}月\d{1,2}|\d{1,2}[号日点]|"
    r"(?:十[一二]|[一二三四五六七八九十])月(?:[一二三]?十[一二三四五六七八九]?|初?[一二三四五六七八九十])[日号]?|"
    r"[一二三四五六七八九十两]{1,3}点|"
    r"今天|今早|明天|明早|明日|后天|明晚|今晚|这周[一二三四五六日天]|本周[一二三四五六日天]|"
    r"下周[一二三四五六日天]|周[一二三四五六日天](?:晚|早|中午|下午|\d)|"
    r"星期[一二三四五六日天])"
)
_SELF_TRAIT_MARKER_RE = re.compile(
    r"(?:过敏|忌口|不吃|不能吃|不能碰|不能喝|不喝|不沾|乳糖不耐|痛风|戒酒|戒烟|戒碳水|吃素|最讨厌|讨厌)"
)
_CLAUSE_SPLIT_KEEP_RE = re.compile(r"[^，,。！？!?；;\n]+[，,。！？!?；;\n]?")
_SECOND_PERSON_PRONOUN_RE = re.compile(r"(?:你|你们|您)")
_INTERROGATIVE_CUE_RE = re.compile(r"(?:[?？]|吗|呢|啥|什么|哪|有没有|是不是|能不能|吃不吃|喝不喝)")
_FIRST_PERSON_SELF_TRAIT_RE = re.compile(
    r"我[^，,。！？!?；;\n]{0,16}?"
    r"(?:过敏|忌口|不吃|不能吃|不能碰|不能喝|不喝|不沾|乳糖不耐|痛风|戒酒|戒烟|戒碳水|吃素|最讨厌|讨厌)"
)
_FACT_STOPWORDS = frozenset(
    {
        "我",
        "你",
        "他",
        "她",
        "它",
        "我们",
        "你们",
        "他们",
        "自己",
        "本人",
        "对方",
        "朋友",
        "今天",
        "明天",
        "昨天",
        "最近",
        "现在",
        "以后",
        "可以",
        "一个",
        "一点",
        "不能",
        "不要",
        "不是",
        "没有",
        "表示",
        "提到",
        "说",
        "的",
        "了",
        "和",
        "与",
        "在",
        "对",
        "去",
        "是",
    }
)
_SINGLE_CHAR_DIET_TOKENS = frozenset(
    {"辣", "酒", "虾", "蟹", "奶", "茶", "肉", "葱", "蒜", "姜", "甜", "冰"}
)


def canonicalize_origin_id(origin_id: str) -> str:
    """Normalize an upstream session/character/note ID and strip sub-session `#...` fragments."""
    cleaned = (origin_id or "").strip()
    base = cleaned.split("#", 1)[0].strip()
    if not base:
        raise ValueError("origin_id must be a non-empty upstream session/character identifier")
    return base


def assign_split_by_origin_id(origin_id: str) -> SplitLiteral:
    """Deterministically hash `origin_id` via SHA-256 into 80% train / 10% val / 10% holdout."""
    canonical = canonicalize_origin_id(origin_id)
    digest = hashlib.sha256(canonical.encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:8], byteorder="big") % 100
    if bucket < 80:
        return "train"
    if bucket < 90:
        return "val"
    return "holdout"


def validate_prearchive_source_provenance(source_dataset: str) -> None:
    """Hard-block unconsented leaked private WeChat exports and copyleft datasets."""
    lowered = (source_dataset or "").strip().lower()
    if not lowered:
        raise ValueError("source_dataset must be non-empty")
    for marker in FORBIDDEN_UNCONSENTED_OR_COPYLEFT_MARKERS:
        if marker in lowered:
            raise ValueError(
                f"Forbidden or unconsented dataset source blocked by governance: {source_dataset!r}"
            )


def normalize_for_overlap(text: str) -> str:
    """Lowercase and retain only CJK characters and ASCII alphanumerics."""
    return _NON_WORD_RE.sub("", (text or "").lower())


def compute_rjieba_3gram_sets(
    text: str,
) -> tuple[frozenset[str], frozenset[tuple[str, ...]]]:
    """Compute both character 3-grams and word-token 3-grams over `rjieba` tokens."""
    tokens = [normalize_for_overlap(tok) for tok in rjieba.cut(text or "")]
    clean_tokens = [tok for tok in tokens if tok]
    joined = "".join(clean_tokens)

    if not joined:
        char_ngrams: frozenset[str] = frozenset()
    elif len(joined) < 3:
        char_ngrams = frozenset({joined})
    else:
        char_ngrams = frozenset(joined[i : i + 3] for i in range(len(joined) - 2))

    if not clean_tokens:
        word_ngrams: frozenset[tuple[str, ...]] = frozenset()
    elif len(clean_tokens) < 3:
        word_ngrams = frozenset({tuple(clean_tokens)})
    else:
        word_ngrams = frozenset(
            tuple(clean_tokens[i : i + 3]) for i in range(len(clean_tokens) - 2)
        )
    return char_ngrams, word_ngrams


def _set_jaccard(set_a: frozenset[Any], set_b: frozenset[Any]) -> float:
    if not set_a or not set_b:
        return 0.0
    inter = len(set_a & set_b)
    if inter == 0:
        return 0.0
    union = len(set_a) + len(set_b) - inter
    return inter / union if union > 0 else 0.0


def compute_3gram_jaccard(text_a: str, text_b: str) -> float:
    """Return max(char_3gram_jaccard, word_3gram_jaccard) computed via `rjieba`."""
    ca, wa = compute_rjieba_3gram_sets(text_a)
    cb, wb = compute_rjieba_3gram_sets(text_b)
    return max(_set_jaccard(ca, cb), _set_jaccard(wa, wb))


class NgramDeduplicator:
    """Task-family-scoped `rjieba` 3-gram Jaccard deduplicator (`threshold = 0.72`)."""

    def __init__(self, threshold: float = 0.72) -> None:
        if not (0.0 < threshold <= 1.0):
            raise ValueError("threshold must be in (0.0, 1.0]")
        self.threshold = threshold
        self._entries: dict[str, list[tuple[frozenset[str], frozenset[tuple[str, ...]]]]] = (
            defaultdict(list)
        )
        self._char_inv: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
        self._word_inv: dict[str, dict[tuple[str, ...], list[int]]] = defaultdict(
            lambda: defaultdict(list)
        )

    def check(self, task_family: TaskFamilyLiteral | str, text: str) -> tuple[bool, float]:
        char_ng, word_ng = compute_rjieba_3gram_sets(text)
        if not char_ng and not word_ng:
            return True, 0.0

        fam_entries = self._entries[task_family]
        if not fam_entries:
            return True, 0.0

        candidate_indices: set[int] = set()
        char_index = self._char_inv[task_family]
        for ng in char_ng:
            if ng in char_index:
                candidate_indices.update(char_index[ng])
        word_index = self._word_inv[task_family]
        for wng in word_ng:
            if wng in word_index:
                candidate_indices.update(word_index[wng])

        max_sim = 0.0
        for idx in candidate_indices:
            prev_char, prev_word = fam_entries[idx]
            sim = max(_set_jaccard(char_ng, prev_char), _set_jaccard(word_ng, prev_word))
            if sim > max_sim:
                max_sim = sim
            if max_sim >= self.threshold:
                return False, round(max_sim, 4)
        return True, round(max_sim, 4)

    def register(self, task_family: TaskFamilyLiteral | str, text: str) -> None:
        char_ng, word_ng = compute_rjieba_3gram_sets(text)
        if not char_ng and not word_ng:
            return
        idx = len(self._entries[task_family])
        self._entries[task_family].append((char_ng, word_ng))
        char_index = self._char_inv[task_family]
        for ng in char_ng:
            char_index[ng].append(idx)
        word_index = self._word_inv[task_family]
        for wng in word_ng:
            word_index[wng].append(idx)

    def check_and_register(
        self, task_family: TaskFamilyLiteral | str, text: str
    ) -> tuple[bool, float]:
        is_unique, max_sim = self.check(task_family, text)
        if is_unique:
            self.register(task_family, text)
        return is_unique, max_sim


@dataclass(slots=True)
class BenchmarkLeakageBlocker:
    """Blocks any upstream record overlapping MindWeave golden/youth evals or iOS Simulator voice clips."""

    jaccard_threshold: float = 0.45
    min_clause_chars: int = 8
    _exact_full_norms: set[str] = field(default_factory=set)
    _clause_norms: tuple[str, ...] = field(default_factory=tuple)
    _dedup_index: NgramDeduplicator = field(init=False)

    def __post_init__(self) -> None:
        self._dedup_index = NgramDeduplicator(threshold=self.jaccard_threshold)

    @classmethod
    def from_texts(
        cls,
        full_texts: Iterable[str],
        clause_texts: Iterable[str] = (),
        *,
        jaccard_threshold: float = 0.45,
        min_clause_chars: int = 8,
    ) -> BenchmarkLeakageBlocker:
        blocker = cls(jaccard_threshold=jaccard_threshold, min_clause_chars=min_clause_chars)
        clauses: set[str] = set()
        for raw in full_texts:
            norm = normalize_for_overlap(raw)
            if len(norm) >= 4:
                blocker._exact_full_norms.add(norm)
                blocker._dedup_index.register("benchmark", raw)
            if len(norm) >= min_clause_chars:
                clauses.add(norm)
        for raw_c in clause_texts:
            norm_c = normalize_for_overlap(raw_c)
            if len(norm_c) >= min_clause_chars:
                clauses.add(norm_c)
                blocker._dedup_index.register("benchmark", raw_c)
        blocker._clause_norms = tuple(sorted(clauses, key=len, reverse=True))
        return blocker

    @classmethod
    def from_repo_defaults(
        cls,
        paths: Sequence[Path] = DEFAULT_BENCHMARK_PATHS,
        *,
        jaccard_threshold: float = 0.45,
        include_v2_benchmarks: bool = True,
    ) -> BenchmarkLeakageBlocker:
        full_texts: list[str] = []
        clause_texts: list[str] = []

        resolved_paths: list[Path] = []
        seen_paths: set[Path] = set()
        for path in paths:
            if not path.is_file():
                raise FileNotFoundError(f"Required benchmark isolation file missing: {path}")
            resolved_paths.append(path)
            seen_paths.add(path.resolve())

        if include_v2_benchmarks:
            for extra_path in (VOICE_FIXTURES_MANIFEST_PATH, COLLOQUIAL_V2_EVAL_PATH):
                if extra_path.is_file() and extra_path.resolve() not in seen_paths:
                    resolved_paths.append(extra_path)
                    seen_paths.add(extra_path.resolve())

        for path in resolved_paths:
            _load_benchmark_file_into_lists(path, full_texts, clause_texts)

        return cls.from_texts(
            full_texts,
            clause_texts,
            jaccard_threshold=jaccard_threshold,
        )

    def is_leaked(self, text: str) -> bool:
        norm = normalize_for_overlap(text)
        if not norm:
            return False
        if norm in self._exact_full_norms:
            return True
        for clause in self._clause_norms:
            if clause in norm:
                return True
        if len(norm) >= 12:
            for full_doc in self._exact_full_norms:
                if norm in full_doc:
                    return True
        is_unique, _ = self._dedup_index.check("benchmark", text)
        return not is_unique


def _load_benchmark_file_into_lists(
    path: Path,
    full_texts: list[str],
    clause_texts: list[str],
) -> None:
    content = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        for line in content.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if isinstance(row, dict):
                _collect_benchmark_row_texts(row, full_texts, clause_texts)
        return

    parsed = json.loads(content)
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                _collect_benchmark_row_texts(item, full_texts, clause_texts)
    elif isinstance(parsed, dict):
        for cap in parsed.get("captures", []):
            if isinstance(cap, dict):
                _collect_youth_capture_texts(cap, full_texts, clause_texts)
        media_credits = parsed.get("media_credits")
        if isinstance(media_credits, dict):
            _collect_youth_media_credits(media_credits, full_texts, clause_texts)
        clips = parsed.get("clips")
        if isinstance(clips, list):
            _collect_voice_fixture_clips(clips, full_texts, clause_texts)
        cases = parsed.get("cases")
        if isinstance(cases, list):
            for case_item in cases:
                if isinstance(case_item, dict):
                    _collect_benchmark_row_texts(case_item, full_texts, clause_texts)


def _collect_benchmark_row_texts(
    row: dict[str, Any],
    full_texts: list[str],
    clause_texts: list[str],
) -> None:
    for key in (
        "input_text",
        "text",
        "transcript",
        "ground_truth_transcript",
        "user_input",
        "raw_text",
        "clean_speech_script",
        "user_query",
        "description",
        "rubric",
    ):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            full_texts.append(val)
            if key in (
                "input_text",
                "text",
                "transcript",
                "ground_truth_transcript",
                "user_input",
                "raw_text",
                "clean_speech_script",
            ):
                for seg in re.split(r"[\n。！？!?；;]", val):
                    if len(normalize_for_overlap(seg)) >= 10:
                        clause_texts.append(seg)
    for list_key in ("expected_ground_truth",):
        items = row.get(list_key)
        if isinstance(items, list):
            clause_texts.extend(str(x) for x in items if isinstance(x, str))
    person_records = row.get("person_records")
    if isinstance(person_records, list):
        for pr in person_records:
            if isinstance(pr, dict) and isinstance(pr.get("content"), str):
                rec_text = pr["content"]
                full_texts.append(rec_text)
                for seg in re.split(r"[\n。！？!?；;]", rec_text):
                    # Strip leading HH:MM speaker prefix when indexing clauses
                    cleaned_seg = re.sub(r"^\s*\d{1,2}:\d{2}\s*[^:：]{1,10}[：:]\s*", "", seg)
                    for sub in cleaned_seg.split():
                        if len(normalize_for_overlap(sub)) >= 8:
                            clause_texts.append(sub)
    expected = row.get("expected")
    if isinstance(expected, dict):
        ref_gt = expected.get("reference_ground_truth")
        if isinstance(ref_gt, list):
            clause_texts.extend(str(x) for x in ref_gt if isinstance(x, str))


def _collect_voice_fixture_clips(
    clips: list[Any],
    full_texts: list[str],
    clause_texts: list[str],
) -> None:
    """Extract spoken transcripts and scenario descriptions from Simulator `VoiceFixtures/manifest.json`."""
    for clip in clips:
        if not isinstance(clip, dict):
            continue
        for key in ("ground_truth_transcript", "scenario"):
            val = clip.get(key)
            if isinstance(val, str) and val.strip():
                full_texts.append(val)
                if key == "ground_truth_transcript":
                    for seg in re.split(r"[\n。！？!?；;]", val):
                        if len(normalize_for_overlap(seg)) >= 10:
                            clause_texts.append(seg)
        ideal = clip.get("expected_ideal_split")
        if isinstance(ideal, dict):
            sfe = ideal.get("story_first_expectation")
            if isinstance(sfe, str) and sfe.strip():
                full_texts.append(sfe)
            per_p = ideal.get("per_person_expectations")
            if isinstance(per_p, dict):
                for p_exp in per_p.values():
                    if isinstance(p_exp, dict):
                        p_story = p_exp.get("primary_story")
                        if isinstance(p_story, str) and p_story.strip():
                            full_texts.append(p_story)
            recalls = ideal.get("expected_recalls")
            if isinstance(recalls, list):
                for rec in recalls:
                    if isinstance(rec, str) and rec.strip():
                        full_texts.append(rec)


def _collect_youth_capture_texts(
    cap: dict[str, Any],
    full_texts: list[str],
    clause_texts: list[str],
) -> None:
    for key in ("raw_text", "paired_back_text"):
        val = cap.get(key)
        if isinstance(val, str) and val.strip():
            full_texts.append(val)
            for seg in re.split(r"[\n，,。！？!?；;]", val):
                if len(normalize_for_overlap(seg)) >= 8:
                    clause_texts.append(seg)
    chat_lines = cap.get("raw_chat_lines")
    if isinstance(chat_lines, list):
        joined_parts: list[str] = []
        for item in chat_lines:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                msg_txt = item["text"].strip()
                if msg_txt:
                    joined_parts.append(msg_txt)
                    if len(normalize_for_overlap(msg_txt)) >= 8:
                        clause_texts.append(msg_txt)
            elif isinstance(item, str) and item.strip():
                joined_parts.append(item.strip())
                if len(normalize_for_overlap(item)) >= 8:
                    clause_texts.append(item.strip())
        if joined_parts:
            full_texts.append(" ".join(joined_parts))


def _collect_youth_media_credits(
    media_credits: dict[str, Any],
    full_texts: list[str],
    clause_texts: list[str],
) -> None:
    for cred in media_credits.values():
        if not isinstance(cred, dict):
            continue
        raw_title = cred.get("title")
        if isinstance(raw_title, str) and raw_title.strip():
            cleaned_title = re.sub(
                r"\s*\(Video Clip Poster\)\s*$", "", raw_title.strip(), flags=re.IGNORECASE
            )
            bare_title = cleaned_title.removeprefix("File:").strip()
            for variant in (raw_title.strip(), cleaned_title, bare_title, f"File:{bare_title}"):
                if variant:
                    full_texts.append(variant)
                    if len(normalize_for_overlap(variant)) >= 8:
                        clause_texts.append(variant)
        src_page = cred.get("source_page")
        if isinstance(src_page, str) and src_page.strip():
            unquoted = unquote(src_page.strip())
            full_texts.append(unquoted)
            if "/File:" in unquoted:
                file_slug = unquoted.split("/File:", 1)[1].strip()
                for variant in (file_slug, f"File:{file_slug}"):
                    full_texts.append(variant)
                    if len(normalize_for_overlap(variant)) >= 8:
                        clause_texts.append(variant)


def _extract_semantic_dedup_surface(
    candidate: PreArchiveCandidate,
    parsed_payload: Any,
    raw_output_text: str,
) -> str:
    """Extract pure semantic prose (never JSON schema field keys) for Gate 7 deduplication."""
    cand_surface = candidate.dedup_text()
    if cand_surface:
        return cand_surface

    parts: list[str] = []
    if isinstance(parsed_payload, ScreenshotParseOutput):
        parts.extend(
            [
                parsed_payload.visual_summary.strip(),
                parsed_payload.ocr_text.strip(),
                *(b.text.strip() for b in parsed_payload.bubbles if b.text.strip()),
                (parsed_payload.detected_location or "").strip(),
            ]
        )
    elif isinstance(parsed_payload, ExtractRecordOutput):
        for pj in parsed_payload.person_journals:
            j_prose = " ".join(
                s
                for s in (pj.person_mention.strip(), pj.card_title.strip(), pj.journal_body.strip())
                if s
            )
            if j_prose:
                parts.append(j_prose)
        for f in parsed_payload.facts:
            fact_prose = " ".join(
                s for s in (f.person_mention.strip(), f.title.strip(), f.content.strip()) if s
            )
            if fact_prose:
                parts.append(fact_prose)
        for p in parsed_payload.persons:
            if p.mention.strip():
                parts.append(p.mention.strip())
        if parsed_payload.suggest_new_person and parsed_payload.suggest_new_person.strip():
            parts.append(parsed_payload.suggest_new_person.strip())
    elif isinstance(parsed_payload, ConsolidateMemoryOutput):
        parts.extend([(parsed_payload.slot_key or "").strip(), parsed_payload.reason.strip()])
    elif isinstance(parsed_payload, SafetyClassifyOutput):
        parts.extend([str(parsed_payload.category).strip(), parsed_payload.rationale_code.strip()])
    elif isinstance(parsed_payload, str):
        parts.append(parsed_payload.strip())

    semantic = "\n".join(p for p in parts if p)
    if semantic:
        return semantic

    # Legitimate 0-fact negative photo (e.g. Silver tier): key by image SHA-256 so distinct photos
    # sharing directory prefixes don't collide while duplicate image paths still trigger Gate 7.
    if candidate.image_rel_path and candidate.image_rel_path.strip():
        return hashlib.sha256(candidate.image_rel_path.strip().encode()).hexdigest()
    return hashlib.sha256((candidate.candidate_id or raw_output_text.strip()).encode()).hexdigest()


def verify_labeled_sample(
    candidate: PreArchiveCandidate,
    raw_output_text: str,
    *,
    deduplicator: NgramDeduplicator | None = None,
    enforce_v2_gate8: bool | None = None,
) -> GateVerdict:
    """Enforce deterministic Python truth gates (Gates 1..8, Spec Section 5.1) sequentially."""
    # Gate 1: Frozen Pydantic Schema / T5 Text Length
    g1_ok, parsed_payload, g1_reasons = _verify_gate1_schema(candidate, raw_output_text)
    if not g1_ok or parsed_payload is None:
        return GateVerdict(
            passed=False,
            failed_gate="gate1_schema",
            failed_gate_index=1,
            reasons=g1_reasons,
        )

    # Gate 2: Render Ground-Truth Alignment for Synthetic Assets
    g2_reasons = _verify_gate2_render_gt(candidate, parsed_payload)
    if g2_reasons:
        return GateVerdict(
            passed=False,
            failed_gate="gate2_render_gt",
            failed_gate_index=2,
            reasons=g2_reasons,
        )

    # Gate 3: Right-Bubble Self-Fact Anti-Pollution
    g3_reasons = _verify_gate3_right_bubble(candidate, parsed_payload)
    if g3_reasons:
        return GateVerdict(
            passed=False,
            failed_gate="gate3_right_bubble",
            failed_gate_index=3,
            reasons=g3_reasons,
        )

    # Gate 4: person_id Whitelist, Disambiguation & Scoped Route Consistency
    g4_reasons = _verify_gate4_person_whitelist(candidate, parsed_payload)
    if g4_reasons:
        return GateVerdict(
            passed=False,
            failed_gate="gate4_person_whitelist",
            failed_gate_index=4,
            reasons=g4_reasons,
        )

    # Gate 5: LangExtract-Style Source & Pinyin Homophone Grounding
    g5_reasons = _verify_gate5_source_grounding(candidate, parsed_payload)
    if g5_reasons:
        return GateVerdict(
            passed=False,
            failed_gate="gate5_source_grounding",
            failed_gate_index=5,
            reasons=g5_reasons,
        )

    # Gate 6: Social Pleasantry & [0..K-1] Index Bounds
    g6_reasons = _verify_gate6_pleasantry_and_bounds(candidate, parsed_payload)
    if g6_reasons:
        return GateVerdict(
            passed=False,
            failed_gate="gate6_pleasantry_and_bounds",
            failed_gate_index=6,
            reasons=g6_reasons,
        )

    # Gate 8: Organ-1 v2 Journal Completeness, Cold-Start Tiering & Recurrence Ownership
    g8_reasons = _verify_gate8_v2_journal_and_recurrence(
        candidate,
        parsed_payload,
        enforce_v2_gate8=enforce_v2_gate8,
    )
    if g8_reasons:
        return GateVerdict(
            passed=False,
            failed_gate="gate8_v2_journal_and_recurrence",
            failed_gate_index=8,
            reasons=g8_reasons,
        )

    # Gate 7: NgramDeduplicator Anti-Template Entropy (< 0.72)
    if deduplicator is None:
        return GateVerdict(passed=True, max_ngram_jaccard=0.0, parsed_payload=parsed_payload)

    dedup_surface = _extract_semantic_dedup_surface(candidate, parsed_payload, raw_output_text)
    is_unique, max_sim = deduplicator.check_and_register(candidate.task_family, dedup_surface)
    if not is_unique:
        return GateVerdict(
            passed=False,
            failed_gate="gate7_ngram_dedup",
            failed_gate_index=7,
            reasons=[
                f"3-gram Jaccard {max_sim:.4f} >= threshold {deduplicator.threshold:.2f} in {candidate.task_family}"
            ],
            max_ngram_jaccard=max_sim,
        )

    return GateVerdict(passed=True, max_ngram_jaccard=max_sim, parsed_payload=parsed_payload)


def _verify_gate1_schema(
    candidate: PreArchiveCandidate,
    raw_output_text: str,
) -> tuple[
    bool,
    ScreenshotParseOutput
    | ExtractRecordOutput
    | ConsolidateMemoryOutput
    | SafetyClassifyOutput
    | str
    | None,
    list[str],
]:
    stripped = (raw_output_text or "").strip()
    if not stripped:
        return False, None, ["Empty model output"]

    target_task = candidate.resolved_target_task()

    if target_task == "summarize_thread":
        if "```" in stripped or "<think>" in stripped or "</think>" in stripped:
            return False, None, ["T5 summary must not contain markdown fences or <think> tags"]
        if stripped.startswith(("{", "[")):
            return False, None, ["T5 summary must be plain Chinese prose, not JSON-wrapped"]
        try:
            maybe_json = json.loads(stripped)
            if isinstance(maybe_json, (dict, list)):
                return False, None, ["T5 summary must not be a JSON object or array"]
        except ValueError:
            pass
        if _CJK_CHAR_RE.search(stripped) is None:
            return False, None, ["T5 summary must contain Chinese text"]
        if not (20 <= len(stripped) <= 250):
            return (
                False,
                None,
                [f"T5 summary length {len(stripped)} outside required [20, 250] chars"],
            )
        return True, stripped, []

    if stripped.startswith("```"):
        return False, None, ["JSON output must not be wrapped in markdown code fences"]

    try:
        if target_task == "parse_screenshot":
            parsed_shot = ScreenshotParseOutput.model_validate_json(stripped)
            if (
                candidate.task_family == "V1_chat_screenshot"
                and parsed_shot.image_kind != "chat_screenshot"
            ):
                return (
                    False,
                    None,
                    [
                        f"V1_chat_screenshot requires image_kind='chat_screenshot', got {parsed_shot.image_kind!r}"
                    ],
                )
            if candidate.task_family == "V2_lifestyle_photo":
                if parsed_shot.image_kind != "lifestyle_photo" or parsed_shot.bubbles:
                    return (
                        False,
                        None,
                        [
                            "V2_lifestyle_photo parse mode requires image_kind='lifestyle_photo' and empty bubbles"
                        ],
                    )
            if candidate.task_family == "V3_receipt_ticket":
                if (
                    parsed_shot.image_kind not in ("documentary_receipt", "ticket_stub")
                    or parsed_shot.bubbles
                ):
                    return (
                        False,
                        None,
                        [
                            "V3_receipt_ticket parse mode requires documentary_receipt/ticket_stub and empty bubbles"
                        ],
                    )
            return True, parsed_shot, []
        if target_task == "extract_record":
            return True, ExtractRecordOutput.model_validate_json(stripped), []
        if target_task == "consolidate_memory":
            return True, ConsolidateMemoryOutput.model_validate_json(stripped), []
        if target_task == "safety_classify":
            return True, SafetyClassifyOutput.model_validate_json(stripped), []
    except ValidationError as exc:
        return False, None, [f"Frozen Pydantic schema validation failed: {exc.errors()[0]['msg']}"]

    return False, None, [f"Unsupported target_task: {target_task}"]


def _extract_non_date_numbers(text: str) -> list[float]:
    without_dates = _DATE_SPAN_RE.sub(" ", (text or "").replace(",", ""))
    values: list[float] = []
    for m in _NUMBER_TOKEN_RE.finditer(without_dates):
        try:
            values.append(float(m.group(0)))
        except ValueError:
            continue
    colloquial = parse_colloquial_cny_amount(without_dates)
    if colloquial is not None:
        values.append(float(colloquial))
    try:
        cn_converted = cn2an.transform(without_dates, "cn2an")
    except ValueError:
        return values
    for m in _NUMBER_TOKEN_RE.finditer(cn_converted):
        values.append(float(m.group(0)))
    return values


def _parse_expected_amount(raw_val: Any) -> float | None:
    if raw_val is None:
        return None
    if isinstance(raw_val, (int, float)):
        return round(float(raw_val), 2)
    cleaned = str(raw_val).replace(",", "").replace("¥", "").replace("￥", "").strip()
    if not cleaned:
        return None
    try:
        return round(float(cleaned), 2)
    except ValueError:
        dec = parse_colloquial_cny_amount(str(raw_val))
        return round(float(dec), 2) if dec is not None else None


def _normalize_render_gt(
    raw_gt: RenderGroundTruth | ScreenshotParseOutput | dict[str, Any],
) -> dict[str, Any]:
    if isinstance(raw_gt, RenderGroundTruth):
        amt = (
            raw_gt.amount_cny
            if raw_gt.amount_cny is not None
            else _parse_expected_amount(raw_gt.amount)
        )
        counterparties = [
            p.strip()
            for p in (raw_gt.payee, raw_gt.payer, raw_gt.counterparty)
            if p and p.strip() and p.strip() not in ("我", "本人")
        ]
        return {
            "amount": amt,
            "date": raw_gt.date,
            "counterparties": counterparties,
            "location": raw_gt.location or raw_gt.merchant,
            "allergy_keywords": [k for k in raw_gt.allergy_keywords if k],
            "is_group_chat": raw_gt.is_group_chat,
            "bubbles": [(str(b.speaker), b.text) for b in raw_gt.bubbles],
            "expected_image_kind": raw_gt.expected_image_kind,
        }
    if isinstance(raw_gt, ScreenshotParseOutput):
        return {
            "amount": None,
            "date": raw_gt.detected_date,
            "counterparties": [],
            "location": raw_gt.detected_location,
            "allergy_keywords": [],
            "is_group_chat": raw_gt.is_group_chat,
            "bubbles": [(str(b.speaker), b.text) for b in raw_gt.bubbles],
            "expected_image_kind": raw_gt.image_kind,
        }
    amt = _parse_expected_amount(
        raw_gt.get("amount_cny") if raw_gt.get("amount_cny") is not None else raw_gt.get("amount")
    )
    counterparties = [
        str(raw_gt[k]).strip()
        for k in ("payee", "payer", "counterparty", "person_name")
        if raw_gt.get(k) and str(raw_gt[k]).strip() not in ("我", "本人")
    ]
    raw_bubbles = raw_gt.get("bubbles")
    bubbles: list[tuple[str, str]] = []
    if isinstance(raw_bubbles, list):
        for item in raw_bubbles:
            if isinstance(item, dict) and item.get("speaker") and item.get("text"):
                bubbles.append((str(item["speaker"]), str(item["text"])))
    raw_allergy = raw_gt.get("allergy_keywords") or raw_gt.get("taboo_keywords") or []
    if isinstance(raw_allergy, str):
        raw_allergy = [raw_allergy]
    return {
        "amount": amt,
        "date": raw_gt.get("date") or raw_gt.get("detected_date"),
        "counterparties": counterparties,
        "location": raw_gt.get("location") or raw_gt.get("venue") or raw_gt.get("merchant"),
        "allergy_keywords": [str(x) for x in raw_allergy if str(x).strip()],
        "is_group_chat": raw_gt.get("is_group_chat"),
        "bubbles": bubbles,
        "expected_image_kind": raw_gt.get("expected_image_kind") or raw_gt.get("image_kind"),
    }


def _verify_gate2_render_gt(
    candidate: PreArchiveCandidate,
    parsed_payload: Any,
) -> list[str]:
    if candidate.render_ground_truth is None:
        return []

    gt = _normalize_render_gt(candidate.render_ground_truth)
    reasons: list[str] = []

    if isinstance(parsed_payload, ScreenshotParseOutput):
        if gt["expected_image_kind"] and parsed_payload.image_kind != gt["expected_image_kind"]:
            reasons.append(
                f"image_kind {parsed_payload.image_kind!r} != rendered {gt['expected_image_kind']!r}"
            )
        if gt["is_group_chat"] is not None and parsed_payload.is_group_chat != bool(
            gt["is_group_chat"]
        ):
            reasons.append("is_group_chat mismatch against Playwright ground truth")
        expected_bubbles = [
            (spk, strip_wechat_quoted_blocks(txt).strip())
            for spk, txt in gt["bubbles"]
            if not is_system_noise_bubble(strip_wechat_quoted_blocks(txt).strip())
        ]
        if expected_bubbles:
            actual_bubbles = [
                (str(b.speaker), strip_wechat_quoted_blocks(b.text).strip())
                for b in parsed_payload.bubbles
                if not is_system_noise_bubble(strip_wechat_quoted_blocks(b.text).strip())
            ]
            if len(actual_bubbles) != len(expected_bubbles):
                reasons.append(
                    f"Bubble count {len(actual_bubbles)} != rendered ground truth {len(expected_bubbles)}"
                )
            else:
                for idx, ((exp_spk, exp_txt), (act_spk, act_txt)) in enumerate(
                    zip(expected_bubbles, actual_bubbles, strict=True)
                ):
                    if act_spk != exp_spk:
                        reasons.append(f"Bubble[{idx}] speaker {act_spk!r} != rendered {exp_spk!r}")
                    if normalize_for_overlap(act_txt) != normalize_for_overlap(exp_txt):
                        reasons.append(f"Bubble[{idx}] text mismatch against rendered truth")
        combined_shot = f"{parsed_payload.visual_summary} {parsed_payload.ocr_text}"
        if gt["amount"] is not None:
            nums = _extract_non_date_numbers(combined_shot)
            if not any(abs(n - gt["amount"]) < 0.01 for n in nums):
                reasons.append(f"Rendered amount {gt['amount']} missing in ScreenshotParseOutput")
        if gt["date"]:
            if parsed_payload.detected_date != gt["date"] and gt["date"] not in combined_shot:
                reasons.append(f"Rendered date {gt['date']} missing or mismatched")
        return reasons

    if isinstance(parsed_payload, ExtractRecordOutput):
        has_critical_gt = any(
            [
                gt["amount"] is not None,
                bool(gt["date"]),
                bool(gt["counterparties"]),
                bool(gt["allergy_keywords"]),
            ]
        )
        if has_critical_gt and not parsed_payload.facts:
            return ["Rendered receipt/asset has critical ground truth but 0 facts were extracted"]

        all_fact_text = " ".join(f"{f.title} {f.content}" for f in parsed_payload.facts)
        if gt["amount"] is not None:
            nums = _extract_non_date_numbers(all_fact_text)
            if not any(abs(n - gt["amount"]) < 0.01 for n in nums):
                reasons.append(
                    f"Extracted facts conflict with or miss rendered amount {gt['amount']}"
                )
        if gt["date"]:
            exp_date = str(gt["date"])
            conflicting_dates = [
                f.trigger_date
                for f in parsed_payload.facts
                if f.trigger_date is not None and f.trigger_date != exp_date
            ]
            if conflicting_dates:
                reasons.append(
                    f"Extracted trigger_date {conflicting_dates[0]!r} conflicts with rendered {exp_date!r}"
                )
            date_present = any(
                f.trigger_date == exp_date or exp_date in f.content or exp_date in f.title
                for f in parsed_payload.facts
            )
            if not date_present:
                reasons.append(f"Rendered date {exp_date!r} missing from extracted facts")

        known_by_id: dict[UUID, KnownPersonRef] = {
            kp.person_id: kp for kp in candidate.known_persons
        }
        mentioned_surface = " ".join(
            [
                all_fact_text,
                *(p.mention for p in parsed_payload.persons),
                *(f.person_mention for f in parsed_payload.facts),
                *(
                    kp.display_name
                    for f in parsed_payload.facts
                    if f.person_id in known_by_id
                    for kp in [known_by_id[f.person_id]]
                ),
            ]
        )
        for party in gt["counterparties"]:
            if party not in mentioned_surface:
                reasons.append(f"Rendered counterparty {party!r} missing from extracted output")

        for kw in gt["allergy_keywords"]:
            if kw not in all_fact_text:
                reasons.append(f"Rendered allergy/remark keyword {kw!r} missing from facts")

    return reasons


def _extract_content_tokens(text: str, person_names: set[str]) -> list[str]:
    tokens: list[str] = []
    for raw_tok in rjieba.cut(text or ""):
        tok = normalize_for_overlap(raw_tok)
        if not tok or tok in _FACT_STOPWORDS or tok in person_names:
            continue
        if len(tok) >= 2 or tok in _SINGLE_CHAR_DIET_TOKENS:
            tokens.append(tok)
    return tokens


def _filter_self_declarative_clauses(self_lines: Sequence[str]) -> list[str]:
    """Keep declarative user self-statements while stripping second-person questions (`你有什么忌口吗？`)."""
    kept: list[str] = []
    for line in self_lines:
        for m in _CLAUSE_SPLIT_KEEP_RE.finditer(line):
            clause = m.group(0).strip()
            if not clause:
                continue
            is_second_person_q = (
                _SECOND_PERSON_PRONOUN_RE.search(clause) is not None
                and _INTERROGATIVE_CUE_RE.search(clause) is not None
                and _FIRST_PERSON_SELF_TRAIT_RE.search(clause) is None
            )
            if not is_second_person_q:
                kept.append(clause)
    return kept


_XML_BUBBLE_TAG_RE = re.compile(
    r"<bubble\b(?P<attrs>[^>]*)>(?P<text>[\s\S]*?)</bubble>",
    re.IGNORECASE,
)
_XML_SIDE_ATTR_RE = re.compile(r'\bside\s*=\s*["\'](?P<val>[^"\']+)["\']', re.IGNORECASE)
_XML_SPEAKER_ATTR_RE = re.compile(r'\bspeaker\s*=\s*["\'](?P<val>[^"\']+)["\']', re.IGNORECASE)
_GENERIC_SELF_MODIFIER_TOKENS = frozenset(
    {
        "严重",
        "一点",
        "半点",
        "一口",
        "平时",
        "自己",
        "本人",
        "点菜",
        "点单",
        "口味",
        "喜好",
        "安排",
        "随便",
        "都行",
        "不过",
        "而且",
        "不用",
        "迁就",
        "虽然",
        "听你",
        "按你",
        "按他",
        "按她",
        "馆子",
        "那边",
        "这边",
    }
)
_PINYIN_INITIAL_RE = re.compile(r"^(?:zh|ch|sh|[bpmfdtnlgkhjqxrzcsyw])")


def _extract_dialogue_self_and_other_lines(text: str) -> tuple[list[str], list[str]]:
    """Extract `(self_lines, other_lines)` across bracketed, WeChat header, colon, and `<bubble>` XML formats."""
    self_lines: list[str] = []
    other_lines: list[str] = []
    raw = text or ""

    xml_matches = list(_XML_BUBBLE_TAG_RE.finditer(raw))
    if xml_matches:
        for m_xml in xml_matches:
            attrs = m_xml.group("attrs") or ""
            body = strip_wechat_quoted_blocks(m_xml.group("text") or "").strip()
            if not body or is_system_noise_bubble(body):
                continue
            m_side = _XML_SIDE_ATTR_RE.search(attrs)
            side_val = m_side.group("val").strip().lower() if m_side else ""
            m_spk = _XML_SPEAKER_ATTR_RE.search(attrs)
            spk_val = m_spk.group("val").strip().lower() if m_spk else ""
            spk_tail = spk_val.split(":", 1)[-1].strip() if ":" in spk_val else spk_val
            is_self = (
                side_val == "right"
                or spk_val.startswith("self:")
                or spk_tail in {"我", "本人", "自己", "me", "self"}
            )
            if is_self:
                self_lines.append(body)
            else:
                other_lines.append(body)
        return self_lines, other_lines

    chat_msgs = extract_chat_card_messages(raw)
    self_lines = [str(m["text"]) for m in chat_msgs if m.get("sender") == "me" and m.get("text")]
    other_lines = [str(m["text"]) for m in chat_msgs if m.get("sender") != "me" and m.get("text")]
    return self_lines, other_lines


def _extract_self_exclusive_trait_tokens(
    self_declarative: Sequence[str],
    other_joined: str,
    person_names: set[str],
) -> set[str]:
    """Return specific allergen/dietary tokens appearing inside right-bubble self-trait clauses and absent from left bubbles."""
    trait_clauses = [
        clause
        for clause in self_declarative
        if _SELF_TRAIT_MARKER_RE.search(clause) is not None
        or _FIRST_PERSON_SELF_TRAIT_RE.search(clause) is not None
    ]
    if not trait_clauses:
        return set()
    stripped = _SELF_TRAIT_MARKER_RE.sub(" ", " ".join(trait_clauses))
    tokens: set[str] = set()
    for tok in _extract_content_tokens(stripped, person_names):
        if tok in _GENERIC_SELF_MODIFIER_TOKENS or tok in other_joined:
            continue
        # Exclude long venue/street names from allergen token set while keeping food/allergen terms
        if len(tok) <= 4:
            tokens.add(tok)
    return tokens


def _verify_gate3_right_bubble(
    candidate: PreArchiveCandidate,
    parsed_payload: Any,
) -> list[str]:
    if not isinstance(parsed_payload, ExtractRecordOutput):
        return []

    reasons: list[str] = []
    for idx, fact in enumerate(parsed_payload.facts):
        if not is_allowed_for_speaker(fact.source_speaker, fact.fact_type, content=fact.content):
            reasons.append(
                f"Fact[{idx}] violates right-bubble rule: source_speaker={fact.source_speaker!r} "
                f"cannot emit fact_type={fact.fact_type!r}"
            )
    if reasons:
        return reasons

    # Detect sneaky subject-object inversion where right-bubble user traits are falsely tagged as friend's
    self_lines, other_lines = _extract_dialogue_self_and_other_lines(candidate.input_text)

    if candidate.render_ground_truth is not None:
        gt = _normalize_render_gt(candidate.render_ground_truth)
        for spk, txt in gt["bubbles"]:
            if spk == str(SourceSpeaker.USER_SELF):
                self_lines.append(txt)
            else:
                other_lines.append(txt)

    if candidate.caption_text.strip():
        other_lines.append(candidate.caption_text.strip())
    if candidate.ocr_ground_truth_text.strip():
        other_lines.append(candidate.ocr_ground_truth_text.strip())

    self_declarative = _filter_self_declarative_clauses(self_lines)
    if not self_declarative:
        return []

    self_joined = normalize_for_overlap(" ".join(self_declarative))
    other_joined = normalize_for_overlap(" ".join(other_lines))

    person_names: set[str] = set()
    for kp in candidate.known_persons:
        person_names.add(normalize_for_overlap(kp.display_name))
        for alias in kp.aliases:
            person_names.add(normalize_for_overlap(alias))

    self_trait_tokens = _extract_self_exclusive_trait_tokens(
        self_declarative,
        other_joined,
        person_names,
    )

    for idx, fact in enumerate(parsed_payload.facts):
        if (
            fact.fact_type is not FactType.PROMISE
            and fact.person_mention.strip() in _SELF_PRONOUN_MENTIONS
        ):
            reasons.append(
                f"Fact[{idx}] non-promise fact_type={fact.fact_type.value!r} cannot target self person_mention={fact.person_mention!r}"
            )
            break
        if fact.fact_type is FactType.PROMISE:
            continue
        fact_text = f"{fact.title} {fact.content}"
        norm_fact_text = normalize_for_overlap(fact_text)
        for trait_tok in self_trait_tokens:
            if trait_tok in norm_fact_text:
                reasons.append(
                    f"Fact[{idx}] leaks right-bubble self-allergen/trait token {trait_tok!r} into friend fact"
                )
                break
        if reasons:
            break

        non_marker_tokens = _extract_content_tokens(
            _SELF_TRAIT_MARKER_RE.sub(" ", fact_text), person_names
        )
        nm_in_self = sum(1 for tok in non_marker_tokens if tok in self_joined)
        nm_in_other = sum(1 for tok in non_marker_tokens if tok in other_joined)
        friend_anchored_only = nm_in_other > nm_in_self and nm_in_self == 0

        trait_markers = {m.group(0) for m in _SELF_TRAIT_MARKER_RE.finditer(fact_text)}
        if not friend_anchored_only:
            for marker in trait_markers:
                norm_marker = normalize_for_overlap(marker)
                if norm_marker in self_joined and norm_marker not in other_joined:
                    reasons.append(
                        f"Fact[{idx}] misattributes right-bubble self trait marker {marker!r} to friend"
                    )
                    break
        if reasons:
            break

        if fact.fact_type in (
            FactType.TABOO,
            FactType.PREFERENCE,
            FactType.WISH,
            FactType.NOTE,
            FactType.EVENT,
        ):
            fact_tokens = _extract_content_tokens(fact_text, person_names)
            if fact_tokens:
                in_self = sum(1 for tok in fact_tokens if tok in self_joined)
                in_other = sum(1 for tok in fact_tokens if tok in other_joined)
                if (in_self > 0 and in_other == 0) or (
                    len(fact_tokens) >= 2 and in_self >= 2 and in_self > in_other
                ):
                    reasons.append(
                        f"Fact[{idx}] content tokens originate from [RIGHT_BUBBLE/我], not target person"
                    )
                    break

    if not reasons:
        for j_idx, pj in enumerate(parsed_payload.person_journals):
            j_body = pj.journal_body or ""
            norm_j_body = normalize_for_overlap(j_body)
            for trait_tok in self_trait_tokens:
                if trait_tok in norm_j_body:
                    reasons.append(
                        f"person_journals[{j_idx}] leaks right-bubble self-allergen/trait token {trait_tok!r}"
                    )
                    break
            if reasons:
                break
            if self_trait_tokens and _FIRST_PERSON_SELF_TRAIT_RE.search(j_body) is not None:
                reasons.append(
                    f"person_journals[{j_idx}] leaks first-person self-allergy clause from right bubble"
                )
                break
            for m_obj in _SELF_TRAIT_MARKER_RE.finditer(j_body):
                norm_m = normalize_for_overlap(m_obj.group(0))
                if norm_m in self_joined and norm_m not in other_joined:
                    reasons.append(
                        f"person_journals[{j_idx}] leaks right-bubble self trait marker {m_obj.group(0)!r}"
                    )
                    break
            if reasons:
                break

    return reasons


def _verify_gate4_person_whitelist(
    candidate: PreArchiveCandidate,
    parsed_payload: Any,
) -> list[str]:
    if not isinstance(parsed_payload, ExtractRecordOutput):
        return []

    reasons: list[str] = []
    allowed_uuids: set[UUID] = {kp.person_id for kp in candidate.known_persons}
    if candidate.scoped_person_id is not None:
        allowed_uuids.add(candidate.scoped_person_id)

    for idx, p in enumerate(parsed_payload.persons):
        if p.matched_person_id is not None and p.matched_person_id not in allowed_uuids:
            reasons.append(
                f"persons[{idx}].matched_person_id {p.matched_person_id} not in known_persons whitelist"
            )
        if p.is_new_person and p.matched_person_id is not None:
            reasons.append(f"persons[{idx}] has is_new_person=True with non-null matched_person_id")
        for cid in p.candidate_person_ids:
            if cid not in allowed_uuids:
                reasons.append(
                    f"persons[{idx}].candidate_person_ids entry {cid} not in known_persons whitelist"
                )

    for idx, f in enumerate(parsed_payload.facts):
        if f.person_id is not None and f.person_id not in allowed_uuids:
            reasons.append(f"facts[{idx}].person_id {f.person_id} not in known_persons whitelist")

    if reasons:
        return reasons

    # Duplicate-name / homonym disambiguation consistency
    if candidate.requires_disambiguation_hint:
        if not parsed_payload.needs_disambiguation:
            reasons.append(
                "Candidate requires_disambiguation_hint=True but needs_disambiguation=False"
            )
            return reasons
        if (
            parsed_payload.suggest_new_person
            or parsed_payload.suggest_new_persons
            or any(p.is_new_person for p in parsed_payload.persons)
        ):
            reasons.append(
                "Homonym disambiguation candidate must populate candidate_person_ids, not suggest_new_person or is_new_person"
            )
            return reasons
        if len(parsed_payload.persons) > 1:
            reasons.append(
                "Homonym disambiguation candidate must only emit the ambiguous contact entry, not extra background persons"
            )
            return reasons
        if not any(
            len(p.candidate_person_ids) >= 2 and p.matched_person_id is None and not p.is_new_person
            for p in parsed_payload.persons
        ):
            reasons.append(
                "Candidate requires_disambiguation_hint=True must include persons[] entry with >=2 candidate_person_ids"
            )
            return reasons
        if any(f.person_id is not None for f in parsed_payload.facts):
            reasons.append(
                "Candidate requires_disambiguation_hint=True must keep facts[].person_id=None until user disambiguates"
            )
            return reasons

    if candidate.scoped_person_id is None and len(candidate.known_persons) >= 2:
        name_to_ids: dict[str, set[UUID]] = defaultdict(set)
        for kp in candidate.known_persons:
            for nm in (kp.display_name, *kp.aliases):
                clean_nm = nm.strip().lower()
                if clean_nm:
                    name_to_ids[clean_nm].add(kp.person_id)
        mentioned_names = [
            *(p.mention.strip().lower() for p in parsed_payload.persons),
            *(f.person_mention.strip().lower() for f in parsed_payload.facts),
        ]
        for nm in mentioned_names:
            if nm and len(name_to_ids.get(nm, ())) >= 2 and not parsed_payload.needs_disambiguation:
                reasons.append(
                    f"Ambiguous duplicate contact name {nm!r} requires needs_disambiguation=True"
                )
                return reasons

    # Scoped route_mode="current" lock check when no external contact is named
    if candidate.route_mode == "current" and candidate.scoped_person_id is not None:
        source_pool = candidate.all_grounding_text()
        external_named = False
        for kp in candidate.known_persons:
            if kp.person_id == candidate.scoped_person_id:
                continue
            if _is_person_anchored_in_source([kp.display_name, *kp.aliases], source_pool):
                external_named = True
                break
        if not external_named and parsed_payload.suggest_new_person is None:
            if parsed_payload.needs_disambiguation:
                reasons.append(
                    "Scoped route_mode='current' with no external person must set needs_disambiguation=False"
                )
            for idx, f in enumerate(parsed_payload.facts):
                if f.person_id != candidate.scoped_person_id:
                    reasons.append(
                        f"Scoped route_mode='current' fact[{idx}] hijacked to {f.person_id} instead of {candidate.scoped_person_id}"
                    )
            for idx, p in enumerate(parsed_payload.persons):
                if p.matched_person_id != candidate.scoped_person_id:
                    reasons.append(
                        f"Scoped route_mode='current' person[{idx}] hijacked to {p.matched_person_id}"
                    )

    return reasons


def _fuzzy_asr_syllable(syl: str) -> str:
    s = syl.lower()
    for retro, flat in (("zh", "z"), ("ch", "c"), ("sh", "s")):
        if s.startswith(retro):
            s = flat + s[2:]
            break
    if s.endswith("ing"):
        s = s[:-3] + "in"
    elif s.endswith("eng"):
        s = s[:-3] + "en"
    elif s.endswith("ang"):
        s = s[:-3] + "an"
    return s


def _pinyin_rime(syl: str) -> str:
    return _PINYIN_INITIAL_RE.sub("", syl.lower())


def _cjk_pinyin_sets(cjk_str: str) -> list[set[str]]:
    raw = pypinyin.pinyin(cjk_str, style=pypinyin.Style.NORMAL, heteronym=True)
    return [{s.lower() for s in group if s} for group in raw]


def _is_person_anchored_in_source(candidate_names: Sequence[str], source_pool: str) -> bool:
    if not source_pool:
        return False
    lowered_pool = source_pool.lower()
    for name in candidate_names:
        clean = (name or "").strip()
        if not clean:
            continue
        if clean.lower() in lowered_pool:
            return True

    cjk_runs = _CJK_RUN_RE.findall(source_pool)
    if not cjk_runs:
        return False
    run_pinyins = [(run, _cjk_pinyin_sets(run)) for run in cjk_runs]

    for name in candidate_names:
        cjk_only = "".join(_CJK_RUN_RE.findall(name or ""))
        name_len = len(cjk_only)
        if name_len < 2:
            continue
        target_py = _cjk_pinyin_sets(cjk_only)
        target_fuzzy = [{_fuzzy_asr_syllable(s) for s in group} for group in target_py]
        target_surname_rimes = {_pinyin_rime(s) for s in target_fuzzy[0] if _pinyin_rime(s)}

        for run_str, run_py in run_pinyins:
            if len(run_str) < name_len:
                continue
            for start in range(len(run_str) - name_len + 1):
                win_py = run_py[start : start + name_len]
                # 1. Exact tone-agnostic pinyin syllable sequence match (e.g. 陈宇 <-> 陈屿)
                if all(bool(win_py[k] & target_py[k]) for k in range(name_len)):
                    return True
                # 2. Near-homophone retroflex/nasal match when >=1 syllable matches literally or exact pinyin
                win_str = run_str[start : start + name_len]
                has_strong_syllable_anchor = any(
                    win_str[k] == cjk_only[k] or bool(win_py[k] & target_py[k])
                    for k in range(name_len)
                )
                if has_strong_syllable_anchor and all(
                    bool({_fuzzy_asr_syllable(s) for s in win_py[k]} & target_fuzzy[k])
                    for k in range(name_len)
                ):
                    return True
                # 3. 3+ char name single-syllable ASR corruption requiring surname phonetic anchor
                #    (matches 沈予安->沈玥安, 周予安->周余安, 温嘉树->人家数 [en==en],
                #     while blocking same-given-name distractors 谢知微 on 韓志偉 and 韩嘉树 on 人家数!)
                if name_len >= 3:
                    exact_pos_matches = sum(
                        1
                        for k in range(name_len)
                        if win_str[k] == cjk_only[k] or bool(win_py[k] & target_py[k])
                    )
                    if exact_pos_matches >= name_len - 1:
                        win_surname_fuzzy = {_fuzzy_asr_syllable(s) for s in win_py[0]}
                        win_surname_rimes = {
                            _pinyin_rime(s) for s in win_surname_fuzzy if _pinyin_rime(s)
                        }
                        given_exact = all(
                            win_str[k] == cjk_only[k] or bool(win_py[k] & target_py[k])
                            for k in range(1, name_len)
                        )
                        surname_anchored = (
                            win_str[0] == cjk_only[0]
                            or bool(win_surname_fuzzy & target_fuzzy[0])
                            or (given_exact and bool(win_surname_rimes & target_surname_rimes))
                        )
                        if surname_anchored:
                            return True
    return False


def _is_unanchored_pleasantry(text: str) -> bool:
    if not text:
        return False
    return (
        _PLEASANTRY_CUE_RE.search(text) is not None
        and _CONCRETE_SCHEDULE_CUE_RE.search(text) is None
    )


def _verify_gate5_source_grounding(
    candidate: PreArchiveCandidate,
    parsed_payload: Any,
) -> list[str]:
    if not isinstance(parsed_payload, ExtractRecordOutput):
        return []

    source_pool = candidate.all_grounding_text()
    # Pure uncaptioned image without OCR text relies on visual pixel content
    if not source_pool.strip() and candidate.image_rel_path is not None:
        return []

    reasons: list[str] = []
    known_by_id: dict[UUID, KnownPersonRef] = {kp.person_id: kp for kp in candidate.known_persons}

    def _resolve_surface_variants(mention: str, bound_id: UUID | None) -> list[str]:
        variants = [mention]
        if bound_id is not None and bound_id in known_by_id:
            kp = known_by_id[bound_id]
            variants.extend([kp.display_name, *kp.aliases])
        for kp in candidate.known_persons:
            if mention in (kp.display_name, *kp.aliases):
                variants.extend([kp.display_name, *kp.aliases])
        return variants

    def _is_implicit_allowed(mention: str, bound_id: UUID | None) -> bool:
        clean_m = mention.strip()
        if clean_m in {"我", "本人", "自己", "对方", "群成员"}:
            return True
        if candidate.route_mode == "current" and candidate.scoped_person_id is not None:
            if bound_id == candidate.scoped_person_id:
                return True
            scoped_kp = known_by_id.get(candidate.scoped_person_id)
            if scoped_kp and clean_m in (
                scoped_kp.display_name,
                *scoped_kp.aliases,
                "他",
                "她",
                "TA",
                "ta",
            ):
                return True
        return False

    person_anchor_parts = [source_pool]
    if candidate.clean_speech_script and candidate.clean_speech_script.strip():
        person_anchor_parts.append(candidate.clean_speech_script.strip())
    if candidate.extra_meta.get("reconstructed_from_v1_hf") is True:
        exp_new_v1 = candidate.extra_meta.get("expects_new_person")
        if isinstance(exp_new_v1, str) and exp_new_v1.strip():
            person_anchor_parts.append(exp_new_v1.strip())
        raw_v1_ids = candidate.extra_meta.get("v1_bound_person_ids")
        if isinstance(raw_v1_ids, list):
            v1_id_set = {str(x).strip() for x in raw_v1_ids if str(x).strip()}
            for kp in candidate.known_persons:
                if str(kp.person_id) in v1_id_set:
                    person_anchor_parts.append(kp.display_name)
    person_anchor_pool = "\n".join(p for p in person_anchor_parts if p)

    for idx, p in enumerate(parsed_payload.persons):
        if _is_implicit_allowed(p.mention, p.matched_person_id):
            continue
        variants = _resolve_surface_variants(p.mention, p.matched_person_id)
        if not _is_person_anchored_in_source(variants, person_anchor_pool):
            reasons.append(
                f"persons[{idx}].mention {p.mention!r} lacks literal or pypinyin anchor in input"
            )

    for idx, f in enumerate(parsed_payload.facts):
        if _is_implicit_allowed(f.person_mention, f.person_id):
            continue
        variants = _resolve_surface_variants(f.person_mention, f.person_id)
        if not _is_person_anchored_in_source(variants, person_anchor_pool):
            reasons.append(
                f"facts[{idx}].person_mention {f.person_mention!r} lacks literal or pypinyin anchor in input"
            )

    if parsed_payload.suggest_new_person:
        if not _is_person_anchored_in_source(
            [parsed_payload.suggest_new_person], person_anchor_pool
        ):
            reasons.append(
                f"suggest_new_person {parsed_payload.suggest_new_person!r} lacks anchor in input"
            )

    if reasons:
        return reasons

    # Key numeric grounding (catches fabricated amounts/quantities >= 10 on text-only or synthetic-GT rows;
    # real/reconstructed V2/V3 photos without render_ground_truth carry visual pixel numbers not in caption)
    if not (candidate.image_rel_path is not None and candidate.render_ground_truth is None):
        anchored_numbers = _extract_non_date_numbers(f"{source_pool} {candidate.current_date}")
        for idx, f in enumerate(parsed_payload.facts):
            fact_nums = _extract_non_date_numbers(f"{f.title} {f.content}")
            for num in fact_nums:
                if num < 10 and float(num).is_integer():
                    continue
                if not any(abs(num - anc) < 0.01 for anc in anchored_numbers):
                    reasons.append(
                        f"facts[{idx}] contains unanchored numeric value {num:g} not grounded in source"
                    )
                    break

    # Key date grounding (defer pleasantry trigger_date rejection to Gate 6)
    is_pleas = candidate.is_pleasantry or _is_unanchored_pleasantry(source_pool)
    has_temporal_cue = _TEMPORAL_CUE_RE.search(source_pool) is not None
    for idx, f in enumerate(parsed_payload.facts):
        if f.trigger_date is None:
            continue
        if is_pleas and f.fact_type in (FactType.PROMISE, FactType.DATE):
            continue
        if not has_temporal_cue and candidate.image_rel_path is None:
            reasons.append(
                f"facts[{idx}].trigger_date {f.trigger_date!r} fabricated with zero temporal cue in input"
            )

    return reasons


def _verify_gate6_pleasantry_and_bounds(
    candidate: PreArchiveCandidate,
    parsed_payload: Any,
) -> list[str]:
    reasons: list[str] = []

    if isinstance(parsed_payload, ExtractRecordOutput):
        source_pool = candidate.all_grounding_text()
        if candidate.is_pleasantry or _is_unanchored_pleasantry(source_pool):
            for idx, f in enumerate(parsed_payload.facts):
                if f.fact_type in (FactType.PROMISE, FactType.DATE) and f.trigger_date is not None:
                    reasons.append(
                        f"Social pleasantry must not emit {f.fact_type} with trigger_date={f.trigger_date!r} (fact[{idx}])"
                    )
        return reasons

    if isinstance(parsed_payload, ConsolidateMemoryOutput):
        k_count = candidate.resolve_existing_facts_count()
        for idx in parsed_payload.superseded_indices:
            if idx < 0 or idx >= k_count:
                reasons.append(
                    f"superseded_indices entry {idx} out of valid range [0..{k_count - 1}]"
                )
        for idx in parsed_payload.dietary_conflict_indices:
            if idx < 0 or idx >= k_count:
                reasons.append(
                    f"dietary_conflict_indices entry {idx} out of valid range [0..{k_count - 1}]"
                )
        if parsed_payload.action == "supersede" and not parsed_payload.superseded_indices:
            reasons.append("action='supersede' requires at least one superseded_indices entry")
        if parsed_payload.action in ("add", "noop_duplicate") and (
            parsed_payload.superseded_indices or parsed_payload.dietary_conflict_indices
        ):
            reasons.append(
                f"action={parsed_payload.action!r} must have empty superseded_indices and dietary_conflict_indices"
            )
        if candidate.requires_dietary_conflict_hold:
            if (
                parsed_payload.action != "conflict_hold"
                or not parsed_payload.dietary_conflict_indices
            ):
                reasons.append(
                    "Dietary safety reversal requires action='conflict_hold' and non-empty dietary_conflict_indices"
                )

    return reasons


_FORBIDDEN_LEGACY_SILVER_TERM = "\u94f6\u76fe"
_SELF_PRONOUN_MENTIONS = frozenset({"我", "本人", "自己", "用户", "记录者", "丘比特"})
_PHANTOM_BYSTANDER_EXACT = frozenset(
    {
        "老板",
        "店老板",
        "摊主",
        "店主",
        "烧烤老板",
        "烧烤摊老板",
        "砂锅摊老板",
        "夜宵摊老板",
        "面馆老板",
        "花店老板",
        "服务员",
        "店员",
        "咖啡师",
        "前台",
        "民宿前台",
        "外卖小哥",
        "外卖员",
        "外卖骑手",
        "骑手",
        "快递员",
        "司机",
        "网约车司机",
        "出租车司机",
        "代驾司机",
        "主唱",
        "驻唱歌手",
        "街头艺人",
        "未知人物",
        "某人",
        "路人",
        "朋友",
        "同事",
        "对方",
        "人家",
    }
)


def _is_valid_iso_calendar_date(raw_date: str | None) -> bool:
    if not raw_date or not isinstance(raw_date, str):
        return False
    cleaned = raw_date.strip()
    if len(cleaned) != 10:
        return False
    try:
        dt.date.fromisoformat(cleaned)
    except ValueError:
        return False
    return True


def _is_phantom_bystander_or_possessive(
    mention: str,
    *,
    extra_forbidden: frozenset[str] = frozenset(),
    known_names_lower: frozenset[str] = frozenset(),
) -> bool:
    clean = (mention or "").strip()
    if not clean:
        return False
    low = clean.lower()
    if low in known_names_lower:
        return False
    if low in extra_forbidden or clean in _PHANTOM_BYSTANDER_EXACT:
        return True
    if clean.endswith("的主人") or clean.endswith("的老板") or clean.endswith("的店员"):
        return True
    return False


def _canonical_person_token(
    mention: str,
    person_id: UUID | None,
    *,
    known_by_id: dict[UUID, KnownPersonRef],
    alias_to_canon: dict[str, str],
) -> str:
    if person_id is not None and person_id in known_by_id:
        return f"id:{person_id}"
    clean = (mention or "").strip().lower()
    if not clean:
        return ""
    return alias_to_canon.get(clean, f"name:{clean}")


def _verify_gate8_v2_journal_and_recurrence(
    candidate: PreArchiveCandidate,
    parsed_payload: Any,
    *,
    enforce_v2_gate8: bool | None = None,
) -> list[str]:
    """Enforce Spec §5.1 Gate 8: cross-person yearly anti-bleed, reminder anchors, journals & tiers."""
    if enforce_v2_gate8 is False or not isinstance(parsed_payload, ExtractRecordOutput):
        return []

    require_v2_journals = (
        True
        if enforce_v2_gate8 is True
        else (
            candidate.task_family == "T6_multiperson_colloquial_journal"
            or candidate.extra_meta.get("schema_version") == "v2"
            or candidate.extra_meta.get("enforce_v2_gate8") is True
        )
    )

    reasons: list[str] = []

    # Crisis hard-invariant: crisis / violence_victim outputs must clear facts & person_journals
    if parsed_payload.crisis_flag or parsed_payload.safety_flag in (
        SafetyCategory.CRISIS,
        SafetyCategory.VIOLENCE_VICTIM,
    ):
        if parsed_payload.facts or parsed_payload.person_journals:
            reasons.append("Crisis output must emit empty facts=[] and person_journals=[]")
        return reasons

    # Global ban on legacy silver term across all output strings (including singular suggest_new_person)
    all_output_strings: list[str] = [
        *(p.mention for p in parsed_payload.persons),
        *(p.suggested_role_tag for p in parsed_payload.persons),
        parsed_payload.suggest_new_person or "",
        *(parsed_payload.suggest_new_persons),
        *(pj.person_mention for pj in parsed_payload.person_journals),
        *(pj.card_title for pj in parsed_payload.person_journals),
        *(pj.journal_body for pj in parsed_payload.person_journals),
        *(f.person_mention for f in parsed_payload.facts),
        *(f.title for f in parsed_payload.facts),
        *(f.content for f in parsed_payload.facts),
    ]
    if any(_FORBIDDEN_LEGACY_SILVER_TERM in (s or "") for s in all_output_strings):
        reasons.append("Forbidden legacy silver term detected; must use canonical '银箭'")

    known_by_id: dict[UUID, KnownPersonRef] = {kp.person_id: kp for kp in candidate.known_persons}
    alias_to_canon: dict[str, str] = {}
    known_names_lower_set: set[str] = set()
    for kp in candidate.known_persons:
        canon_val = f"id:{kp.person_id}"
        for nm in (kp.display_name, *kp.aliases):
            clean_nm = nm.strip().lower()
            if clean_nm:
                alias_to_canon[clean_nm] = canon_val
                known_names_lower_set.add(clean_nm)
    known_names_lower = frozenset(known_names_lower_set)
    allow_speech_homophone = bool((candidate.clean_speech_script or "").strip())

    # Phantom bystander / possessive descriptor guard (including singular suggest_new_person)
    raw_forbidden_meta = candidate.extra_meta.get("forbidden_phantom_mentions") or []
    extra_forbidden = frozenset(
        str(x).strip().lower() for x in raw_forbidden_meta if str(x).strip()
    )
    if require_v2_journals or extra_forbidden:
        for idx, p in enumerate(parsed_payload.persons):
            if _is_phantom_bystander_or_possessive(
                p.mention,
                extra_forbidden=extra_forbidden,
                known_names_lower=known_names_lower,
            ):
                reasons.append(
                    f"persons[{idx}].mention {p.mention!r} is a forbidden bystander/possessive descriptor"
                )
        if parsed_payload.suggest_new_person and _is_phantom_bystander_or_possessive(
            parsed_payload.suggest_new_person,
            extra_forbidden=extra_forbidden,
            known_names_lower=known_names_lower,
        ):
            reasons.append(
                f"suggest_new_person {parsed_payload.suggest_new_person!r} is a forbidden bystander/possessive descriptor"
            )
        for nm in parsed_payload.suggest_new_persons:
            if _is_phantom_bystander_or_possessive(
                nm,
                extra_forbidden=extra_forbidden,
                known_names_lower=known_names_lower,
            ):
                reasons.append(
                    f"suggest_new_persons entry {nm!r} is a forbidden bystander/possessive descriptor"
                )
        for idx, pj in enumerate(parsed_payload.person_journals):
            if _is_phantom_bystander_or_possessive(
                pj.person_mention,
                extra_forbidden=extra_forbidden,
                known_names_lower=known_names_lower,
            ):
                reasons.append(
                    f"person_journals[{idx}].person_mention {pj.person_mention!r} is a forbidden bystander"
                )
        for idx, f in enumerate(parsed_payload.facts):
            if _is_phantom_bystander_or_possessive(
                f.person_mention,
                extra_forbidden=extra_forbidden,
                known_names_lower=known_names_lower,
            ):
                reasons.append(
                    f"facts[{idx}].person_mention {f.person_mention!r} is a forbidden bystander"
                )

    # (a) Reject cross-person reminder_recurrence == "yearly" bleed & vacuous birthday_owner omission
    coactors_lower: set[str] = set()
    raw_coactors = candidate.extra_meta.get("cross_person_birthday_coactors")
    if isinstance(raw_coactors, (list, tuple, set)):
        for item in raw_coactors:
            if str(item).strip():
                coactors_lower.add(str(item).strip().lower())
    single_coactor = candidate.extra_meta.get("cross_person_birthday_coactor")
    if isinstance(single_coactor, str) and single_coactor.strip():
        coactors_lower.add(single_coactor.strip().lower())
    elif isinstance(single_coactor, (list, tuple, set)):
        for item in single_coactor:
            if str(item).strip():
                coactors_lower.add(str(item).strip().lower())

    bday_owner_raw = str(candidate.extra_meta.get("birthday_owner") or "").strip().lower()
    all_extracted_mentions = [
        p.mention.strip() for p in parsed_payload.persons if p.mention.strip()
    ]
    celebrant_has_yearly = not bool(bday_owner_raw)

    for idx, fact in enumerate(parsed_payload.facts):
        if fact.reminder_recurrence != "yearly":
            continue
        f_names = {fact.person_mention.strip().lower()}
        if fact.person_id is not None and fact.person_id in known_by_id:
            kp = known_by_id[fact.person_id]
            f_names.add(kp.display_name.strip().lower())
            f_names.update(a.strip().lower() for a in kp.aliases if a.strip())

        if f_names & coactors_lower or (
            allow_speech_homophone
            and any(
                _is_person_anchored_in_source([ca], fact.person_mention) for ca in coactors_lower
            )
        ):
            reasons.append(
                f"facts[{idx}] cross-person yearly bleed: co-actor {fact.person_mention!r} "
                "must not receive reminder_recurrence='yearly'"
            )
            continue
        if bday_owner_raw:
            owner_matches = bday_owner_raw in f_names or (
                allow_speech_homophone
                and _is_person_anchored_in_source([bday_owner_raw], fact.person_mention)
            )
            if not owner_matches:
                reasons.append(
                    f"facts[{idx}] reminder_recurrence='yearly' assigned to {fact.person_mention!r} "
                    f"instead of birthday_owner={bday_owner_raw!r}"
                )
                continue
            if fact.should_remind:
                celebrant_has_yearly = True
        if require_v2_journals:
            fact_blob = f"{fact.title} {fact.content}"
            for other_nm in all_extracted_mentions:
                if other_nm.lower() in f_names:
                    continue
                if any(
                    cue in fact_blob
                    for cue in (
                        f"给{other_nm}过生日",
                        f"为{other_nm}庆生",
                        f"{other_nm}过生日",
                        f"{other_nm}的生日",
                    )
                ):
                    reasons.append(
                        f"facts[{idx}] cross-person yearly bleed: {fact.person_mention!r} fact "
                        f"references {other_nm!r}'s birthday with reminder_recurrence='yearly'"
                    )
                    break

    if bday_owner_raw and not celebrant_has_yearly:
        reasons.append(
            f"Missing should_remind=True & reminder_recurrence='yearly' fact for birthday_owner={bday_owner_raw!r}"
        )

    # (b) Valid date/lunar anchor for should_remind == True, pure life zero-reminder & self-correction
    is_pure_life = candidate.extra_meta.get("is_pure_life_record") is True or (
        require_v2_journals and candidate.extra_meta.get("expect_pure_life_record") is True
    )
    retracted_dates = {
        str(d).strip()
        for d in (candidate.extra_meta.get("retracted_wrong_dates") or [])
        if str(d).strip()
    }
    spoken_corrected_date = str(candidate.extra_meta.get("spoken_corrected_date") or "").strip()

    for idx, fact in enumerate(parsed_payload.facts):
        has_valid_solar = _is_valid_iso_calendar_date(fact.trigger_date)
        has_valid_lunar = (
            fact.lunar_month is not None
            and 1 <= fact.lunar_month <= 12
            and fact.lunar_day is not None
            and 1 <= fact.lunar_day <= 30
        )
        if fact.should_remind and not (has_valid_solar or has_valid_lunar):
            reasons.append(
                f"facts[{idx}] sets should_remind=True without valid trigger_date or (lunar_month, lunar_day)"
            )
        if is_pure_life and (fact.should_remind or fact.reminder_recurrence != "none"):
            reasons.append(
                f"facts[{idx}] violates pure-life zero-reminder rule: "
                f"should_remind={fact.should_remind}, reminder_recurrence={fact.reminder_recurrence!r}"
            )
        if fact.trigger_date and fact.trigger_date.strip() in retracted_dates:
            reasons.append(
                f"facts[{idx}].trigger_date {fact.trigger_date!r} used retracted pre-correction spoken date"
            )

    if spoken_corrected_date:
        if not any(
            (f.trigger_date or "").strip() == spoken_corrected_date for f in parsed_payload.facts
        ):
            reasons.append(
                f"Spoken temporal self-correction missed corrected trigger_date={spoken_corrected_date!r}"
            )

    # (c) Validate person_journals quality & completeness
    exclusive_taboos = candidate.extra_meta.get("exclusive_person_taboos")
    for j_idx, pj in enumerate(parsed_payload.person_journals):
        j_mention = (pj.person_mention or "").strip()
        j_title = (pj.card_title or "").strip()
        j_body = (pj.journal_body or "").strip()
        if len(j_body) < 12:
            reasons.append(
                f"person_journals[{j_idx}].journal_body length {len(j_body)} < required 12 chars"
            )
        if (
            "用户" in j_body
            or "记录者" in j_body
            or "用户" in j_title
            or j_mention in _SELF_PRONOUN_MENTIONS
        ):
            reasons.append(
                f"person_journals[{j_idx}] contains robotic third-person '用户'/'记录者' self-reference"
            )
        if pj.person_id is not None and pj.person_id not in known_by_id:
            if candidate.scoped_person_id != pj.person_id:
                reasons.append(
                    f"person_journals[{j_idx}].person_id {pj.person_id} not in known_persons whitelist"
                )
        if isinstance(exclusive_taboos, dict):
            for owner_raw, kw_list in exclusive_taboos.items():
                owner_clean = str(owner_raw).strip().lower()
                same_owner = j_mention.lower() == owner_clean or (
                    allow_speech_homophone
                    and _is_person_anchored_in_source([owner_clean], j_mention)
                )
                if owner_clean and not same_owner and isinstance(kw_list, list):
                    for kw in kw_list:
                        kw_str = str(kw).strip()
                        if kw_str and kw_str in j_body:
                            reasons.append(
                                f"person_journals[{j_idx}] ({j_mention}) bled exclusive taboo {kw_str!r} "
                                f"belonging only to {owner_raw!r}"
                            )

    if require_v2_journals:
        is_silver_uncaptioned_v2 = (
            candidate.task_family == "V2_lifestyle_photo"
            and (
                candidate.scoped_person_tier is Tier.SILVER
                or candidate.extra_meta.get("is_silver_lifestyle_negative") is True
            )
            and not (candidate.caption_text.strip() or candidate.input_text.strip())
        )
        if is_silver_uncaptioned_v2:
            if parsed_payload.facts or parsed_payload.persons or parsed_payload.person_journals:
                reasons.append(
                    "Uncaptioned Tier.SILVER lifestyle photo must emit persons=[], person_journals=[], facts=[]"
                )
        else:
            expected_persons_meta = [
                str(x).strip()
                for x in (candidate.extra_meta.get("expected_persons") or [])
                if str(x).strip()
            ]
            extracted_tokens: set[str] = set()
            extracted_surface_mentions: list[str] = []
            for p in parsed_payload.persons:
                if p.mention.strip():
                    extracted_surface_mentions.append(p.mention.strip())
                tok = _canonical_person_token(
                    p.mention,
                    p.matched_person_id,
                    known_by_id=known_by_id,
                    alias_to_canon=alias_to_canon,
                )
                if tok:
                    extracted_tokens.add(tok)
            for exp_nm in expected_persons_meta:
                exp_tok = _canonical_person_token(
                    exp_nm,
                    None,
                    known_by_id=known_by_id,
                    alias_to_canon=alias_to_canon,
                )
                homophone_ok = (
                    allow_speech_homophone
                    and not exp_tok.startswith("id:")
                    and any(
                        _is_person_anchored_in_source([exp_nm], surf)
                        for surf in extracted_surface_mentions
                    )
                )
                if exp_tok and exp_tok not in extracted_tokens and not homophone_ok:
                    reasons.append(f"Missing expected person {exp_nm!r} in persons[]")

            required_journal_tokens: dict[str, str] = {}
            for p in parsed_payload.persons:
                if p.mention.strip() in _SELF_PRONOUN_MENTIONS:
                    continue
                tok = _canonical_person_token(
                    p.mention,
                    p.matched_person_id,
                    known_by_id=known_by_id,
                    alias_to_canon=alias_to_canon,
                )
                if tok:
                    required_journal_tokens.setdefault(tok, p.mention.strip())
            new_person_names = [
                *([parsed_payload.suggest_new_person] if parsed_payload.suggest_new_person else []),
                *parsed_payload.suggest_new_persons,
            ]
            for nm in new_person_names:
                tok = _canonical_person_token(
                    nm,
                    None,
                    known_by_id=known_by_id,
                    alias_to_canon=alias_to_canon,
                )
                if tok:
                    required_journal_tokens.setdefault(tok, nm.strip())
            for f in parsed_payload.facts:
                if f.person_mention.strip() in _SELF_PRONOUN_MENTIONS:
                    continue
                tok = _canonical_person_token(
                    f.person_mention,
                    f.person_id,
                    known_by_id=known_by_id,
                    alias_to_canon=alias_to_canon,
                )
                if tok:
                    required_journal_tokens.setdefault(tok, f.person_mention.strip())
            for exp_nm in expected_persons_meta:
                tok = _canonical_person_token(
                    exp_nm,
                    None,
                    known_by_id=known_by_id,
                    alias_to_canon=alias_to_canon,
                )
                if tok:
                    required_journal_tokens.setdefault(tok, exp_nm)

            covered_journal_tokens: set[str] = set()
            journal_surface_mentions: list[str] = []
            for pj in parsed_payload.person_journals:
                if len((pj.journal_body or "").strip()) >= 12:
                    if (pj.person_mention or "").strip():
                        journal_surface_mentions.append(pj.person_mention.strip())
                    tok = _canonical_person_token(
                        pj.person_mention,
                        pj.person_id,
                        known_by_id=known_by_id,
                        alias_to_canon=alias_to_canon,
                    )
                    if tok:
                        covered_journal_tokens.add(tok)

            for req_tok, display_label in required_journal_tokens.items():
                is_known_tok = req_tok.startswith("id:")
                homophone_j_ok = (
                    allow_speech_homophone
                    and not is_known_tok
                    and any(
                        _is_person_anchored_in_source([display_label], jsurf)
                        for jsurf in journal_surface_mentions
                    )
                )
                if req_tok not in covered_journal_tokens and not homophone_j_ok:
                    reasons.append(
                        f"Missing valid person_journals (>=12 chars) entry for person {display_label!r}"
                    )
                homophone_p_ok = (
                    allow_speech_homophone
                    and not is_known_tok
                    and any(
                        _is_person_anchored_in_source([display_label], psurf)
                        for psurf in extracted_surface_mentions
                    )
                )
                if req_tok not in extracted_tokens and not homophone_p_ok:
                    reasons.append(
                        f"Missing persons[] entry for extracted person {display_label!r} (persons[] must align 1:1 with facts & person_journals)"
                    )

            obsolete_ex_markers = (
                "前任旧记录",
                "残留待删",
                "前任旧备忘",
                "前任残留",
                "前任遗留",
                "前任历史废记录",
                "前任作废",
                "前任旧卡片",
            )
            for j_idx, pj in enumerate(parsed_payload.person_journals):
                j_blob = f"{pj.card_title} {pj.journal_body}"
                if any(mk in j_blob for mk in obsolete_ex_markers):
                    reasons.append(
                        f"person_journals[{j_idx}] leaked invalidated ex-partner memo line"
                    )
            for f_idx, fact in enumerate(parsed_payload.facts):
                f_blob = f"{fact.title} {fact.content}"
                if any(mk in f_blob for mk in obsolete_ex_markers):
                    reasons.append(f"facts[{f_idx}] leaked invalidated ex-partner memo line")
                if fact.fact_type is FactType.TABOO and fact.polarity is not Polarity.NEGATIVE:
                    reasons.append(
                        f"facts[{f_idx}] fact_type='taboo' must set polarity='negative', got {fact.polarity.value!r}"
                    )
                elif fact.fact_type is FactType.WISH and fact.polarity is not Polarity.POSITIVE:
                    reasons.append(
                        f"facts[{f_idx}] fact_type='wish' must set polarity='positive', got {fact.polarity.value!r}"
                    )
                elif fact.fact_type is FactType.PREFERENCE and fact.time_status.value != "past":
                    has_neg_pref = bool(
                        re.search(
                            r"(?:过敏|忌口|不吃|不能吃|不喝|不能喝|不沾|不碰|不放|反胃|恶心|痛恨|讨厌|戒掉|戒了|戒辣|戒冰|戒酒|戒烟|乳糖不耐|脾胃虚寒|痛风)",
                            f_blob,
                        )
                    )
                    has_pos_pref = bool(
                        re.search(
                            r"(?:喜欢|最爱|最馋|偏爱|爱吃|爱喝|常喝|只喝|只戴|迷上|钟爱|习惯喝|无辣不欢)",
                            f_blob,
                        )
                    )
                    if has_neg_pref and not has_pos_pref and fact.polarity is not Polarity.NEGATIVE:
                        reasons.append(
                            f"facts[{f_idx}] negative preference must set polarity='negative', got {fact.polarity.value!r}"
                        )
                    elif (
                        has_pos_pref and not has_neg_pref and fact.polarity is not Polarity.POSITIVE
                    ):
                        reasons.append(
                            f"facts[{f_idx}] positive preference must set polarity='positive', got {fact.polarity.value!r}"
                        )
                    elif has_pos_pref and has_neg_pref and fact.polarity is Polarity.NEUTRAL:
                        reasons.append(
                            f"facts[{f_idx}] collapses positive and negative preferences into polarity='neutral'; split into atomic positive and negative facts"
                        )

    # (d) Check expected_suggested_tiers metadata against persons[].suggested_tier
    tier_expectations: dict[str, str] = {}
    raw_tiers = candidate.extra_meta.get("expected_suggested_tiers")
    if isinstance(raw_tiers, dict):
        for k, v in raw_tiers.items():
            if str(k).strip() and str(v).strip():
                tier_expectations[str(k).strip().lower()] = str(v).strip().lower()
    raw_single_tier = candidate.extra_meta.get("expected_suggested_tier")
    if isinstance(raw_single_tier, dict):
        for k, v in raw_single_tier.items():
            if str(k).strip() and str(v).strip():
                tier_expectations[str(k).strip().lower()] = str(v).strip().lower()
    elif isinstance(raw_single_tier, str) and raw_single_tier.strip():
        tier_expectations["*"] = raw_single_tier.strip().lower()

    if tier_expectations:
        person_tier_by_name: dict[str, str] = {}
        for p in parsed_payload.persons:
            p_tier_val = p.suggested_tier.value
            clean_m = p.mention.strip().lower()
            if clean_m:
                person_tier_by_name[clean_m] = p_tier_val
            if p.matched_person_id is not None and p.matched_person_id in known_by_id:
                kp = known_by_id[p.matched_person_id]
                person_tier_by_name[kp.display_name.strip().lower()] = p_tier_val
                for al in kp.aliases:
                    if al.strip():
                        person_tier_by_name[al.strip().lower()] = p_tier_val

        for exp_name_low, exp_tier_val in tier_expectations.items():
            if exp_name_low == "*":
                if not parsed_payload.persons:
                    reasons.append(f"Expected suggested_tier={exp_tier_val!r} on persons[], got []")
                for idx, p in enumerate(parsed_payload.persons):
                    if p.suggested_tier.value != exp_tier_val:
                        reasons.append(
                            f"persons[{idx}] ({p.mention!r}) suggested_tier={p.suggested_tier.value!r} "
                            f"!= expected {exp_tier_val!r}"
                        )
            else:
                actual_tier = person_tier_by_name.get(exp_name_low)
                if actual_tier is None and allow_speech_homophone:
                    for p in parsed_payload.persons:
                        if _is_person_anchored_in_source([exp_name_low], p.mention):
                            actual_tier = p.suggested_tier.value
                            break
                if actual_tier is None:
                    reasons.append(
                        f"Expected person {exp_name_low!r} missing from persons[] for tier check"
                    )
                elif actual_tier != exp_tier_val:
                    reasons.append(
                        f"Person {exp_name_low!r} suggested_tier={actual_tier!r} "
                        f"!= expected {exp_tier_val!r}"
                    )

    return reasons
