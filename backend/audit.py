"""
Structured Step-by-Step Model & MCP Audit Logger (`backend/audit.py`).

Records every Genie ReAct round, token breakdown (prompt, prefix-cached, reasoning, visible output),
tool call arguments, deterministic guardrail blocks/warnings, latency split (LLM vs DB/Tools),
and automatic loophole/lag flags — completely hidden from the consumer UI.

Outputs:
1. Neat box-drawn step trace in the backend terminal + `logs/audit_readable.log`
2. Machine-analyzable JSON Lines in `logs/genie_audit.jsonl` (or `/tmp/twiggy_logs` on Vercel)
3. In-memory ring buffer (last 50 traces) inspectable via `GET /api/audits/recent` or `scripts/inspect_audits.py`
"""

from __future__ import annotations

import collections
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.config import BASE_DIR, IS_VERCEL

LOG_DIR = Path("/tmp/twiggy_logs") if IS_VERCEL else (BASE_DIR / "logs")
JSONL_AUDIT_FILE = LOG_DIR / "genie_audit.jsonl"
READABLE_AUDIT_FILE = LOG_DIR / "audit_readable.log"

_RECENT_AUDITS: collections.deque[dict[str, Any]] = collections.deque(maxlen=50)
logger = logging.getLogger("twiggy.audit")


def _ensure_log_dir() -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def get_recent_audits(limit: int = 25) -> list[dict[str, Any]]:
    items = list(_RECENT_AUDITS)
    return list(reversed(items))[: max(1, min(limit, 50))]


def detect_turn_loopholes(trace: dict[str, Any]) -> list[str]:
    """Flag potential performance lags or behavioral loopholes for engineering review."""
    flags: list[str] = []
    rounds = trace.get("llm_rounds") or []
    tools = trace.get("tool_executions") or []

    for r in rounds:
        if r.get("finish_reason") == "length":
            flags.append(f"TRUNCATED_OUTPUT_ROUND_{r['round']}: max_tokens hit before completion")
        if r.get("latency_ms", 0) > 6000:
            flags.append(f"SLOW_LLM_ROUND_{r['round']}: {r['latency_ms']}ms")
        comp = max(1, int(r.get("completion_tokens", 0)))
        reas = int(r.get("reasoning_tokens", 0))
        if reas > 900 and (reas / comp) > 0.85:
            flags.append(f"HEAVY_REASONING_OVERHEAD_ROUND_{r['round']}: {reas} reasoning tokens")

    if len(rounds) >= 4:
        flags.append(f"HIGH_REACT_HOPS: {len(rounds)} LLM rounds in a single turn")

    tool_names = [t.get("tool") for t in tools]
    for t in tools:
        if not t.get("ok", True):
            flags.append(f"GUARDRAIL_INTERCEPTED_{t.get('tool', '').upper()}: {t.get('summary', '')}")
        if t.get("injection_sanitized"):
            flags.append(f"PROMPT_INJECTION_STRIPPED_IN_{t.get('tool', '').upper()}")

    if "add_to_cart" in tool_names and "preview_order" not in tool_names:
        last_add_ok = any(t.get("tool") == "add_to_cart" and t.get("ok") for t in tools)
        if last_add_ok:
            flags.append("MISSING_PREVIEW_AFTER_ADD_TO_CART: items added without calling preview_order")

    if not (trace.get("final_reply") or "").strip() and not trace.get("error"):
        flags.append("EMPTY_FINAL_REPLY: model returned blank text")

    return flags


def format_readable_turn_audit(trace: dict[str, Any]) -> str:
    lines: list[str] = []
    u = trace.get("user") or {}
    lines.append(
        f"\n┌── [GENIE AUDIT {trace.get('turn_id')}] {trace.get('timestamp')} | "
        f"User: {u.get('email')} ({u.get('city')} | profile_diet={u.get('profile_diet')} | "
        f"allergens={u.get('profile_allergens')} | budget=₹{u.get('budget')})"
    )
    if (
        u.get("effective_turn_diet") != u.get("profile_diet")
        or u.get("effective_turn_allergens") != u.get("profile_allergens")
    ):
        lines.append(
            f"│   Tightened Turn Guardrails: diet={u.get('effective_turn_diet')} | "
            f"allergens={u.get('effective_turn_allergens')}"
        )
    lines.append(f"│   User Message: {json.dumps(trace.get('user_message', ''), ensure_ascii=False)}")

    # Interleave rounds and their tool executions cleanly
    tools_by_round: dict[int, list[dict]] = collections.defaultdict(list)
    for t in trace.get("tool_executions") or []:
        tools_by_round[int(t.get("round", 1))].append(t)

    for r in trace.get("llm_rounds") or []:
        r_num = int(r["round"])
        cache_pct = (
            round((r["cached_tokens"] / r["prompt_tokens"]) * 100)
            if r.get("prompt_tokens")
            else 0
        )
        ttft_note = f", first_chunk={r['first_chunk_ms']}ms" if r.get("first_chunk_ms") is not None else ""
        lines.append(
            f"├── [Round {r_num} · {r.get('model')}] {r.get('latency_ms')}ms{ttft_note} | "
            f"in={r.get('prompt_tokens')} (cached={r.get('cached_tokens')} [{cache_pct}%]) | "
            f"out={r.get('completion_tokens')} (reasoning={r.get('reasoning_tokens')}) | "
            f"finish={r.get('finish_reason')} | ${r.get('cost_usd', 0):.5f}"
        )
        if r.get("requested_tools"):
            calls_str = ", ".join(
                f"{tc['name']}({json.dumps(tc['args'], ensure_ascii=False)})"
                for tc in r["requested_tools"]
            )
            lines.append(f"│   Model Action -> {calls_str}")
        if r.get("emitted_text"):
            preview = r["emitted_text"].replace("\n", " ")[:160]
            lines.append(f"│   Model Text   -> \"{preview}{'…' if len(r['emitted_text']) > 160 else ''}\"")

        for t in tools_by_round.get(r_num, []):
            status = "OK" if t.get("ok") else "BLOCKED"
            extra = []
            if t.get("injection_sanitized"):
                extra.append("injection_stripped=True")
            if t.get("blocked_by_safety_count"):
                extra.append(f"safety_filtered={t['blocked_by_safety_count']}")
            if t.get("llm_payload_chars"):
                extra.append(f"ctx={t['llm_payload_chars']} chars")
            extra_str = f" ({', '.join(extra)})" if extra else ""
            lines.append(
                f"│     ↳ [Tool · {t.get('tool')}] {t.get('duration_ms')}ms | {status} | "
                f"{t.get('summary')}{extra_str}"
            )

    tot = trace.get("totals") or {}
    tot_ms = max(0.1, float(tot.get("total_latency_ms", 0.0)))
    llm_ms = float(tot.get("llm_latency_ms", 0.0))
    tool_ms = float(tot.get("tool_latency_ms", 0.0))
    llm_share = min(100.0, round((llm_ms / tot_ms) * 100, 1))
    tool_share = min(100.0, round((tool_ms / tot_ms) * 100, 1))

    flags = trace.get("loophole_flags") or []
    if flags:
        lines.append(f"├── [AUDIT FLAGS] {', '.join(flags)}")
    if trace.get("error"):
        lines.append(f"├── [ERROR] {trace['error']}")

    lines.append(
        f"└── [SUMMARY] Total={tot.get('total_latency_ms')}ms "
        f"(LLM={round(llm_ms, 1)}ms [{llm_share}%] | DB/Tools={round(tool_ms, 1)}ms [{tool_share}%] | "
        f"TTFT={tot.get('ttft_ms')}ms) | Rounds={len(trace.get('llm_rounds') or [])} | "
        f"Tools={tot.get('tool_calls', 0)} | Cost=${tot.get('cost_usd', 0):.5f}\n"
    )
    return "\n".join(lines)


def record_genie_turn_audit(trace: dict[str, Any]) -> None:
    trace.setdefault("kind", "genie_turn")
    trace.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
    trace["loophole_flags"] = detect_turn_loopholes(trace)

    _RECENT_AUDITS.append(trace)
    readable = format_readable_turn_audit(trace)
    print(readable, flush=True)

    _ensure_log_dir()
    try:
        with open(JSONL_AUDIT_FILE, "a", encoding="utf-8") as jf:
            jf.write(json.dumps(trace, ensure_ascii=False) + "\n")
        with open(READABLE_AUDIT_FILE, "a", encoding="utf-8") as rf:
            rf.write(readable + "\n")
    except Exception as exc:
        logger.debug("Could not write audit file: %s", exc)


def record_mcp_tool_audit(
    *,
    user_email: str,
    city: str,
    diet: str,
    allergens: list[str],
    tool_name: str,
    args: dict[str, Any],
    ok: bool,
    duration_ms: float,
    detail: str,
) -> None:
    entry = {
        "kind": "external_mcp_call",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "user_email": user_email,
        "city": city,
        "diet": diet,
        "allergens": allergens,
        "tool": tool_name,
        "args": args,
        "ok": ok,
        "duration_ms": round(duration_ms, 1),
        "detail": detail,
    }
    _RECENT_AUDITS.append(entry)
    status_str = "OK" if ok else "BLOCKED"
    line = (
        f"[MCP AUDIT] {entry['timestamp']} | {user_email} ({city}|{diet}|allergens={allergens}) | "
        f"{tool_name}({json.dumps(args, ensure_ascii=False)}) -> {status_str} ({entry['duration_ms']}ms) | {detail}"
    )
    print(line, flush=True)

    _ensure_log_dir()
    try:
        with open(JSONL_AUDIT_FILE, "a", encoding="utf-8") as jf:
            jf.write(json.dumps(entry, ensure_ascii=False) + "\n")
        with open(READABLE_AUDIT_FILE, "a", encoding="utf-8") as rf:
            rf.write(line + "\n")
    except Exception:
        pass
