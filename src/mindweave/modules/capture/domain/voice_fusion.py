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
