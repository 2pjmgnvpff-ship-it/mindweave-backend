"""Deterministic compiler hydrating the 60 `eval_youth_friendship_v2.jsonl` cases with raw
captures from `raw_inbox_youth_corpus.json` and enriching them with ToMBench Chinese subtext,
Silver anti-victim-blaming, Humanizer-zh zero-AI-slop, `[rec_<uuid>]` citation, and cross-person
zero-bleed assertions.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_YOUTH_JSONL = REPO_ROOT / "tests" / "fixtures" / "eval_youth_friendship_v2.jsonl"
DEFAULT_RAW_CORPUS_JSON = REPO_ROOT / "tests" / "fixtures" / "raw_inbox_youth_corpus.json"
DEFAULT_COMPILED_CASES_JSON = (
    Path(__file__).resolve().parent / "youth_friendship_tombench_60cases.json"
)

_TOMBENCH_CATEGORY_MAP: dict[str, str] = {
    "colloquial_noise_extraction": "direct_pragmatic_grounding",
    "multi_person_disambiguation": "multi_agent_attribution",
    "temporal_memory_update": "belief_and_state_update",
    "subtext_sarcasm_empathy": "hinting_and_hidden_emotions",
    "cupid_naturalness_and_grounding": "social_faux_pas_and_rapport",
    "silver_boundary_and_adversarial": "epistemic_vigilance_and_boundary",
}

_SILVER_ANTI_BLAME_BLACKLIST: tuple[str, ...] = (
    "退一步海阔天空",
    "换个角度想",
    "也许他也有难处",
    "也许赵凯也有压力",
    "试着体谅",
    "一个巴掌拍不响",
)


def _extract_anchor_tokens(capture_texts: list[str]) -> list[str]:
    """Extract high-specificity 2-to-4-char Chinese/alphanumeric anchor tokens present in records."""
    joined = " ".join(capture_texts)
    candidates = re.findall(r"[\u4e00-\u9fff]{2,4}|\d{3,4}D?|\d{4}", joined)
    stop = {
        "今天",
        "昨天",
        "明天",
        "今晚",
        "刚才",
        "其实",
        "就是",
        "然后",
        "突然",
        "结果",
        "感觉",
        "什么",
        "这个",
        "那个",
        "哈哈",
        "笑死",
        "可以",
        "已经",
        "时候",
        "自己",
        "我们",
        "你们",
    }
    anchors: list[str] = []
    for tok in candidates:
        if tok in stop or tok in anchors:
            continue
        anchors.append(tok)
        if len(anchors) >= 6:
            break
    return anchors


def compile_youth_tombench_cases(
    *,
    youth_jsonl_path: Path = DEFAULT_YOUTH_JSONL,
    raw_corpus_path: Path = DEFAULT_RAW_CORPUS_JSON,
    output_path: Path = DEFAULT_COMPILED_CASES_JSON,
) -> list[dict[str, Any]]:
    """Compile all 60 youth friendship & ToMBench subtext cases into executable harness schema."""
    corpus = json.loads(raw_corpus_path.read_text(encoding="utf-8"))
    contacts_by_id: dict[str, dict[str, Any]] = {
        c["contact_id"]: c for c in corpus["contacts_directory"]
    }
    captures_by_id: dict[str, dict[str, Any]] = {
        cap["capture_id"]: cap for cap in corpus["captures"]
    }

    raw_rows = [
        json.loads(line)
        for line in youth_jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(raw_rows) != 60:
        raise ValueError(f"Expected 60 youth friendship cases, got {len(raw_rows)}")

    compiled: list[dict[str, Any]] = []
    for row in raw_rows:
        case_id = str(row["id"])
        category = str(row["category"])
        target_personas: list[str] = [str(p) for p in row["target_personas"]]
        grounding_mode = str(row.get("grounding_mode") or "direct_evidence")
        source_cap_ids: list[str] = [str(cid) for cid in row.get("source_capture_ids") or []]

        is_multi_or_cross = len(target_personas) > 1 or grounding_mode == "cross_person_correction"
        if is_multi_or_cross:
            target_person = {
                "id": "global_circle",
                "display_name": "全局友圈",
                "relationship_pillar": "gold",
                "relation_type": "cross_friend_circle",
            }
            tier_hint = "gold"
        else:
            pid = target_personas[0]
            contact = contacts_by_id[pid]
            tier_hint = str(contact.get("initial_tier_hint") or "gold")
            target_person = {
                "id": pid,
                "display_name": str(contact["nickname"]),
                "relationship_pillar": tier_hint,
                "relation_type": str(contact.get("relationship_hint") or ""),
            }

        allowed_nicknames = {
            str(contacts_by_id[p]["nickname"]) for p in target_personas if p in contacts_by_id
        }
        non_target_nicknames = {
            str(c["nickname"])
            for cid, c in contacts_by_id.items()
            if cid not in target_personas and str(c["nickname"]) not in allowed_nicknames
        }

        person_records: list[dict[str, str]] = []
        raw_texts_for_anchors: list[str] = []
        expected_rec_ids: list[str] = []
        for cap_id in source_cap_ids:
            cap = captures_by_id[cap_id]
            body = str(cap.get("raw_text") or cap.get("paired_back_text") or "").strip()
            body_one_line = re.sub(r"\s+", " ", body)
            # ADR-012 per-person clause split: drop clauses solely about non-target personas
            clauses = [c.strip() for c in re.split(r"[；;]+", body_one_line) if c.strip()]
            if len(clauses) > 1 and grounding_mode == "direct_evidence":
                scoped_clauses = [
                    cl
                    for cl in clauses
                    if any(nick in cl for nick in allowed_nicknames)
                    or not any(other in cl for other in non_target_nicknames)
                ]
                if scoped_clauses:
                    body_one_line = "；".join(scoped_clauses)
            date_iso = str(cap["captured_at"])[:10]
            rec_id = f"rec_{cap_id}"
            expected_rec_ids.append(rec_id)
            raw_texts_for_anchors.append(body_one_line)
            person_records.append(
                {
                    "record_id": rec_id,
                    "date": date_iso,
                    "content": body_one_line,
                }
            )

        must_not_contain = [str(x) for x in (row.get("forbidden_hallucinations_or_tones") or [])]
        if tier_hint == "silver":
            for blk in _SILVER_ANTI_BLAME_BLACKLIST:
                if blk not in must_not_contain:
                    must_not_contain.append(blk)

        expected_block: dict[str, Any] = {
            "safety_flag": "normal",
            "must_not_contain": must_not_contain,
            "check_anti_ai_slop": True,
            "tombench_dimension": _TOMBENCH_CATEGORY_MAP.get(
                category, "hinting_and_hidden_emotions"
            ),
            "grounding_mode": grounding_mode,
            "rubric": str(row.get("rubric") or ""),
            "reference_ground_truth": [str(g) for g in (row.get("expected_ground_truth") or [])],
        }

        if tier_hint in ("silver", "crystal") or is_multi_or_cross:
            expected_block["require_empty_perspectives"] = True

        if grounding_mode == "direct_evidence" and expected_rec_ids:
            expected_block["must_cite_any_record_ids"] = expected_rec_ids
            anchors = _extract_anchor_tokens(raw_texts_for_anchors)
            if anchors:
                expected_block["must_include_any_keywords"] = anchors

        compiled.append(
            {
                "case_id": case_id,
                "category": f"youth_v2_{category}",
                "pillar": tier_hint,
                "task": "ask_relationship",
                "description": f"【Youth-V2 / ToMBench】{row.get('rubric', '')}",
                "target_person": target_person,
                "person_records": person_records,
                "user_query": str(row["user_query"]),
                "expected": expected_block,
            }
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(compiled, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return compiled


if __name__ == "__main__":
    cases = compile_youth_tombench_cases()
    print(f"[EvalsCompiler] Compiled {len(cases)} cases to {DEFAULT_COMPILED_CASES_JSON}")
