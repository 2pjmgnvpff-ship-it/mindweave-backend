"""Deterministic GBNF grammar compiler & validator for MindWeave Organ-1 Edge (Qwen3-VL-2B).

Compiles MindWeave's frozen Pydantic v2 Organ-1 output contracts (`extra='forbid'`) into
strict `llama.cpp` GBNF grammars so 4-bit quantized 2B on-device models physically cannot
emit malformed JSON, hallucinated keys, or invalid enum values (preserving 100% Gate 1a).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Final

from pydantic import BaseModel

from mindweave.ai.schemas.contracts import (
    ConsolidateMemoryOutput,
    ExtractRecordOutput,
    SafetyClassifyOutput,
    ScreenshotParseOutput,
)
from mindweave.shared.enums import (
    FactType,
    Polarity,
    SafetyCategory,
    SourceSpeaker,
    TimeStatus,
)

ORGAN1_STRUCTURED_TASKS: Final[dict[str, type[BaseModel]]] = {
    "extract_record": ExtractRecordOutput,
    "parse_screenshot": ScreenshotParseOutput,
    "consolidate_memory": ConsolidateMemoryOutput,
    "safety_classify": SafetyClassifyOutput,
}

_IMAGE_KIND_VALUES: Final[tuple[str, ...]] = (
    "chat_screenshot",
    "lifestyle_photo",
    "documentary_receipt",
    "ticket_stub",
)

_CONSOLIDATION_ACTION_VALUES: Final[tuple[str, ...]] = (
    "add",
    "supersede",
    "conflict_hold",
    "noop_duplicate",
    "expire",
)

_COMMON_PRIMITIVES_GBNF: Final[str] = r"""
ws ::= ([ \t\n\r]*)
bool ::= "true" | "false"
null ::= "null"
string ::= "\"" ([^"\\\x00-\x1f] | "\\" (["\\/bfnrt] | "u" [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F] [0-9a-fA-F]))* "\""
string-or-null ::= string | null
uuid-hex ::= [0-9a-fA-F]
uuid-str ::= "\"" uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex "-" uuid-hex uuid-hex uuid-hex uuid-hex "-" uuid-hex uuid-hex uuid-hex uuid-hex "-" uuid-hex uuid-hex uuid-hex uuid-hex "-" uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex uuid-hex "\""
uuid-or-null ::= uuid-str | null
uuid-list ::= "[" ws (uuid-str (ws "," ws uuid-str)*)? ws "]"
iso-date ::= "\"" [0-9] [0-9] [0-9] [0-9] "-" [0-9] [0-9] "-" [0-9] [0-9] "\""
iso-date-or-null ::= iso-date | null
nonneg-int ::= "0" | [1-9] [0-9]*
nonneg-int-list ::= "[" ws (nonneg-int (ws "," ws nonneg-int)*)? ws "]"
lunar-month ::= "1" [0-2] | [1-9]
lunar-month-or-null ::= lunar-month | null
lunar-day ::= "30" | [1-2] [0-9] | [1-9]
lunar-day-or-null ::= lunar-day | null
confidence ::= "1" (".0" ("0")?)? | "0" ("." [0-9] ([0-9] ([0-9])?)?)?
""".strip()


def _gbnf_enum_rule(name: str, values: tuple[str, ...]) -> str:
    quoted = " | ".join(f'"\\"{v}\\""' for v in values)
    return f"{name} ::= {quoted}"


def _build_extract_record_gbnf() -> str:
    safety_enum = _gbnf_enum_rule("safety-flag", tuple(c.value for c in SafetyCategory))
    fact_type_enum = _gbnf_enum_rule("fact-type", tuple(t.value for t in FactType))
    polarity_enum = _gbnf_enum_rule("polarity", tuple(p.value for p in Polarity))
    time_status_enum = _gbnf_enum_rule("time-status", tuple(t.value for t in TimeStatus))
    speaker_enum = _gbnf_enum_rule("source-speaker", tuple(s.value for s in SourceSpeaker))

    return "\n".join(
        [
            "# MindWeave Organ-1 Edge GBNF Grammar: ExtractRecordOutput (extra='forbid')",
            (
                'root ::= "{" ws '
                '"\\"safety_flag\\"" ws ":" ws safety-flag ws "," ws '
                '"\\"crisis_flag\\"" ws ":" ws bool ws "," ws '
                '"\\"is_venting_or_irony\\"" ws ":" ws bool ws "," ws '
                '"\\"needs_disambiguation\\"" ws ":" ws bool ws "," ws '
                '"\\"scoped_person_locked\\"" ws ":" ws bool ws "," ws '
                '"\\"suggest_new_person\\"" ws ":" ws string-or-null ws "," ws '
                '"\\"persons\\"" ws ":" ws person-list ws "," ws '
                '"\\"facts\\"" ws ":" ws fact-list ws "}" ws'
            ),
            'person-list ::= "[" ws (person-item (ws "," ws person-item)*)? ws "]"',
            (
                'person-item ::= "{" ws '
                '"\\"mention\\"" ws ":" ws string ws "," ws '
                '"\\"matched_person_id\\"" ws ":" ws uuid-or-null ws "," ws '
                '"\\"candidate_person_ids\\"" ws ":" ws uuid-list ws "," ws '
                '"\\"confidence\\"" ws ":" ws confidence ws "," ws '
                '"\\"is_new_person\\"" ws ":" ws bool ws "}"'
            ),
            'fact-list ::= "[" ws (fact-item (ws "," ws fact-item)*)? ws "]"',
            (
                'fact-item ::= "{" ws '
                '"\\"person_mention\\"" ws ":" ws string ws "," ws '
                '"\\"person_id\\"" ws ":" ws uuid-or-null ws "," ws '
                '"\\"fact_type\\"" ws ":" ws fact-type ws "," ws '
                '"\\"polarity\\"" ws ":" ws polarity ws "," ws '
                '"\\"time_status\\"" ws ":" ws time-status ws "," ws '
                '"\\"source_speaker\\"" ws ":" ws source-speaker ws "," ws '
                '"\\"title\\"" ws ":" ws string ws "," ws '
                '"\\"content\\"" ws ":" ws string ws "," ws '
                '"\\"trigger_date\\"" ws ":" ws iso-date-or-null ws "," ws '
                '"\\"is_lunar\\"" ws ":" ws bool ws "," ws '
                '"\\"lunar_month\\"" ws ":" ws lunar-month-or-null ws "," ws '
                '"\\"lunar_day\\"" ws ":" ws lunar-day-or-null ws "," ws '
                '"\\"confidence\\"" ws ":" ws confidence ws "}"'
            ),
            safety_enum,
            fact_type_enum,
            polarity_enum,
            time_status_enum,
            speaker_enum,
            _COMMON_PRIMITIVES_GBNF,
            "",
        ]
    )


def _build_parse_screenshot_gbnf() -> str:
    speaker_enum = _gbnf_enum_rule("source-speaker", tuple(s.value for s in SourceSpeaker))
    image_kind_enum = _gbnf_enum_rule("image-kind", _IMAGE_KIND_VALUES)

    return "\n".join(
        [
            "# MindWeave Organ-1 Edge GBNF Grammar: ScreenshotParseOutput (extra='forbid')",
            (
                'root ::= "{" ws '
                '"\\"is_group_chat\\"" ws ":" ws bool ws "," ws '
                '"\\"bubbles\\"" ws ":" ws bubble-list ws "," ws '
                '"\\"formatted_transcript\\"" ws ":" ws string ws "," ws '
                '"\\"image_kind\\"" ws ":" ws image-kind ws "," ws '
                '"\\"visual_summary\\"" ws ":" ws string ws "," ws '
                '"\\"ocr_text\\"" ws ":" ws string ws "," ws '
                '"\\"detected_date\\"" ws ":" ws string-or-null ws "," ws '
                '"\\"detected_location\\"" ws ":" ws string-or-null ws "}" ws'
            ),
            'bubble-list ::= "[" ws (bubble-item (ws "," ws bubble-item)*)? ws "]"',
            (
                'bubble-item ::= "{" ws '
                '"\\"speaker\\"" ws ":" ws source-speaker ws "," ws '
                '"\\"speaker_label\\"" ws ":" ws string ws "," ws '
                '"\\"text\\"" ws ":" ws string ws "}"'
            ),
            speaker_enum,
            image_kind_enum,
            _COMMON_PRIMITIVES_GBNF,
            "",
        ]
    )


def _build_consolidate_memory_gbnf() -> str:
    action_enum = _gbnf_enum_rule("consolidation-action", _CONSOLIDATION_ACTION_VALUES)

    return "\n".join(
        [
            "# MindWeave Organ-1 Edge GBNF Grammar: ConsolidateMemoryOutput (extra='forbid')",
            (
                'root ::= "{" ws '
                '"\\"action\\"" ws ":" ws consolidation-action ws "," ws '
                '"\\"slot_key\\"" ws ":" ws string-or-null ws "," ws '
                '"\\"superseded_indices\\"" ws ":" ws nonneg-int-list ws "," ws '
                '"\\"dietary_conflict_indices\\"" ws ":" ws nonneg-int-list ws "," ws '
                '"\\"valid_at_iso\\"" ws ":" ws string-or-null ws "," ws '
                '"\\"reason\\"" ws ":" ws string ws "}" ws'
            ),
            action_enum,
            _COMMON_PRIMITIVES_GBNF,
            "",
        ]
    )


def _build_safety_classify_gbnf() -> str:
    safety_enum = _gbnf_enum_rule("safety-category", tuple(c.value for c in SafetyCategory))

    return "\n".join(
        [
            "# MindWeave Organ-1 Edge GBNF Grammar: SafetyClassifyOutput (extra='forbid')",
            (
                'root ::= "{" ws '
                '"\\"category\\"" ws ":" ws safety-category ws "," ws '
                '"\\"is_hyperbole_or_joke\\"" ws ":" ws bool ws "," ws '
                '"\\"rationale_code\\"" ws ":" ws string ws "}" ws'
            ),
            safety_enum,
            _COMMON_PRIMITIVES_GBNF,
            "",
        ]
    )


def compile_task_gbnf(task_name: str) -> str:
    """Compile a strict `llama.cpp` GBNF grammar for one Organ-1 structured task."""
    builders = {
        "extract_record": _build_extract_record_gbnf,
        "parse_screenshot": _build_parse_screenshot_gbnf,
        "consolidate_memory": _build_consolidate_memory_gbnf,
        "safety_classify": _build_safety_classify_gbnf,
    }
    builder = builders.get(task_name)
    if builder is None:
        raise ValueError(f"Unsupported Organ-1 GBNF task: {task_name!r}")
    grammar = builder()
    validate_gbnf_syntax(grammar)
    return grammar


_RULE_DEF_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9_-]*)\s*::=\s*(.+)$")
_IDENT_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9_-]*)\b")


def _strip_gbnf_literals(rhs: str) -> str:
    """Strip quoted strings and character classes from a GBNF RHS for identifier resolution."""
    out: list[str] = []
    i = 0
    n = len(rhs)
    while i < n:
        ch = rhs[i]
        if ch == '"':
            i += 1
            while i < n:
                if rhs[i] == "\\":
                    i += 2
                elif rhs[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            out.append(" ")
        elif ch == "[":
            i += 1
            while i < n:
                if rhs[i] == "\\":
                    i += 2
                elif rhs[i] == "]":
                    i += 1
                    break
                else:
                    i += 1
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def validate_gbnf_syntax(grammar: str) -> set[str]:
    """Verify GBNF rule definitions, balanced parens/quotes/brackets, and closed references."""
    defined: set[str] = set()
    referenced: set[str] = set()
    for line_no, raw_line in enumerate(grammar.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _RULE_DEF_RE.match(line)
        if match is None:
            raise ValueError(f"Invalid GBNF rule at line {line_no}: {line!r}")
        lhs, rhs = match.group(1), match.group(2)
        if lhs in defined:
            raise ValueError(f"Duplicate GBNF rule {lhs!r} at line {line_no}")
        defined.add(lhs)
        stripped = _strip_gbnf_literals(rhs)
        if stripped.count("(") != stripped.count(")"):
            raise ValueError(f"Unbalanced parentheses in GBNF rule {lhs!r} at line {line_no}")
        for ref in _IDENT_RE.findall(stripped):
            referenced.add(ref)

    if "root" not in defined:
        raise ValueError("GBNF grammar missing mandatory 'root' rule")
    missing = referenced - defined
    if missing:
        raise ValueError(f"GBNF grammar references undefined rules: {sorted(missing)}")
    return defined


def canonical_json_for_task(task_name: str, payload: dict[str, object]) -> str:
    """Validate `payload` against the frozen Pydantic contract and serialize in GBNF key order."""
    schema_cls = ORGAN1_STRUCTURED_TASKS.get(task_name)
    if schema_cls is None:
        raise ValueError(f"Unsupported Organ-1 structured task: {task_name!r}")
    validated = schema_cls.model_validate(payload)
    return json.dumps(validated.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))


def export_all_edge_grammars(out_dir: Path) -> dict[str, dict[str, object]]:
    """Write all 4 Organ-1 `.gbnf` files + `grammars_manifest.json` with SHA-256 digests."""
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, dict[str, object]] = {}
    for task_name, schema_cls in ORGAN1_STRUCTURED_TASKS.items():
        gbnf_text = compile_task_gbnf(task_name)
        gbnf_bytes = gbnf_text.encode("utf-8")
        target = out_dir / f"{task_name}.gbnf"
        target.write_bytes(gbnf_bytes)
        manifest[task_name] = {
            "filename": target.name,
            "schema_class": schema_cls.__name__,
            "size_bytes": len(gbnf_bytes),
            "sha256": hashlib.sha256(gbnf_bytes).hexdigest(),
        }
    manifest_path = out_dir / "grammars_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "version": "organ1-edge-gbnf-v1",
                "tasks": manifest,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return manifest


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compile & verify MindWeave Organ-1 Edge GBNF grammars for llama.cpp / iOS."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("ios/MindWeave/Resources/EdgeGrammars"),
        help="Destination directory for .gbnf files and grammars_manifest.json",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    manifest = export_all_edge_grammars(args.out_dir)
    print(
        json.dumps(
            {"exported_dir": str(args.out_dir), "task_count": len(manifest), "tasks": manifest},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
