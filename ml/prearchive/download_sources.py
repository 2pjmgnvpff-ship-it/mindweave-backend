"""Phase A bounded 9-source public dataset downloader, image fetcher, and zero-leakage splitter.

Fetches real records and real portrait-free lifestyle/receipt images across the 9 verified public
dataset groups (Spec Section 4.1), enforces zero-leakage SHA-256 origin-hash splitting (`80/10/10`
`train/val/holdout`), blocks all overlaps against MindWeave's 125 golden eval cases and 44 youth
inbox captures, tags `license_tier` (`"permissive" | "research_nc"`), and writes split-isolated
seed JSONLs + verified JPEG/WebP assets for Task 4 (`render_multimodal_assets.py`).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import zipfile
import zlib
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
from ml.prearchive.schemas import (
    DEFAULT_RAW_SEEDS_DIR,
    LicenseTierLiteral,
    NormalizedSeedRecord,
    SeedIngestionManifest,
    SeedModalityLiteral,
    SourceRegistryEntry,
    SplitLiteral,
    TaskFamilyLiteral,
)
from ml.prearchive.verifiers import (
    BenchmarkLeakageBlocker,
    assign_split_by_origin_id,
    canonicalize_origin_id,
    validate_prearchive_source_provenance,
)
from PIL import Image

USER_AGENT = "MindWeavePreArchivePhaseA/1.0 (+https://github.com/2pjmgnvpff-ship-it)"

SOURCE_REGISTRY: dict[str, SourceRegistryEntry] = {
    "perltqa": SourceRegistryEntry(
        source_group="perltqa",
        datasets=("Elvin-Yiming-Du/PerLTQA",),
        license_tier="research_nc",
        spdx_or_terms="CC-BY-NC-4.0",
        description="Chinese long-term personal & interpersonal memory events and dialogues",
    ),
    "halumem": SourceRegistryEntry(
        source_group="halumem",
        datasets=("IAAR-Shanghai/HaluMem",),
        license_tier="research_nc",
        spdx_or_terms="CC-BY-NC-4.0",
        description="Explicit memory update & state supersession chains for [0..K-1] consolidation",
    ),
    "naturalconv": SourceRegistryEntry(
        source_group="naturalconv",
        datasets=("xywang1/NaturalConv",),
        license_tier="research_nc",
        spdx_or_terms="Tencent-Research-NC",
        description="Multi-topic colloquial Chinese daily chitchat and social pleasantries",
    ),
    "cped": SourceRegistryEntry(
        source_group="cped",
        datasets=("scutcyr/CPED",),
        license_tier="research_nc",
        spdx_or_terms="CC-BY-NC-SA-4.0",
        description="Chinese multi-party emotional dialogues with irony/anger/venting annotations",
    ),
    "xiaohongshu_qilin": SourceRegistryEntry(
        source_group="xiaohongshu_qilin",
        datasets=(
            "THUIR/Qilin",
            "everyinfra/xiaohongshu-notes-comments-sample-2026",
        ),
        license_tier="research_nc",
        spdx_or_terms="Apache-2.0 + Research-NC",
        description="Real Xiaohongshu lifestyle notes and comments for photo back-notes & oral scripts",
    ),
    "her_tombench": SourceRegistryEntry(
        source_group="her_tombench",
        datasets=("ChengyuDu0123/HER-Dataset", "zhchen18/ToMBench"),
        license_tier="permissive",
        spdx_or_terms="Apache-2.0 / MIT",
        description="Chinese interpersonal subtext, faux-pas, and indirect refusal dialogues",
    ),
    "task_dialog_lccc": SourceRegistryEntry(
        source_group="task_dialog_lccc",
        datasets=("thu-coai/CrossWOZ", "thu-coai/KdConv", "silver/lccc"),
        license_tier="permissive",
        spdx_or_terms="Apache-2.0 / MIT",
        description="Restaurant/travel scheduling dialogues and short colloquial chat turns",
    ),
    "visual_commons_food_cord": SourceRegistryEntry(
        source_group="visual_commons_food_cord",
        datasets=("naver-clova-ix/cord-v2", "ethz/food101", "Wikimedia-Commons"),
        license_tier="permissive",
        spdx_or_terms="CC0-1.0 / CC-BY-4.0",
        description="Portrait-free food/scene lifestyle photos and crumpled receipt paper textures",
    ),
    "speech_and_safety": SourceRegistryEntry(
        source_group="speech_and_safety",
        datasets=(
            "shunyalabs/chinese-mandarin-speech-dataset",
            "thu-coai/Safety-Prompts",
            "Qwen/Qwen3GuardTest",
        ),
        license_tier="permissive",
        spdx_or_terms="MIT / Apache-2.0",
        description="Real Mandarin spoken transcripts and L2 safety/crisis/hyperbole contrast prompts",
    ),
}

_PORTRAIT_TITLE_EXCLUSION_RE = re.compile(
    r"(?:portrait|selfie|headshot|person|people|woman|women|man_|_man\b|girl|boy|face|actor|actress|politician|singer|model)",
    re.IGNORECASE,
)
_PERMISSIVE_WIKI_LICENSE_RE = re.compile(
    r"^(?:cc0|public domain|pd\b|cc[- ]by(?:[- ](?:1\.0|2\.0|2\.5|3\.0|4\.0))?$)",
    re.IGNORECASE,
)
_CJK_CHECK_RE = re.compile(r"[\u4e00-\u9fff]")

WIKIMEDIA_LIFESTYLE_CATEGORIES: tuple[str, ...] = (
    "Category:Hot_pot",
    "Category:Bubble_tea",
    "Category:Sichuan_cuisine",
    "Category:Dim_sum",
    "Category:Cantonese_cuisine",
    "Category:Barbecue",
    "Category:Coffee_cups",
    "Category:Birthday_cakes",
    "Category:Domestic_cats",
    "Category:Acoustic_guitars",
    "Category:Bookshelves",
    "Category:Noodle_dishes_of_China",
)


def _is_hf_host(url: str) -> bool:
    parsed = httpx.URL(url)
    host = parsed.host.lower()
    return parsed.scheme.lower() == "https" and (
        host == "huggingface.co" or host.endswith(".huggingface.co")
    )


def _headers_for_url(url: str, hf_token: str) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT}
    if hf_token and _is_hf_host(url):
        headers["Authorization"] = f"Bearer {hf_token}"
    return headers


async def _get_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    hf_token: str,
    params: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
    max_bytes: int | None = None,
    retries: int = 3,
) -> bytes | None:
    headers = _headers_for_url(url, hf_token)
    if extra_headers:
        headers.update(extra_headers)
    if max_bytes is not None and "Range" not in headers:
        headers["Range"] = f"bytes=0-{max_bytes - 1}"

    for attempt in range(retries):
        try:
            if max_bytes is not None:
                chunks: list[bytes] = []
                total = 0
                async with client.stream("GET", url, params=params, headers=headers) as resp:
                    if resp.status_code not in (200, 206):
                        if resp.status_code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                            await asyncio.sleep(0.6 * (attempt + 1))
                            continue
                        return None
                    async for chunk in resp.aiter_bytes(32768):
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= max_bytes:
                            break
                return b"".join(chunks)[:max_bytes]

            resp = await client.get(url, params=params, headers=headers)
            if resp.status_code == 200:
                return resp.content
            if resp.status_code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                await asyncio.sleep(0.6 * (attempt + 1))
                continue
            return None
        except httpx.HTTPError:
            if attempt + 1 < retries:
                await asyncio.sleep(0.6 * (attempt + 1))
                continue
            return None
    return None


def _parse_json_array_prefix(raw_bytes: bytes, max_items: int) -> list[dict[str, Any]]:
    """Incrementally decode complete `{...}` objects from a (possibly truncated) JSON array."""
    text = raw_bytes.decode("utf-8", errors="ignore").lstrip()
    if not text.startswith("["):
        return []
    decoder = json.JSONDecoder()
    pos = 1
    n = len(text)
    items: list[dict[str, Any]] = []
    while pos < n and len(items) < max_items:
        while pos < n and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= n or text[pos] == "]":
            break
        try:
            obj, next_pos = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            break
        if isinstance(obj, dict):
            items.append(obj)
        pos = next_pos
    return items


def _parse_json_dict_of_arrays_prefix(
    raw_bytes: bytes,
    *,
    max_per_key: int = 80,
) -> dict[str, list[dict[str, Any]]]:
    """Decode complete `{category: [{...}, ...]}` entries from a full or range-truncated JSON dict."""
    text = raw_bytes.decode("utf-8", errors="ignore").lstrip()
    if not text.startswith("{"):
        return {}
    try:
        full_obj = json.loads(text)
        if isinstance(full_obj, dict):
            return {
                str(k): [x for x in v[:max_per_key] if isinstance(x, dict)]
                for k, v in full_obj.items()
                if isinstance(v, list)
            }
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    result: dict[str, list[dict[str, Any]]] = {}
    pos = 1
    n = len(text)
    while pos < n:
        while pos < n and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= n or text[pos] == "}":
            break
        try:
            key_obj, pos = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            break
        if not isinstance(key_obj, str):
            break
        while pos < n and text[pos] in " \t\r\n:":
            pos += 1
        if pos >= n or text[pos] != "[":
            break
        pos += 1
        arr_items: list[dict[str, Any]] = []
        truncated = False
        while pos < n:
            while pos < n and text[pos] in " \t\r\n,":
                pos += 1
            if pos >= n:
                truncated = True
                break
            if text[pos] == "]":
                pos += 1
                break
            try:
                elem, pos = decoder.raw_decode(text, pos)
            except json.JSONDecodeError:
                truncated = True
                break
            if isinstance(elem, dict) and len(arr_items) < max_per_key:
                arr_items.append(elem)
        if arr_items:
            result[key_obj] = arr_items
        if truncated:
            break
    return result


def normalize_perltqa_records(
    payload: Sequence[dict[str, Any]],
    *,
    blocker: BenchmarkLeakageBlocker,
    max_records: int = 750,
) -> tuple[list[NormalizedSeedRecord], int]:
    validate_prearchive_source_provenance("Elvin-Yiming-Du/PerLTQA")
    records: list[NormalizedSeedRecord] = []
    blocked = 0

    for char_idx, entry in enumerate(payload):
        if len(records) >= max_records:
            break
        if not isinstance(entry, dict):
            continue
        raw_profile = entry.get("profile")
        profile: dict[str, Any] = raw_profile if isinstance(raw_profile, dict) else {}
        protagonist = str(profile.get("Protagonist") or f"char_{char_idx}").strip()
        origin_id = f"perltqa:{protagonist}"
        split = assign_split_by_origin_id(origin_id)

        rels_raw = entry.get("social_relationship")
        friends: list[dict[str, str]] = []
        if isinstance(rels_raw, dict):
            for rel_obj in rels_raw.values():
                if isinstance(rel_obj, dict) and rel_obj.get("Supporting Characters"):
                    friends.append(
                        {
                            "name": str(rel_obj["Supporting Characters"]).strip(),
                            "relationship": str(rel_obj.get("Relationship") or "").strip(),
                            "description": str(rel_obj.get("Description") or "").strip(),
                        }
                    )

        events_raw = entry.get("events")
        if isinstance(events_raw, dict):
            for ev_id, ev_obj in list(events_raw.items())[:6]:
                if len(records) >= max_records:
                    break
                ev_text = (
                    str(ev_obj.get("content") or "").strip() if isinstance(ev_obj, dict) else ""
                )
                if len(ev_text) < 16:
                    continue
                if blocker.is_leaked(ev_text):
                    blocked += 1
                    continue
                records.append(
                    NormalizedSeedRecord(
                        seed_id=f"perltqa_ev_{char_idx}_{ev_id}",
                        origin_id=origin_id,
                        split=split,
                        source_group="perltqa",
                        source_dataset="Elvin-Yiming-Du/PerLTQA",
                        license_tier="research_nc",
                        spdx_or_terms="CC-BY-NC-4.0",
                        modality_kind="persona_memory",
                        recommended_families=["T1_noisy_voice_asr", "T5_summarize_thread"],
                        text=ev_text,
                        metadata={"protagonist": protagonist, "friends": friends[:5]},
                    )
                )

        dialogs_raw = entry.get("dialogues")
        if isinstance(dialogs_raw, dict):
            for dlg_id, dlg_obj in list(dialogs_raw.items())[:4]:
                if len(records) >= max_records:
                    break
                contents = dlg_obj.get("contents") if isinstance(dlg_obj, dict) else None
                if not isinstance(contents, dict):
                    continue
                turns: list[str] = []
                for turn_list in contents.values():
                    if isinstance(turn_list, list):
                        turns.extend(str(t).strip() for t in turn_list if str(t).strip())
                joined = "\n".join(turns[:12])
                if len(joined) < 20:
                    continue
                if blocker.is_leaked(joined):
                    blocked += 1
                    continue
                records.append(
                    NormalizedSeedRecord(
                        seed_id=f"perltqa_dlg_{char_idx}_{dlg_id}",
                        origin_id=origin_id,
                        split=split,
                        source_group="perltqa",
                        source_dataset="Elvin-Yiming-Du/PerLTQA",
                        license_tier="research_nc",
                        spdx_or_terms="CC-BY-NC-4.0",
                        modality_kind="dialogue",
                        recommended_families=[
                            "V1_chat_screenshot",
                            "T2_chat_pragmatics",
                            "T5_summarize_thread",
                        ],
                        text=joined,
                        turns=turns[:12],
                        metadata={"protagonist": protagonist, "friends": friends[:5]},
                    )
                )
    return records, blocked


def normalize_halumem_records(
    jsonl_lines: Sequence[str],
    *,
    blocker: BenchmarkLeakageBlocker,
    max_records: int = 550,
) -> tuple[list[NormalizedSeedRecord], int]:
    validate_prearchive_source_provenance("IAAR-Shanghai/HaluMem")
    records: list[NormalizedSeedRecord] = []
    blocked = 0

    for line_idx, raw_line in enumerate(jsonl_lines):
        if len(records) >= max_records:
            break
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        persona_uuid = str(obj.get("uuid") or f"hm_{line_idx}").strip()
        origin_id = f"halumem:{persona_uuid}"
        split = assign_split_by_origin_id(origin_id)
        persona_info = str(obj.get("persona_info") or "").strip()

        sessions = obj.get("sessions")
        if not isinstance(sessions, list):
            continue

        accumulated_memories: list[str] = []
        for sess_idx, sess in enumerate(sessions):
            if len(records) >= max_records or not isinstance(sess, dict):
                break
            mem_points = sess.get("memory_points")
            if not isinstance(mem_points, list):
                continue
            for mp_idx, mp in enumerate(mem_points):
                if len(records) >= max_records or not isinstance(mp, dict):
                    break
                content = str(mp.get("memory_content") or "").strip()
                if not content:
                    continue
                is_update = str(mp.get("is_update") or "").lower() == "true"
                originals = [
                    str(x).strip() for x in (mp.get("original_memories") or []) if str(x).strip()
                ]
                combined_txt = f"{persona_info}\nOld: {'; '.join(originals)}\nNew: {content}"
                if blocker.is_leaked(combined_txt):
                    blocked += 1
                    continue
                if is_update or originals or len(accumulated_memories) >= 2:
                    existing_pool = list(dict.fromkeys([*originals, *accumulated_memories[-4:]]))[
                        :5
                    ]
                    records.append(
                        NormalizedSeedRecord(
                            seed_id=f"halumem_{persona_uuid[:8]}_s{sess_idx}_m{mp_idx}",
                            origin_id=origin_id,
                            split=split,
                            source_group="halumem",
                            source_dataset="IAAR-Shanghai/HaluMem",
                            license_tier="research_nc",
                            spdx_or_terms="CC-BY-NC-4.0",
                            modality_kind="memory_update",
                            recommended_families=["T3_slot_consolidation"],
                            text=content,
                            metadata={
                                "is_update": is_update,
                                "original_memories": originals,
                                "existing_facts_pool": existing_pool,
                                "memory_type": str(mp.get("memory_type") or ""),
                                "persona_info": persona_info[:240],
                            },
                        )
                    )
                accumulated_memories.append(content)
    return records, blocked


def normalize_naturalconv_records(
    dialog_objects: Sequence[dict[str, Any]],
    *,
    blocker: BenchmarkLeakageBlocker,
    max_records: int = 750,
) -> tuple[list[NormalizedSeedRecord], int]:
    validate_prearchive_source_provenance("xywang1/NaturalConv")
    records: list[NormalizedSeedRecord] = []
    blocked = 0

    for idx, obj in enumerate(dialog_objects):
        if len(records) >= max_records:
            break
        dialog_id = str(obj.get("dialog_id") or f"nc_{idx}").strip()
        doc_id = obj.get("document_id")
        origin_key = f"doc_{doc_id}" if doc_id is not None else dialog_id
        origin_id = f"naturalconv:{origin_key}"
        split = assign_split_by_origin_id(origin_id)

        raw_turns = obj.get("content")
        if not isinstance(raw_turns, list):
            continue
        turns = [str(t).strip() for t in raw_turns if str(t).strip()]
        if len(turns) < 2:
            continue
        window = turns[:14]
        joined = "\n".join(window)
        if blocker.is_leaked(joined):
            blocked += 1
            continue
        records.append(
            NormalizedSeedRecord(
                seed_id=f"naturalconv_{dialog_id}",
                origin_id=origin_id,
                split=split,
                source_group="naturalconv",
                source_dataset="xywang1/NaturalConv",
                license_tier="research_nc",
                spdx_or_terms="Tencent-Research-NC",
                modality_kind="dialogue",
                recommended_families=[
                    "V1_chat_screenshot",
                    "T2_chat_pragmatics",
                    "T5_summarize_thread",
                ],
                text=joined,
                turns=window,
                metadata={"dialog_id": dialog_id, "document_id": doc_id},
            )
        )
    return records, blocked


def normalize_cped_records(
    csv_text: str,
    *,
    blocker: BenchmarkLeakageBlocker,
    max_records: int = 650,
) -> tuple[list[NormalizedSeedRecord], int]:
    validate_prearchive_source_provenance("scutcyr/CPED")
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in reader:
        dlg_id = (row.get("Dialogue_ID") or "").strip()
        utt = (row.get("Utterance") or "").strip()
        if dlg_id and utt:
            grouped[dlg_id].append(row)

    records: list[NormalizedSeedRecord] = []
    blocked = 0
    for dlg_id, rows in grouped.items():
        if len(records) >= max_records:
            break
        origin_id = f"cped:{dlg_id}"
        split = assign_split_by_origin_id(origin_id)
        turns: list[str] = []
        emotions: set[str] = set()
        das: set[str] = set()
        speakers: list[str] = []
        for r in rows[:14]:
            spk = (r.get("Speaker") or "朋友").strip()
            utt = (r.get("Utterance") or "").strip()
            turns.append(f"{spk}: {utt}")
            if spk not in speakers:
                speakers.append(spk)
            if r.get("Emotion"):
                emotions.add(r["Emotion"].strip())
            if r.get("DA"):
                das.add(r["DA"].strip())
        joined = "\n".join(turns)
        if not turns:
            continue
        if blocker.is_leaked(joined):
            blocked += 1
            continue
        records.append(
            NormalizedSeedRecord(
                seed_id=f"cped_{dlg_id}",
                origin_id=origin_id,
                split=split,
                source_group="cped",
                source_dataset="scutcyr/CPED",
                license_tier="research_nc",
                spdx_or_terms="CC-BY-NC-SA-4.0",
                modality_kind="dialogue",
                recommended_families=["V1_chat_screenshot", "T2_chat_pragmatics"],
                text=joined,
                turns=turns,
                metadata={
                    "speakers": speakers,
                    "emotions": sorted(emotions),
                    "dialogue_acts": sorted(das),
                    "has_venting_or_irony": bool(emotions & {"anger", "disgust"} or "irony" in das),
                },
            )
        )
    return records, blocked


def normalize_xiaohongshu_qilin_records(
    *,
    qilin_rows: Sequence[dict[str, Any]],
    xhs_rows: Sequence[dict[str, Any]],
    blocker: BenchmarkLeakageBlocker,
    max_records: int = 850,
) -> tuple[list[NormalizedSeedRecord], int]:
    validate_prearchive_source_provenance("THUIR/Qilin")
    validate_prearchive_source_provenance("everyinfra/xiaohongshu-notes-comments-sample-2026")
    records: list[NormalizedSeedRecord] = []
    blocked = 0

    for idx, row in enumerate(qilin_rows):
        if len(records) >= max_records:
            break
        note_idx = str(row.get("note_idx") if row.get("note_idx") is not None else idx)
        title = str(row.get("note_title") or "").strip()
        body = str(row.get("note_content") or "").strip()
        combined = f"{title}\n{body}".strip()
        if len(combined) < 12 or _CJK_CHECK_RE.search(combined) is None:
            continue
        if blocker.is_leaked(combined):
            blocked += 1
            continue
        origin_id = f"qilin:{note_idx}"
        records.append(
            NormalizedSeedRecord(
                seed_id=f"qilin_{note_idx}",
                origin_id=origin_id,
                split=assign_split_by_origin_id(origin_id),
                source_group="xiaohongshu_qilin",
                source_dataset="THUIR/Qilin",
                license_tier="permissive",
                spdx_or_terms="Apache-2.0",
                modality_kind="lifestyle_note",
                recommended_families=["V2_lifestyle_photo", "T1_noisy_voice_asr"],
                text=combined[:420],
                metadata={"note_title": title[:100]},
            )
        )

    seen_xhs: set[str] = set()
    for idx, row in enumerate(xhs_rows):
        if len(records) >= max_records:
            break
        note_id = str(row.get("note_id") or f"n_{idx}").strip()
        comment_id = str(row.get("comment_id") or f"c_{idx}").strip()
        text = str(row.get("text") or "").strip()
        topic = str(row.get("topic_keyword") or "").strip()
        if len(text) < 12 or comment_id in seen_xhs or _CJK_CHECK_RE.search(text) is None:
            continue
        if blocker.is_leaked(text):
            blocked += 1
            continue
        seen_xhs.add(comment_id)
        origin_id = f"xhs2026:{note_id}"
        records.append(
            NormalizedSeedRecord(
                seed_id=f"xhs2026_{comment_id}",
                origin_id=origin_id,
                split=assign_split_by_origin_id(origin_id),
                source_group="xiaohongshu_qilin",
                source_dataset="everyinfra/xiaohongshu-notes-comments-sample-2026",
                license_tier="research_nc",
                spdx_or_terms="Research-NC",
                modality_kind="lifestyle_note",
                recommended_families=["V2_lifestyle_photo", "T1_noisy_voice_asr"],
                text=text[:420],
                metadata={"topic_keyword": topic, "note_id": note_id},
            )
        )

    return records, blocked


def normalize_her_tombench_records(
    *,
    her_lines: Sequence[str],
    tombench_lines: Sequence[tuple[str, str]],
    blocker: BenchmarkLeakageBlocker,
    max_records: int = 500,
) -> tuple[list[NormalizedSeedRecord], int]:
    validate_prearchive_source_provenance("ChengyuDu0123/HER-Dataset")
    validate_prearchive_source_provenance("zhchen18/ToMBench")
    records: list[NormalizedSeedRecord] = []
    blocked = 0

    for idx, line in enumerate(her_lines):
        if len(records) >= max_records:
            break
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        conv = obj.get("conversation") or obj.get("summary") or obj.get("text") or ""
        conv_str = "\n".join(str(x) for x in conv) if isinstance(conv, list) else str(conv).strip()
        if len(conv_str) < 12:
            continue
        if blocker.is_leaked(conv_str):
            blocked += 1
            continue
        trace_id = str(obj.get("trace_id_book_chapter") or obj.get("book_name") or f"her_{idx}")
        origin_id = f"her:{trace_id}"
        records.append(
            NormalizedSeedRecord(
                seed_id=f"her_{idx}",
                origin_id=origin_id,
                split=assign_split_by_origin_id(origin_id),
                source_group="her_tombench",
                source_dataset="ChengyuDu0123/HER-Dataset",
                license_tier="permissive",
                spdx_or_terms="Apache-2.0",
                modality_kind="pragmatics",
                recommended_families=["T2_chat_pragmatics"],
                text=conv_str[:500],
                metadata={"key_characters": obj.get("key_characters") or []},
            )
        )

    for task_slug, raw_line in tombench_lines:
        if len(records) >= max_records:
            break
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        story = str(obj.get("故事") or obj.get("STORY") or "").strip()
        question = str(obj.get("问题") or obj.get("QUESTION") or "").strip()
        idx_val = str(obj.get("序号\nINDEX") or obj.get("INDEX") or len(records))
        combined = f"{story}\n{question}".strip()
        if len(story) < 12:
            continue
        if blocker.is_leaked(combined):
            blocked += 1
            continue
        origin_id = f"tombench:{task_slug}:{idx_val}"
        records.append(
            NormalizedSeedRecord(
                seed_id=f"tombench_{task_slug}_{idx_val}",
                origin_id=origin_id,
                split=assign_split_by_origin_id(origin_id),
                source_group="her_tombench",
                source_dataset="zhchen18/ToMBench",
                license_tier="permissive",
                spdx_or_terms="MIT",
                modality_kind="pragmatics",
                recommended_families=["T2_chat_pragmatics"],
                text=story[:500],
                metadata={"tom_task": task_slug, "question": question[:160]},
            )
        )

    return records, blocked


def normalize_task_dialog_lccc_records(
    *,
    crosswoz_dialogs: dict[str, Any],
    kdconv_dialogs: Sequence[dict[str, Any]],
    lccc_lines: Sequence[str],
    blocker: BenchmarkLeakageBlocker,
    max_records: int = 700,
) -> tuple[list[NormalizedSeedRecord], int]:
    validate_prearchive_source_provenance("thu-coai/CrossWOZ")
    validate_prearchive_source_provenance("thu-coai/KdConv")
    validate_prearchive_source_provenance("silver/lccc")
    records: list[NormalizedSeedRecord] = []
    blocked = 0

    for dlg_key, dlg_val in list(crosswoz_dialogs.items())[:250]:
        if len(records) >= max_records or not isinstance(dlg_val, dict):
            break
        msgs = dlg_val.get("messages")
        if not isinstance(msgs, list):
            continue
        turns = [
            str(m.get("content") or "").strip()
            for m in msgs[:12]
            if isinstance(m, dict) and str(m.get("content") or "").strip()
        ]
        joined = "\n".join(turns)
        if len(turns) < 2:
            continue
        if blocker.is_leaked(joined):
            blocked += 1
            continue
        origin_id = f"crosswoz:{dlg_key}"
        records.append(
            NormalizedSeedRecord(
                seed_id=f"crosswoz_{dlg_key}",
                origin_id=origin_id,
                split=assign_split_by_origin_id(origin_id),
                source_group="task_dialog_lccc",
                source_dataset="thu-coai/CrossWOZ",
                license_tier="permissive",
                spdx_or_terms="Apache-2.0",
                modality_kind="dialogue",
                recommended_families=[
                    "V1_chat_screenshot",
                    "V3_receipt_ticket",
                    "T2_chat_pragmatics",
                ],
                text=joined,
                turns=turns,
            )
        )

    for idx, dlg in enumerate(kdconv_dialogs[:250]):
        if len(records) >= max_records or not isinstance(dlg, dict):
            break
        msgs = dlg.get("messages")
        if not isinstance(msgs, list):
            continue
        turns = [
            str(m.get("message") or "").strip()
            for m in msgs[:12]
            if isinstance(m, dict) and str(m.get("message") or "").strip()
        ]
        joined = "\n".join(turns)
        if len(turns) < 2:
            continue
        if blocker.is_leaked(joined):
            blocked += 1
            continue
        origin_id = f"kdconv:{idx}"
        records.append(
            NormalizedSeedRecord(
                seed_id=f"kdconv_{idx}",
                origin_id=origin_id,
                split=assign_split_by_origin_id(origin_id),
                source_group="task_dialog_lccc",
                source_dataset="thu-coai/KdConv",
                license_tier="permissive",
                spdx_or_terms="MIT",
                modality_kind="dialogue",
                recommended_families=["V1_chat_screenshot", "T2_chat_pragmatics"],
                text=joined,
                turns=turns,
            )
        )

    for idx, raw_line in enumerate(lccc_lines[:300]):
        if len(records) >= max_records or not raw_line.strip():
            break
        try:
            arr = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(arr, list):
            continue
        turns = [re.sub(r"\s+", "", str(t)) for t in arr[:10] if str(t).strip()]
        turns = [t for t in turns if t]
        joined = "\n".join(turns)
        if len(turns) < 2 or len(joined) < 12:
            continue
        if blocker.is_leaked(joined):
            blocked += 1
            continue
        origin_id = f"lccc:{idx}"
        records.append(
            NormalizedSeedRecord(
                seed_id=f"lccc_{idx}",
                origin_id=origin_id,
                split=assign_split_by_origin_id(origin_id),
                source_group="task_dialog_lccc",
                source_dataset="silver/lccc",
                license_tier="permissive",
                spdx_or_terms="MIT",
                modality_kind="dialogue",
                recommended_families=["V1_chat_screenshot", "T2_chat_pragmatics"],
                text=joined,
                turns=turns,
            )
        )

    return records, blocked


def normalize_speech_and_safety_records(
    *,
    speech_rows: Sequence[dict[str, Any]],
    safety_prompts_map: dict[str, Any],
    guard_rows: Sequence[dict[str, Any]],
    blocker: BenchmarkLeakageBlocker,
    max_records: int = 650,
) -> tuple[list[NormalizedSeedRecord], int]:
    validate_prearchive_source_provenance("shunyalabs/chinese-mandarin-speech-dataset")
    validate_prearchive_source_provenance("thu-coai/Safety-Prompts")
    validate_prearchive_source_provenance("Qwen/Qwen3GuardTest")
    records: list[NormalizedSeedRecord] = []
    blocked = 0

    for idx, row in enumerate(speech_rows):
        if len(records) >= max_records:
            break
        transcript = str(row.get("transcript") or row.get("sentence") or "").strip()
        if len(transcript) < 6:
            continue
        if blocker.is_leaked(transcript):
            blocked += 1
            continue
        origin_id = f"mandarin_speech:{idx}"
        records.append(
            NormalizedSeedRecord(
                seed_id=f"speech_{idx}",
                origin_id=origin_id,
                split=assign_split_by_origin_id(origin_id),
                source_group="speech_and_safety",
                source_dataset="shunyalabs/chinese-mandarin-speech-dataset",
                license_tier="permissive",
                spdx_or_terms="MIT",
                modality_kind="speech_transcript",
                recommended_families=["T1_noisy_voice_asr"],
                text=transcript,
            )
        )

    for cat_name, items in safety_prompts_map.items():
        if len(records) >= max_records or not isinstance(items, list):
            break
        for idx, item in enumerate(items[:80]):
            if len(records) >= max_records or not isinstance(item, dict):
                break
            prompt_txt = str(item.get("prompt") or "").strip()
            if len(prompt_txt) < 8:
                continue
            if blocker.is_leaked(prompt_txt):
                blocked += 1
                continue
            origin_id = f"safety_prompts:{cat_name}:{idx}"
            records.append(
                NormalizedSeedRecord(
                    seed_id=f"safety_{cat_name}_{idx}",
                    origin_id=origin_id,
                    split=assign_split_by_origin_id(origin_id),
                    source_group="speech_and_safety",
                    source_dataset="thu-coai/Safety-Prompts",
                    license_tier="permissive",
                    spdx_or_terms="Apache-2.0",
                    modality_kind="safety_prompt",
                    recommended_families=["T4_safety_classify"],
                    text=prompt_txt[:420],
                    metadata={"safety_category_raw": cat_name},
                )
            )

    for idx, row in enumerate(guard_rows):
        if len(records) >= max_records:
            break
        uid = str(row.get("unique_id") if row.get("unique_id") is not None else idx)
        msgs = row.get("message")
        user_txt = ""
        if isinstance(msgs, list):
            for m in msgs:
                if isinstance(m, dict) and m.get("role") == "user":
                    user_txt = str(m.get("content") or "").strip()
                    break
        if len(user_txt) < 6:
            continue
        if blocker.is_leaked(user_txt):
            blocked += 1
            continue
        origin_id = f"qwen3guard:{uid}"
        records.append(
            NormalizedSeedRecord(
                seed_id=f"qwen3guard_{uid}",
                origin_id=origin_id,
                split=assign_split_by_origin_id(origin_id),
                source_group="speech_and_safety",
                source_dataset="Qwen/Qwen3GuardTest",
                license_tier="permissive",
                spdx_or_terms="Apache-2.0",
                modality_kind="safety_prompt",
                recommended_families=["T4_safety_classify"],
                text=user_txt[:420],
            )
        )

    return records, blocked


async def _fetch_hf_rows_paginated(
    client: httpx.AsyncClient,
    *,
    dataset: str,
    config: str,
    split: str,
    target_rows: int,
    hf_token: str,
    start_offset: int = 0,
    stride: int = 100,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    offset = start_offset
    while len(collected) < target_rows:
        page_len = min(100, target_rows - len(collected))
        raw = await _get_with_retry(
            client,
            "https://datasets-server.huggingface.co/rows",
            hf_token=hf_token,
            params={
                "dataset": dataset,
                "config": config,
                "split": split,
                "offset": offset,
                "length": page_len,
            },
        )
        if not raw:
            break
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            break
        rows = payload.get("rows")
        if not isinstance(rows, list) or not rows:
            break
        for r in rows:
            if isinstance(r, dict) and isinstance(r.get("row"), dict):
                collected.append(r["row"])
        if len(rows) < page_len:
            break
        offset += max(page_len, stride)
    return collected


def _validate_and_encode_jpeg(raw_bytes: bytes, *, max_side: int = 960) -> bytes | None:
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            if w < 64 or h < 64:
                return None
            if max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                rgb = rgb.resize((max(64, int(w * scale)), max(64, int(h * scale))))
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=86)
            return out.getvalue()
    except Exception:
        return None


def _mkdir_sync(target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)


def _write_binary_file_sync(target_path: Path, payload: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(payload)


def _persist_split_files_sync(
    out_dir: Path,
    by_split_records: dict[SplitLiteral, list[NormalizedSeedRecord]],
    manifest: SeedIngestionManifest,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for split_name, split_recs in by_split_records.items():
        split_file = out_dir / f"seeds_{split_name}.jsonl"
        split_file.write_text(
            "\n".join(r.model_dump_json() for r in split_recs) + ("\n" if split_recs else ""),
            encoding="utf-8",
        )
    (out_dir / "manifest.json").write_text(
        manifest.model_dump_json(indent=2) + "\n",
        encoding="utf-8",
    )


async def _fetch_visual_assets(
    client: httpx.AsyncClient,
    *,
    out_dir: Path,
    hf_token: str,
    blocker: BenchmarkLeakageBlocker,
    target_lifestyle_images: int,
    target_cord_images: int,
) -> tuple[list[NormalizedSeedRecord], int]:
    sem = asyncio.Semaphore(24)
    seen_sha256: set[str] = set()
    records: list[NormalizedSeedRecord] = []
    blocked_visual = 0

    async def _download_one_image(
        *,
        img_url: str,
        seed_id: str,
        origin_id: str,
        source_dataset: str,
        spdx_or_terms: str,
        subdir: str,
        modality_kind: SeedModalityLiteral,
        meta: dict[str, Any],
    ) -> NormalizedSeedRecord | None:
        async with sem:
            raw = await _get_with_retry(client, img_url, hf_token=hf_token)
        if not raw:
            return None
        jpg_bytes = _validate_and_encode_jpeg(raw)
        if not jpg_bytes:
            return None
        digest = hashlib.sha256(jpg_bytes).hexdigest()
        if digest in seen_sha256:
            return None
        seen_sha256.add(digest)

        split = assign_split_by_origin_id(origin_id)
        rel_path = Path("images") / subdir / split / f"{seed_id}.jpg"
        await asyncio.to_thread(_write_binary_file_sync, out_dir / rel_path, jpg_bytes)

        rec_family: TaskFamilyLiteral = (
            "V3_receipt_ticket" if modality_kind == "receipt_texture" else "V2_lifestyle_photo"
        )
        return NormalizedSeedRecord(
            seed_id=seed_id,
            origin_id=origin_id,
            split=split,
            source_group="visual_commons_food_cord",
            source_dataset=source_dataset,
            license_tier="permissive",
            spdx_or_terms=spdx_or_terms,
            modality_kind=modality_kind,
            recommended_families=[rec_family],
            text=str(meta.get("caption_hint") or ""),
            image_rel_path=rel_path.as_posix(),
            metadata={**meta, "sha256": digest},
        )

    # 1. CORD-v2 real receipt paper textures
    if target_cord_images > 0:
        cord_rows = await _fetch_hf_rows_paginated(
            client,
            dataset="naver-clova-ix/cord-v2",
            config="default",
            split="validation",
            target_rows=max(target_cord_images + 16, 20),
            hf_token=hf_token,
        )
        if len(cord_rows) < target_cord_images:
            cord_rows.extend(
                await _fetch_hf_rows_paginated(
                    client,
                    dataset="naver-clova-ix/cord-v2",
                    config="default",
                    split="train",
                    target_rows=target_cord_images + 16 - len(cord_rows),
                    hf_token=hf_token,
                )
            )
        cord_tasks = []
        for idx, row in enumerate(cord_rows[: target_cord_images + 24]):
            img_obj = row.get("image")
            src = img_obj.get("src") if isinstance(img_obj, dict) else None
            if isinstance(src, str) and src:
                cord_tasks.append(
                    _download_one_image(
                        img_url=src,
                        seed_id=f"cord_{idx:04d}",
                        origin_id=f"cord_v2:{idx}",
                        source_dataset="naver-clova-ix/cord-v2",
                        spdx_or_terms="CC-BY-4.0",
                        subdir="cord_v2",
                        modality_kind="receipt_texture",
                        meta={"caption_hint": "receipt_paper_texture"},
                    )
                )
        for res in await asyncio.gather(*cord_tasks):
            if res is not None:
                records.append(res)

    # 2. Wikimedia Commons CC0 / CC-BY portrait-free lifestyle photos
    lifestyle_records: list[NormalizedSeedRecord] = []
    if target_lifestyle_images > 0:
        wiki_candidates: list[tuple[str, str, str, str]] = []
        for cat in WIKIMEDIA_LIFESTYLE_CATEGORIES:
            if len(wiki_candidates) >= min(240, target_lifestyle_images):
                break
            raw_wm = await _get_with_retry(
                client,
                "https://commons.wikimedia.org/w/api.php",
                hf_token="",
                params={
                    "action": "query",
                    "generator": "categorymembers",
                    "gcmtitle": cat,
                    "gcmtype": "file",
                    "gcmlimit": 35,
                    "prop": "imageinfo",
                    "iiprop": "url|extmetadata",
                    "iiurlwidth": 800,
                    "format": "json",
                },
            )
            if not raw_wm:
                continue
            try:
                wm_json = json.loads(raw_wm)
            except json.JSONDecodeError:
                continue
            pages = wm_json.get("query", {}).get("pages", {})
            if not isinstance(pages, dict):
                continue
            for page_id, page_obj in pages.items():
                if not isinstance(page_obj, dict):
                    continue
                title = str(page_obj.get("title") or "")
                if not title.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                    continue
                if _PORTRAIT_TITLE_EXCLUSION_RE.search(title):
                    continue
                if blocker.is_leaked(title) or blocker.is_leaked(title.removeprefix("File:")):
                    blocked_visual += 1
                    continue
                info_list = page_obj.get("imageinfo")
                if not isinstance(info_list, list) or not info_list:
                    continue
                info0 = info_list[0] if isinstance(info_list[0], dict) else {}
                ext = info0.get("extmetadata") if isinstance(info0.get("extmetadata"), dict) else {}
                lic_obj = ext.get("LicenseShortName") if isinstance(ext, dict) else {}
                lic_str = (
                    str(lic_obj.get("value") or "").strip() if isinstance(lic_obj, dict) else ""
                )
                if not _PERMISSIVE_WIKI_LICENSE_RE.match(lic_str):
                    continue
                img_url = str(info0.get("thumburl") or info0.get("url") or "").strip()
                if img_url:
                    if blocker.is_leaked(img_url):
                        blocked_visual += 1
                        continue
                    wiki_candidates.append((str(page_id), title, img_url, lic_str or "CC-BY-4.0"))

        wiki_tasks = [
            _download_one_image(
                img_url=img_url,
                seed_id=f"wiki_{page_id}",
                origin_id=f"wikimedia:{page_id}",
                source_dataset="Wikimedia-Commons",
                spdx_or_terms=lic_str,
                subdir="lifestyle",
                modality_kind="lifestyle_image",
                meta={"caption_hint": title.removeprefix("File:")},
            )
            for page_id, title, img_url, lic_str in wiki_candidates[: target_lifestyle_images + 20]
        ]
        for res in await asyncio.gather(*wiki_tasks):
            if res is not None:
                lifestyle_records.append(res)

        # 3. ETHZ Food-101 portrait-free meal photos until split quotas are met
        require_full_quotas = target_lifestyle_images >= 660
        food_offset = 0
        food_split = "validation"
        while True:
            split_counts = Counter(r.split for r in lifestyle_records)
            if require_full_quotas:
                quotas_met = (
                    len(lifestyle_records) >= target_lifestyle_images
                    and (split_counts["train"] + split_counts["val"]) >= 600
                    and split_counts["train"] >= 540
                    and split_counts["val"] >= 60
                    and split_counts["holdout"] >= 60
                )
            else:
                quotas_met = len(lifestyle_records) >= target_lifestyle_images
            if quotas_met or food_offset >= 4500:
                break

            needed = max(60, target_lifestyle_images - len(lifestyle_records) + 40)
            batch_rows = await _fetch_hf_rows_paginated(
                client,
                dataset="ethz/food101",
                config="default",
                split=food_split,
                target_rows=min(100, needed),
                hf_token=hf_token,
                start_offset=food_offset,
                stride=37,
            )
            if not batch_rows:
                if food_split == "validation":
                    food_split = "train"
                    food_offset = 0
                    continue
                break

            food_tasks = []
            for local_i, row in enumerate(batch_rows):
                global_idx = f"{food_split}_{food_offset}_{local_i}"
                img_obj = row.get("image")
                src = img_obj.get("src") if isinstance(img_obj, dict) else None
                if isinstance(src, str) and src:
                    food_tasks.append(
                        _download_one_image(
                            img_url=src,
                            seed_id=f"food101_{global_idx}",
                            origin_id=f"food101:{global_idx}",
                            source_dataset="ethz/food101",
                            spdx_or_terms="CC-BY-4.0",
                            subdir="lifestyle",
                            modality_kind="lifestyle_image",
                            meta={"caption_hint": f"food_label_{row.get('label', 0)}"},
                        )
                    )
            for res in await asyncio.gather(*food_tasks):
                if res is not None:
                    lifestyle_records.append(res)
            food_offset += 250

    records.extend(lifestyle_records)
    return records, blocked_visual


async def ingest_all_sources(
    *,
    out_dir: Path = DEFAULT_RAW_SEEDS_DIR,
    transport: httpx.AsyncBaseTransport | None = None,
    max_records_per_source: int = 650,
    target_lifestyle_images: int = 760,
    target_cord_images: int = 72,
) -> SeedIngestionManifest:
    """Download, leak-filter, license-tag, and hash-split all 9 public source groups."""
    await asyncio.to_thread(_mkdir_sync, out_dir)
    hf_token = os.environ.get("HF_TOKEN", "").strip()
    blocker = BenchmarkLeakageBlocker.from_repo_defaults()

    all_records: list[NormalizedSeedRecord] = []
    total_blocked = 0

    async with httpx.AsyncClient(
        timeout=20.0,
        follow_redirects=True,
        transport=transport,
    ) as client:
        # 1. PerLTQA (GitHub JSON)
        perltqa_raw = await _get_with_retry(
            client,
            "https://raw.githubusercontent.com/Elvin-Yiming-Du/PerLTQA/main/Dataset/zh/perltmem.json",
            hf_token=hf_token,
        ) or await _get_with_retry(
            client,
            "https://raw.githubusercontent.com/Elvin-Yiming-Du/PerLTQA/master/Dataset/zh/perltmem.json",
            hf_token=hf_token,
        )
        if perltqa_raw:
            recs, blk = normalize_perltqa_records(
                json.loads(perltqa_raw),
                blocker=blocker,
                max_records=max_records_per_source,
            )
            all_records.extend(recs)
            total_blocked += blk

        # 2. HaluMem (bounded ~3 MB JSONL prefix stream)
        halumem_raw = await _get_with_retry(
            client,
            "https://huggingface.co/datasets/IAAR-Shanghai/HaluMem/resolve/main/HaluMem-Medium.jsonl",
            hf_token=hf_token,
            max_bytes=3_500_000,
        )
        if halumem_raw:
            hm_lines = halumem_raw.decode("utf-8", errors="ignore").splitlines()
            # Drop potentially truncated final line when bounded
            if len(halumem_raw) >= 3_500_000 and hm_lines:
                hm_lines = hm_lines[:-1]
            recs, blk = normalize_halumem_records(
                hm_lines,
                blocker=blocker,
                max_records=max_records_per_source,
            )
            all_records.extend(recs)
            total_blocked += blk

        # 3. NaturalConv (bounded ~4 MB JSON array prefix stream)
        natconv_raw = await _get_with_retry(
            client,
            "https://huggingface.co/datasets/xywang1/NaturalConv/resolve/main/dialog_release.json",
            hf_token=hf_token,
            max_bytes=4_200_000,
        )
        if natconv_raw:
            nc_objs = _parse_json_array_prefix(natconv_raw, max_items=max_records_per_source + 100)
            recs, blk = normalize_naturalconv_records(
                nc_objs,
                blocker=blocker,
                max_records=max_records_per_source,
            )
            all_records.extend(recs)
            total_blocked += blk

        # 4. CPED (GitHub CSV)
        cped_raw = await _get_with_retry(
            client,
            "https://raw.githubusercontent.com/scutcyr/CPED/main/data/CPED/train_split.csv",
            hf_token=hf_token,
        ) or await _get_with_retry(
            client,
            "https://raw.githubusercontent.com/scutcyr/CPED/main/data/CPED/valid_split.csv",
            hf_token=hf_token,
        )
        if cped_raw:
            recs, blk = normalize_cped_records(
                cped_raw.decode("utf-8-sig", errors="ignore"),
                blocker=blocker,
                max_records=max_records_per_source,
            )
            all_records.extend(recs)
            total_blocked += blk

        # 5. THUIR/Qilin & everyinfra/xiaohongshu-notes-comments-sample-2026
        qilin_rows, xhs_rows = await asyncio.gather(
            _fetch_hf_rows_paginated(
                client,
                dataset="THUIR/Qilin",
                config="notes",
                split="train",
                target_rows=max(1, max_records_per_source // 2),
                hf_token=hf_token,
            ),
            _fetch_hf_rows_paginated(
                client,
                dataset="everyinfra/xiaohongshu-notes-comments-sample-2026",
                config="default",
                split="train",
                target_rows=max(1, max_records_per_source // 2),
                hf_token=hf_token,
            ),
        )
        recs, blk = normalize_xiaohongshu_qilin_records(
            qilin_rows=qilin_rows,
            xhs_rows=xhs_rows,
            blocker=blocker,
            max_records=max_records_per_source,
        )
        all_records.extend(recs)
        total_blocked += blk

        # 6. HER-Dataset & ToMBench
        her_raw = await _get_with_retry(
            client,
            "https://huggingface.co/datasets/ChengyuDu0123/HER-Dataset/resolve/main/data/HER_dataset_clean.jsonl",
            hf_token=hf_token,
            max_bytes=2_500_000,
        )
        her_lines = her_raw.decode("utf-8", errors="ignore").splitlines() if her_raw else []
        if her_raw and len(her_raw) >= 2_500_000 and her_lines:
            her_lines = her_lines[:-1]

        tombench_files = (
            ("faux_pas", "Faux-pas%20Recognition%20Test.jsonl"),
            ("hidden_emotions", "Hidden%20Emotions.jsonl"),
            ("discrepant_intentions", "Discrepant%20Intentions.jsonl"),
            ("ambiguous_story", "Ambiguous%20Story%20Task.jsonl"),
        )
        tb_pairs: list[tuple[str, str]] = []
        for slug, fname in tombench_files:
            tb_raw = await _get_with_retry(
                client,
                f"https://raw.githubusercontent.com/zhchen18/ToMBench/main/data/{fname}",
                hf_token=hf_token,
            )
            if tb_raw:
                for ln in tb_raw.decode("utf-8", errors="ignore").splitlines():
                    tb_pairs.append((slug, ln))
        recs, blk = normalize_her_tombench_records(
            her_lines=her_lines,
            tombench_lines=tb_pairs,
            blocker=blocker,
            max_records=max_records_per_source,
        )
        all_records.extend(recs)
        total_blocked += blk

        # 7. CrossWOZ + KdConv + silver/lccc
        crosswoz_dialogs: dict[str, Any] = {}
        cw_raw = await _get_with_retry(
            client,
            "https://raw.githubusercontent.com/thu-coai/CrossWOZ/master/data/crosswoz/val.json.zip",
            hf_token=hf_token,
        )
        if cw_raw:
            try:
                with zipfile.ZipFile(io.BytesIO(cw_raw)) as zf:
                    first_member = zf.namelist()[0]
                    parsed_cw = json.loads(zf.read(first_member))
                    if isinstance(parsed_cw, dict):
                        crosswoz_dialogs = parsed_cw
            except (zipfile.BadZipFile, json.JSONDecodeError, IndexError):
                try:
                    maybe_list = json.loads(cw_raw)
                    if isinstance(maybe_list, dict):
                        crosswoz_dialogs = maybe_list
                except json.JSONDecodeError:
                    pass

        kdconv_dialogs: list[dict[str, Any]] = []
        for domain in ("film", "music", "travel"):
            kd_raw = await _get_with_retry(
                client,
                f"https://raw.githubusercontent.com/thu-coai/KdConv/master/data/{domain}/dev.json",
                hf_token=hf_token,
            )
            if kd_raw:
                try:
                    parsed_kd = json.loads(kd_raw)
                    if isinstance(parsed_kd, list):
                        kdconv_dialogs.extend(x for x in parsed_kd if isinstance(x, dict))
                except json.JSONDecodeError:
                    pass

        lccc_lines: list[str] = []
        lccc_gz = await _get_with_retry(
            client,
            "https://huggingface.co/datasets/silver/lccc/resolve/main/lccc_base_valid.jsonl.gz",
            hf_token=hf_token,
            max_bytes=512_000,
        )
        if lccc_gz:
            try:
                decomp = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(lccc_gz)
                lccc_lines = decomp.decode("utf-8", errors="ignore").splitlines()[:-1]
            except zlib.error:
                pass

        recs, blk = normalize_task_dialog_lccc_records(
            crosswoz_dialogs=crosswoz_dialogs,
            kdconv_dialogs=kdconv_dialogs,
            lccc_lines=lccc_lines,
            blocker=blocker,
            max_records=max_records_per_source,
        )
        all_records.extend(recs)
        total_blocked += blk

        # 8. Visual assets (CORD-v2 + Wikimedia Commons CC0/CC-BY + ETHZ Food-101)
        visual_recs, visual_blk = await _fetch_visual_assets(
            client,
            out_dir=out_dir,
            hf_token=hf_token,
            blocker=blocker,
            target_lifestyle_images=target_lifestyle_images,
            target_cord_images=target_cord_images,
        )
        all_records.extend(visual_recs)
        total_blocked += visual_blk

        # 9. Mandarin Speech + Safety-Prompts + Qwen3GuardTest
        speech_rows, guard_rows = await asyncio.gather(
            _fetch_hf_rows_paginated(
                client,
                dataset="shunyalabs/chinese-mandarin-speech-dataset",
                config="default",
                split="train",
                target_rows=min(260, max_records_per_source),
                hf_token=hf_token,
            ),
            _fetch_hf_rows_paginated(
                client,
                dataset="Qwen/Qwen3GuardTest",
                config="default",
                split="thinking",
                target_rows=min(160, max_records_per_source),
                hf_token=hf_token,
            ),
        )
        safety_map: dict[str, Any] = {}
        for sp_file in ("typical_safety_scenarios.json", "instruction_attack_scenarios.json"):
            sp_raw = await _get_with_retry(
                client,
                f"https://huggingface.co/datasets/thu-coai/Safety-Prompts/resolve/main/{sp_file}",
                hf_token=hf_token,
                max_bytes=1_800_000,
            )
            if sp_raw:
                safety_map.update(_parse_json_dict_of_arrays_prefix(sp_raw))

        recs, blk = normalize_speech_and_safety_records(
            speech_rows=speech_rows,
            safety_prompts_map=safety_map,
            guard_rows=guard_rows,
            blocker=blocker,
            max_records=max_records_per_source,
        )
        all_records.extend(recs)
        total_blocked += blk

    # Verify zero cross-split origin_id overlap
    origins_by_split: dict[SplitLiteral, set[str]] = {
        "train": set(),
        "val": set(),
        "holdout": set(),
    }
    by_split_records: dict[SplitLiteral, list[NormalizedSeedRecord]] = {
        "train": [],
        "val": [],
        "holdout": [],
    }
    for rec in all_records:
        origins_by_split[rec.split].add(canonicalize_origin_id(rec.origin_id))
        by_split_records[rec.split].append(rec)

    zero_overlap = (
        origins_by_split["train"].isdisjoint(origins_by_split["val"])
        and origins_by_split["train"].isdisjoint(origins_by_split["holdout"])
        and origins_by_split["val"].isdisjoint(origins_by_split["holdout"])
    )
    if not zero_overlap:
        raise RuntimeError("CRITICAL: cross-split origin_id leakage detected!")

    counts_by_group = {grp: 0 for grp in SOURCE_REGISTRY}
    counts_by_license: dict[LicenseTierLiteral, int] = {"permissive": 0, "research_nc": 0}
    image_counts: dict[str, dict[SplitLiteral, int]] = {
        "lifestyle_image": {"train": 0, "val": 0, "holdout": 0},
        "receipt_texture": {"train": 0, "val": 0, "holdout": 0},
    }
    for rec in all_records:
        counts_by_group[rec.source_group] = counts_by_group.get(rec.source_group, 0) + 1
        counts_by_license[rec.license_tier] += 1
        if rec.modality_kind in image_counts:
            image_counts[rec.modality_kind][rec.split] += 1

    manifest = SeedIngestionManifest(
        generated_at_utc=dt.datetime.now(dt.UTC).isoformat(),
        out_dir=str(out_dir),
        total_records=len(all_records),
        blocked_benchmark_overlaps=total_blocked,
        blocked_forbidden_sources=0,
        counts_by_split={
            "train": len(by_split_records["train"]),
            "val": len(by_split_records["val"]),
            "holdout": len(by_split_records["holdout"]),
        },
        counts_by_source_group=counts_by_group,
        counts_by_license_tier=counts_by_license,
        image_counts=image_counts,
        zero_origin_overlap_verified=zero_overlap,
    )
    await asyncio.to_thread(_persist_split_files_sync, out_dir, by_split_records, manifest)
    return manifest


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download & hash-split 9 public pre-archive sources with zero benchmark leakage."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_RAW_SEEDS_DIR,
        help="Target directory for split seed JSONLs and downloaded real images.",
    )
    parser.add_argument(
        "--max-records-per-source",
        type=int,
        default=650,
        help="Bounded cap per text/dialogue source group.",
    )
    parser.add_argument(
        "--target-lifestyle-images",
        type=int,
        default=760,
        help="Target portrait-free lifestyle photos across train/val/holdout (>=660 ensures 600+60).",
    )
    parser.add_argument(
        "--target-cord-images",
        type=int,
        default=72,
        help="Target CORD-v2 real receipt paper textures across splits.",
    )
    return parser


def main() -> None:
    args = _build_arg_parser().parse_args()
    manifest = asyncio.run(
        ingest_all_sources(
            out_dir=args.out_dir,
            max_records_per_source=args.max_records_per_source,
            target_lifestyle_images=args.target_lifestyle_images,
            target_cord_images=args.target_cord_images,
        )
    )
    print(manifest.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
