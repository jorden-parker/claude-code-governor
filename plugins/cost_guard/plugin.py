"""cost_guard plugin: Bedrock session/daily spend caps, retry-loop breaker, and statusLine widget."""

from __future__ import annotations

import json
import os
from pathlib import Path

from core.plugin_base import GovernorPlugin, HookResult
from core.state import calculate_usage_cost, classify_model_tier, env_float

RESET = "\033[0m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"
BOLD = "\033[1m"


def compute_transcript_cost(transcript_path: str, pricing: dict) -> tuple[float, dict]:
    path = Path(transcript_path)
    totals = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "turns": 0}
    if not path.exists():
        return 0.0, totals

    # Deduplicate streaming chunks by message id / requestId, keeping the final
    # (most complete) usage record for each API response.
    records_by_key: dict[str, tuple[str, dict]] = {}
    anonymous_records: list[tuple[str, dict]] = []

    with path.open("r", encoding="utf-8", errors="replace") as fh:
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

            model_id = msg.get("model") or entry.get("model") or "opus"
            dedup_key = msg.get("id") or entry.get("requestId") or entry.get("uuid")
            if dedup_key:
                records_by_key[str(dedup_key)] = (model_id, usage)
            else:
                anonymous_records.append((model_id, usage))

    total_usd = 0.0
    for model_id, usage in list(records_by_key.values()) + anonymous_records:
        tier = classify_model_tier(model_id)
        rates = pricing.get(tier, pricing.get("opus", {}))
        inp = int(usage.get("input_tokens", 0) or 0)
        out = int(usage.get("output_tokens", 0) or 0)
        cw = int(usage.get("cache_creation_input_tokens", 0) or 0)
        cr = int(usage.get("cache_read_input_tokens", 0) or 0)

        totals["input"] += inp
        totals["output"] += out
        totals["cache_write"] += cw
        totals["cache_read"] += cr
        totals["turns"] += 1

        total_usd += calculate_usage_cost(usage, rates)
    return total_usd, totals


def is_tool_error(event: dict) -> bool:
    resp = event.get("tool_response")
    if isinstance(resp, dict):
        if resp.get("is_error") is True:
            return True
        if resp.get("exitCode") not in (None, 0) or resp.get("exit_code") not in (None, 0):
            return True
    return event.get("is_error") is True


def progress_bar(pct: float, width: int = 10) -> str:
    clamped = max(0.0, min(100.0, pct))
    filled = int(round((clamped / 100.0) * width))
    return "█" * filled + "░" * (width - filled)


class Plugin(GovernorPlugin):
    name = "cost_guard"
    description = "Enforces session/daily USD caps, stops retry loops, and renders cost/context statusLine."
    hooks = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "statusLine")

    def _caps(self) -> tuple[float, float, float, float]:
        session_warn = env_float("CC_GOV_SESSION_WARN_USD", float(self.cfg.get("session_warn_usd", 3.0)))
        session_hard = env_float("CC_GOV_SESSION_HARD_CAP_USD", float(self.cfg.get("session_hard_cap_usd", 8.0)))
        daily_warn = float(self.cfg.get("daily_warn_usd", 20.0))
        daily_hard = float(self.cfg.get("daily_hard_cap_usd", 50.0))
        return session_warn, session_hard, daily_warn, daily_hard

    def _resolve_session_usd(self, session_id: str, event: dict, use_cached_fallback: bool = False) -> float | None:
        # Prefer Claude Code's authoritative cost reported via statusLine when fresh;
        # fall back to cached session spend or JSONL transcript estimation otherwise.
        auth_usd = self.store.get_authoritative_cost(session_id)
        if auth_usd is not None:
            return auth_usd
        transcript_path = event.get("transcript_path") or ""
        if transcript_path:
            pricing = self.full_config.get("pricing_per_million_usd", {})
            session_usd, _ = compute_transcript_cost(transcript_path, pricing)
            return session_usd
        if use_cached_fallback:
            meta = self.store.get_session_meta(session_id)
            return float(meta.get("last_usd") or 0.0)
        return None

    def _check_spend(
        self,
        session_id: str,
        session_usd: float,
        daily_usd: float,
        emit_warnings: bool = True,
    ) -> HookResult | None:
        session_warn, session_hard, daily_warn, daily_hard = self._caps()

        if session_hard > 0 and session_usd >= session_hard:
            return HookResult(
                stop_session=True,
                stop_reason=(
                    f"[cc-gov:cost_guard] SESSION CAP REACHED: ${session_usd:.2f} / ${session_hard:.2f}. "
                    "Run /clear or /compact, or restart with --budget <usd> / CC_GOV_BYPASS=1."
                ),
            )
        if daily_hard > 0 and daily_usd >= daily_hard:
            return HookResult(
                stop_session=True,
                stop_reason=(
                    f"[cc-gov:cost_guard] DAILY CAP REACHED: ${daily_usd:.2f} / ${daily_hard:.2f}. "
                    "Set CC_GOV_BYPASS=1 to override."
                ),
            )
        if not emit_warnings:
            return None
        if session_warn > 0 and session_usd >= session_warn and self.store.mark_warned(session_id, "session"):
            return HookResult(
                additional_context=(
                    f"[cc-gov:cost_guard] Budget notice: session ${session_usd:.2f} / ${session_hard:.2f} "
                    f"(today: ${daily_usd:.2f}). Wrap up or run /compact or /clear soon."
                )
            )
        if daily_warn > 0 and daily_usd >= daily_warn and self.store.mark_warned(session_id, "daily"):
            return HookResult(
                additional_context=(
                    f"[cc-gov:cost_guard] Daily budget notice: ${daily_usd:.2f} / ${daily_hard:.2f} today."
                )
            )
        return None

    def on_pre_tool_use(self, event: dict) -> HookResult | None:
        session_id = event.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "default"
        max_errors = int(self.cfg.get("max_consecutive_tool_errors", 5))
        meta = self.store.get_session_meta(session_id)
        streak = int(meta.get("error_streak") or 0)
        if max_errors > 0 and streak >= max_errors:
            return HookResult(
                stop_session=True,
                stop_reason=(
                    f"[cc-gov:cost_guard] CIRCUIT BREAKER: {streak} consecutive failing tool calls. "
                    "Stopping to avoid burning tokens in a retry loop. Inspect the root cause or set CC_GOV_BYPASS=1."
                ),
            )

        session_usd = self._resolve_session_usd(session_id, event, use_cached_fallback=True)
        if session_usd is None:
            return None
        daily_usd = max(self.store.get_daily_spend(), session_usd)
        return self._check_spend(session_id, session_usd, daily_usd, emit_warnings=False)

    def _handle_post_tool(self, event: dict, forced_error: bool = False) -> HookResult | None:
        session_id = event.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "default"
        max_errors = int(self.cfg.get("max_consecutive_tool_errors", 5))
        failed = forced_error or is_tool_error(event)
        streak = self.store.update_error_streak(session_id, failed)
        if max_errors > 0 and streak >= max_errors:
            return HookResult(
                stop_session=True,
                stop_reason=(
                    f"[cc-gov:cost_guard] CIRCUIT BREAKER: {streak} consecutive failing tool calls. "
                    "Stopping to avoid burning tokens in a retry loop. Inspect the root cause or set CC_GOV_BYPASS=1."
                ),
            )

        session_usd = self._resolve_session_usd(session_id, event, use_cached_fallback=False)
        if session_usd is None:
            return None

        daily_usd = self.store.record_spend(session_id, session_usd)
        return self._check_spend(session_id, session_usd, daily_usd, emit_warnings=True)

    def on_post_tool_use(self, event: dict) -> HookResult | None:
        return self._handle_post_tool(event, forced_error=False)

    def on_post_tool_use_failure(self, event: dict) -> HookResult | None:
        return self._handle_post_tool(event, forced_error=True)

    def on_status_line(self, event: dict) -> HookResult | None:
        model_info = event.get("model") or {}
        model_name = model_info.get("display_name") or model_info.get("id") or "Claude"
        effort_info = event.get("effort") or {}
        effort = effort_info.get("level") or os.environ.get("CLAUDE_CODE_EFFORT_LEVEL") or "med"
        total_cost = float((event.get("cost") or {}).get("total_cost_usd", 0.0) or 0.0)
        session_id = event.get("session_id") or os.environ.get("CLAUDE_SESSION_ID")
        if session_id and "cost" in event:
            self.store.record_authoritative_cost(session_id, total_cost)
        used_pct = float((event.get("context_window") or {}).get("used_percentage", 0.0) or 0.0)

        hard_cap = env_float("CC_GOV_SESSION_HARD_CAP_USD", float(self.cfg.get("session_hard_cap_usd", 8.0)))
        warn_cap = env_float("CC_GOV_SESSION_WARN_USD", float(self.cfg.get("session_warn_usd", 3.0)))
        warn_pct = float(self.cfg.get("context_warn_pct", 55))
        crit_pct = float(self.cfg.get("context_critical_pct", 70))

        cost_color = f"{BOLD}{RED}" if total_cost >= hard_cap else (YELLOW if total_cost >= warn_cap else GREEN)
        if used_pct >= crit_pct:
            ctx_color = f"{BOLD}{RED}"
            nudge = f" {BOLD}{RED}[/compact or /clear]{RESET}"
        elif used_pct >= warn_pct:
            ctx_color = YELLOW
            nudge = f" {YELLOW}[compact soon]{RESET}"
        else:
            ctx_color = GREEN
            nudge = ""

        sub_label = os.environ.get("CC_GOV_SUBAGENT_LABEL") or os.environ.get("CLAUDE_CODE_SUBAGENT_MODEL") or ""
        sub_part = f" {DIM}| sub:{sub_label}{RESET}" if sub_label else ""

        frag = (
            f"{CYAN}[{model_name} · {effort}]{RESET} "
            f"{cost_color}${total_cost:.2f}/${hard_cap:.2f}{RESET} "
            f"{DIM}|{RESET} "
            f"{ctx_color}Ctx {used_pct:.0f}% {progress_bar(used_pct)}{RESET}"
            f"{nudge}{sub_part}"
        )
        return HookResult(status_fragment=frag)
