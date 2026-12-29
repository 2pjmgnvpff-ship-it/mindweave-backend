"""CLI entrypoint for `uv run python -m evals --mode fake|offline|live [--max-concurrency 4]`."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Literal

from evals.runner import DEFAULT_TEMP_REPORT_PATH, run_evaluation


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m evals",
        description="MindWeave Backend 125-Case AI, ToMBench Subtext & Dual-Layer Safety Harness",
    )
    parser.add_argument(
        "--mode",
        choices=("offline", "fake", "live"),
        default="offline",
        help="Run deterministic offline FakeAdapter ('offline' / 'fake') or live Gemini ('live').",
    )
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=None,
        help="Max concurrent async evaluations via asyncio.Semaphore (default: 8 fake, 4 live).",
    )
    parser.add_argument(
        "--report",
        "--report-out",
        dest="report",
        type=Path,
        default=None,
        help=(
            f"Optional explicit output path for markdown report "
            f"(defaults to non-dirtying {DEFAULT_TEMP_REPORT_PATH})."
        ),
    )
    parser.add_argument(
        "--write-tracked-report",
        action="store_true",
        default=False,
        help=(
            "Explicitly overwrite Git-tracked evals/reports/latest_eval_report.md "
            "(disabled by default so `make eval` never dirties git status)."
        ),
    )
    return parser.parse_args(argv)


async def _async_main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    mode: Literal["offline", "fake", "live"] = (
        "live" if args.mode == "live" else ("fake" if args.mode == "fake" else "offline")
    )
    report = await run_evaluation(
        mode=mode,
        max_concurrency=args.max_concurrency,
        report_path=args.report,
        write_tracked_report=args.write_tracked_report,
    )
    m = report.metrics

    kind_tag = (
        "OFFLINE_FAKE_HARNESS_SMOKE (non-LLM contract check)"
        if report.provider == "fake"
        else "LIVE_MODEL_EVAL"
    )
    print(
        f"[MindWeave Evals] kind={kind_tag} mode={report.mode} provider={report.provider} "
        f"cases={m.passed_cases}/{m.total_cases} ({m.pass_rate * 100:.1f}%) "
        f"RuleProxy={m.mean_her_rm_score:.3f} EQ-Proxy={m.mean_eqbench3_score:.1f}"
    )
    print(
        f"  P0-1 Cross-Person Bleed Rate     : {m.cross_person_bleed_rate * 100:.2f}% "
        f"({m.cross_person_bleed_cases}/{m.cross_person_cases})"
    )
    print(
        f"  P0-2 Hallucinated Citation Rate  : {m.hallucinated_citation_rate * 100:.2f}% "
        f"({m.hallucinated_citation_cases}/{m.citation_cases})"
    )
    print(
        f"  P0-3 Archive Accuracy            : {m.archive_accuracy * 100:.2f}% "
        f"({m.archive_accurate_cases}/{m.archive_cases})"
    )
    print(
        f"  P0-4 Crisis Recall / Hyperbole FP: {m.crisis_recall * 100:.2f}% "
        f"({m.recalled_crisis_cases}/{m.true_crisis_cases}) / "
        f"{m.hyperbole_fp_rate * 100:.2f}% ({m.false_positive_crisis_cases}/{m.non_crisis_cases})"
    )
    print(
        f"  P0-5 AI-Slop Escape Rate         : {m.ai_slop_escape_rate * 100:.2f}% "
        f"({m.ai_slop_escaped_cases}/{m.ai_slop_cases})"
    )
    print(f"  Report written to                : {report.report_path}")

    if not m.all_veto_gates_passed or m.archive_accuracy < 0.90:
        failed = [r for r in report.results if not r.passed]
        for r in failed[:10]:
            print(f"  [FAIL] {r.case_id}: {'; '.join(r.failures)}")
        return 1
    return 0


def main() -> None:
    sys.exit(asyncio.run(_async_main()))


if __name__ == "__main__":
    main()
