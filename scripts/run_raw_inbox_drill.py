#!/usr/bin/env python3
"""MindWeave End-to-End Raw Multi-Modal Inbox Drill CLI.

Feeds the raw chronological capture corpus (`tests/fixtures/raw_inbox_youth_corpus.json`)
through MindWeave's real capture, routing, gate policy, screenshot bubble filter,
bi-temporal supersession, photo-ticket back pairing, and chroma extraction pipeline,
and emits `src/mindweave/webapp/assets/v16/seed_bundle.json`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mindweave.modules.capture.application.inbox_drill import run_raw_inbox_drill  # noqa: E402

DEFAULT_CORPUS = REPO_ROOT / "tests" / "fixtures" / "raw_inbox_youth_corpus.json"
DEFAULT_ASSETS = REPO_ROOT / "src" / "mindweave" / "webapp" / "assets" / "v16"
DEFAULT_OUTPUT = DEFAULT_ASSETS / "seed_bundle.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Execute MindWeave's real raw-inbox ingestion drill and emit seed_bundle.json."
    )
    parser.add_argument(
        "--corpus",
        type=Path,
        default=DEFAULT_CORPUS,
        help=f"Input raw inbox corpus JSON (default: {DEFAULT_CORPUS})",
    )
    parser.add_argument(
        "--assets-dir",
        type=Path,
        default=DEFAULT_ASSETS,
        help=f"Directory containing yf_*.webp assets (default: {DEFAULT_ASSETS})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Output seed_bundle.json path (default: {DEFAULT_OUTPUT})",
    )
    args = parser.parse_args(argv)

    bundle = run_raw_inbox_drill(
        args.corpus,
        assets_dir=args.assets_dir,
        output_path=args.output,
    )
    trace = bundle["ingestion_trace"]
    print(f"[MindWeave Raw Inbox Drill] Wrote {args.output}")
    print(f"  Raw captures processed : {trace['total_raw_captures']} ({trace['modality_counts']})")
    print(
        f"  Archived personas      : {bundle['persona_count']} (core={bundle['core_persona_count']})"
    )
    print(f"  Multi-person splits    : {len(trace['multi_person_splits'])}")
    print(f"  Bi-temporal reversals  : {len(trace['temporal_reversals'])}")
    print(f"  Photo/video back pairs : {len(trace['photo_back_pairings'])}")
    print(f"  Silver shield blocks   : {len(trace['silver_shield_blocks'])}")
    for p in bundle["personas"]:
        print(
            f"  - {p['id']:12s} ({p['name']}, {p['tier']:7s}) | "
            f"voice={len(p['voice_memos'])} chat={len(p['chat_records'])} "
            f"photo={len(p['photo_records'])} shield={len(p['shield_logs'])} "
            f"care_days={len(p['care_days'])} facts={len(p['persona_description']['facts'])} "
            f"xrefs={len(p['cross_person_refs'])} temp_upd={len(p['temporal_updates'])}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
