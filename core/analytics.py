"""Cost & savings analytics engine for `cc-gov report`."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from core.state import StateStore, classify_model_tier


def analyze_claude_transcripts(
    projects_dir: Path,
    pricing: dict,
    days: int = 7,
) -> dict:
    cutoff_ts = (dt.datetime.now() - dt.timedelta(days=days)).timestamp()
    by_tier = {
        "opus": {"usd": 0.0, "input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "turns": 0},
        "sonnet": {"usd": 0.0, "input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "turns": 0},
        "haiku": {"usd": 0.0, "input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "turns": 0},
    }
    session_count = 0
    seen_ids: set[str] = set()

    if projects_dir.exists():
        for jsonl in projects_dir.rglob("*.jsonl"):
            try:
                if jsonl.stat().st_mtime < cutoff_ts:
                    continue
            except OSError:
                continue

            had_usage = False
            with jsonl.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = entry.get("message") if isinstance(entry.get("message"), dict) else entry
                    usage = msg.get("usage")
                    if not isinstance(usage, dict):
                        continue
                    msg_id = msg.get("id") or entry.get("uuid")
                    if msg_id:
                        if msg_id in seen_ids:
                            continue
                        seen_ids.add(msg_id)

                    had_usage = True
                    tier = classify_model_tier(msg.get("model") or entry.get("model") or "opus")
                    bucket = by_tier[tier]
                    rates = pricing.get(tier, pricing.get("opus", {}))

                    inp = int(usage.get("input_tokens", 0) or 0)
                    out = int(usage.get("output_tokens", 0) or 0)
                    cw = int(usage.get("cache_creation_input_tokens", 0) or 0)
                    cr = int(usage.get("cache_read_input_tokens", 0) or 0)

                    bucket["input"] += inp
                    bucket["output"] += out
                    bucket["cache_write"] += cw
                    bucket["cache_read"] += cr
                    bucket["turns"] += 1
                    bucket["usd"] += (
                        inp * rates.get("input", 15.0)
                        + out * rates.get("output", 75.0)
                        + cw * rates.get("cache_write", 18.75)
                        + cr * rates.get("cache_read", 1.5)
                    ) / 1_000_000.0
            if had_usage:
                session_count += 1

    total_usd = sum(b["usd"] for b in by_tier.values())
    total_cache_read = sum(b["cache_read"] for b in by_tier.values())
    total_input_all = sum(b["input"] + b["cache_write"] + b["cache_read"] for b in by_tier.values())
    cache_hit_rate = (total_cache_read / total_input_all * 100.0) if total_input_all > 0 else 0.0

    return {
        "days": days,
        "sessions": session_count,
        "total_usd": total_usd,
        "avg_session_usd": (total_usd / session_count) if session_count else 0.0,
        "cache_hit_rate_pct": cache_hit_rate,
        "by_tier": by_tier,
    }


def format_report(transcript_stats: dict, savings_rows: list[dict]) -> str:
    lines = [
        f"=== claude-code-governor report (last {transcript_stats['days']} day(s)) ===",
        f"Sessions: {transcript_stats['sessions']} | "
        f"Est. Spend: ${transcript_stats['total_usd']:.2f} "
        f"(avg ${transcript_stats['avg_session_usd']:.2f}/session) | "
        f"Cache Hit Rate: {transcript_stats['cache_hit_rate_pct']:.1f}%",
        "",
        "Spend by Model Tier:",
    ]
    for tier, b in transcript_stats["by_tier"].items():
        if b["turns"] == 0:
            continue
        lines.append(
            f"  - {tier:6s}: ${b['usd']:6.2f} | {b['turns']:4d} turns | "
            f"in={b['input']:,} out={b['output']:,} cache_w={b['cache_write']:,} cache_r={b['cache_read']:,}"
        )

    lines.append("")
    lines.append("Governor Plugin Savings:")
    if not savings_rows:
        lines.append("  (no savings events recorded yet)")
    else:
        total_bytes = sum(int(r["saved_bytes"]) for r in savings_rows)
        est_tokens = total_bytes // 4
        for r in savings_rows:
            lines.append(
                f"  - {r['plugin']}.{r['event_type']}: {r['count']}x "
                f"({int(r['saved_bytes']) / 1024:.1f} KB saved)"
            )
        lines.append(f"  Total context saved: {total_bytes / 1024:.1f} KB (~{est_tokens:,} tokens)")
    return "\n".join(lines)


def build_report(projects_dir: Path, pricing: dict, store: StateStore, days: int = 7) -> str:
    stats = analyze_claude_transcripts(projects_dir, pricing, days=days)
    savings = store.get_savings_summary(days=days)
    return format_report(stats, savings)
