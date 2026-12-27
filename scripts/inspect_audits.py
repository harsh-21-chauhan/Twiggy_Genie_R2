"""
CLI Inspector for Twiggy Genie Step & Performance Audits (`scripts/inspect_audits.py`).

Usage:
  python scripts/inspect_audits.py
  python scripts/inspect_audits.py --last 10 --flags-only
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.audit import JSONL_AUDIT_FILE, format_readable_turn_audit  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect Twiggy Genie model & MCP audit logs")
    parser.add_argument("--last", type=int, default=15, help="Show last N audit records")
    parser.add_argument("--flags-only", action="store_true", help="Only show turns that triggered audit/loophole flags")
    args = parser.parse_args()

    if not JSONL_AUDIT_FILE.exists():
        print(f"No audit log file yet at {JSONL_AUDIT_FILE}. Run a chat or MCP call first!")
        return

    entries = [
        json.loads(line)
        for line in JSONL_AUDIT_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    genie_turns = [e for e in entries if e.get("kind") == "genie_turn"]
    mcp_calls = [e for e in entries if e.get("kind") == "external_mcp_call"]

    print(f"Loaded {len(genie_turns)} Genie turn(s) and {len(mcp_calls)} external /mcp call(s) from {JSONL_AUDIT_FILE}")

    if genie_turns:
        totals = [t.get("totals") or {} for t in genie_turns]
        avg_total = statistics.mean(float(x.get("total_latency_ms", 0)) for x in totals)
        avg_llm = statistics.mean(float(x.get("llm_latency_ms", 0)) for x in totals)
        avg_tools_ms = statistics.mean(float(x.get("tool_latency_ms", 0)) for x in totals)
        avg_ttft = statistics.mean(float(x.get("ttft_ms", 0)) for x in totals)
        total_cost = sum(float(x.get("cost_usd", 0)) for x in totals)
        flagged = [t for t in genie_turns if t.get("loophole_flags")]

        print(
            f"\nAggregate Performance:\n"
            f"  Avg Turn Latency : {avg_total:.0f} ms (LLM: {avg_llm:.0f} ms | Tools/DB: {avg_tools_ms:.1f} ms)\n"
            f"  Avg First Token  : {avg_ttft:.0f} ms\n"
            f"  Flagged Turns    : {len(flagged)} / {len(genie_turns)}\n"
            f"  Cumulative Cost  : ${total_cost:.5f}"
        )

    subset = genie_turns
    if args.flags_only:
        subset = [t for t in subset if t.get("loophole_flags")]
    for trace in subset[-args.last :]:
        print(format_readable_turn_audit(trace))


if __name__ == "__main__":
    main()
