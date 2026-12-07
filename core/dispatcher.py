"""Single in-process hook dispatcher for claude-code-governor."""

from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path

from core.plugin_base import GovernorPlugin, HookResult
from core.state import ROOT, StateStore, load_config

PLUGIN_ORDER = [
    "read_guard",
    "read_dedup",
    "output_compress",
    "cost_guard",
    "session_checkpoint",
    "fast_check",
]

EVENT_METHOD_MAP = {
    "SessionStart": "on_session_start",
    "PreToolUse": "on_pre_tool_use",
    "PostToolUse": "on_post_tool_use",
    "PostToolUseFailure": "on_post_tool_use_failure",
    "PreCompact": "on_pre_compact",
    "Stop": "on_stop",
    "statusLine": "on_status_line",
}


def discover_plugin_names(config: dict) -> list[str]:
    """Return enabled plugin names in deterministic order, plus any user-added plugins."""
    plugins_cfg = config.get("plugins", {})
    ordered: list[str] = []
    for name in PLUGIN_ORDER:
        if plugins_cfg.get(name, {}).get("enabled", False):
            ordered.append(name)
    # Also support custom plugins added under plugins/<name>/plugin.py
    plugins_dir = ROOT / "plugins"
    if plugins_dir.is_dir():
        for child in sorted(plugins_dir.iterdir()):
            if child.is_dir() and (child / "plugin.py").exists():
                if child.name not in ordered and plugins_cfg.get(child.name, {}).get("enabled", False):
                    ordered.append(child.name)
    return ordered


def load_plugins(config: dict, store: StateStore) -> list[GovernorPlugin]:
    loaded: list[GovernorPlugin] = []
    plugins_cfg = config.get("plugins", {})
    for name in discover_plugin_names(config):
        try:
            mod = importlib.import_module(f"plugins.{name}.plugin")
            cls = getattr(mod, "Plugin")
            loaded.append(cls(plugins_cfg.get(name, {}), config, store))
        except Exception as exc:
            sys.stderr.write(f"[cc-gov] Failed loading plugin '{name}': {exc}\n")
    return loaded


def dispatch_event(
    event_name: str,
    event: dict,
    config: dict | None = None,
    store: StateStore | None = None,
) -> tuple[int, str, str]:
    """
    Dispatch a Claude Code lifecycle event to all enabled plugins.

    Returns (exit_code, stdout_text, stderr_text).
    """
    if os.environ.get("CC_GOV_BYPASS") == "1" and event_name != "statusLine":
        return 0, "", ""

    cfg = config if config is not None else load_config()
    owns_store = store is None
    st = store if store is not None else StateStore()

    try:
        method_name = EVENT_METHOD_MAP.get(event_name)
        if not method_name:
            return 0, "", ""

        plugins = load_plugins(cfg, st)
        stderr_lines: list[str] = []

        if event_name == "PreToolUse":
            current_event = dict(event)
            updated_input: dict | None = None
            explicit_decision: str | None = None
            for plugin in plugins:
                res: HookResult | None = getattr(plugin, method_name)(current_event)
                if not res:
                    continue
                stderr_lines.extend(res.stderr_messages)
                if res.stop_session:
                    payload = {
                        "continue": False,
                        "stopReason": res.stop_reason or "Stopped by cc-gov",
                    }
                    return 0, json.dumps(payload) + "\n", "\n".join(stderr_lines) + ("\n" if stderr_lines else "")
                if res.permission_decision == "deny":
                    payload = {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": res.permission_reason or "Blocked by cc-gov",
                        }
                    }
                    return 0, json.dumps(payload) + "\n", "\n".join(stderr_lines) + ("\n" if stderr_lines else "")
                if res.updated_input is not None:
                    updated_input = res.updated_input
                    current_event["tool_input"] = updated_input
                    if res.permission_decision:
                        explicit_decision = res.permission_decision

            if updated_input is not None:
                hook_out: dict = {
                    "hookEventName": "PreToolUse",
                    "updatedInput": updated_input,
                }
                if explicit_decision:
                    hook_out["permissionDecision"] = explicit_decision
                payload = {"hookSpecificOutput": hook_out}
                return 0, json.dumps(payload) + "\n", "\n".join(stderr_lines) + ("\n" if stderr_lines else "")
            return 0, "", "\n".join(stderr_lines) + ("\n" if stderr_lines else "")

        if event_name in ("PostToolUse", "PostToolUseFailure"):
            hard_block = False
            stop_reasons: list[str] = []
            contexts: list[str] = []
            for plugin in plugins:
                res = getattr(plugin, method_name)(event)
                if not res:
                    continue
                stderr_lines.extend(res.stderr_messages)
                if res.stop_session:
                    stop_reasons.append(res.stop_reason or "Stopped by cc-gov")
                if res.additional_context:
                    contexts.append(res.additional_context)
                if res.hard_block:
                    hard_block = True
            stderr_text = "\n".join(stderr_lines) + ("\n" if stderr_lines else "")
            if stop_reasons:
                payload = {
                    "continue": False,
                    "stopReason": "\n".join(stop_reasons),
                }
                return 0, json.dumps(payload) + "\n", stderr_text
            if contexts:
                payload = {
                    "hookSpecificOutput": {
                        "hookEventName": event_name,
                        "additionalContext": "\n\n".join(contexts),
                    }
                }
                return 0, json.dumps(payload) + "\n", stderr_text
            return (2 if hard_block else 0), "", stderr_text

        if event_name == "SessionStart":
            contexts: list[str] = []
            for plugin in plugins:
                res = getattr(plugin, method_name)(event)
                if not res:
                    continue
                stderr_lines.extend(res.stderr_messages)
                if res.additional_context:
                    contexts.append(res.additional_context)
            stdout_text = ""
            if contexts:
                payload = {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": "\n\n".join(contexts),
                    }
                }
                stdout_text = json.dumps(payload) + "\n"
            return 0, stdout_text, "\n".join(stderr_lines) + ("\n" if stderr_lines else "")

        if event_name == "PreCompact":
            guidance_parts: list[str] = []
            for plugin in plugins:
                res = getattr(plugin, method_name)(event)
                if not res:
                    continue
                stderr_lines.extend(res.stderr_messages)
                if res.compaction_guidance:
                    guidance_parts.append(res.compaction_guidance)
            # PreCompact does NOT accept hookSpecificOutput.additionalContext;
            # plain text on stdout is appended as compaction guidance.
            stdout_text = ("\n\n".join(guidance_parts) + "\n") if guidance_parts else ""
            return 0, stdout_text, "\n".join(stderr_lines) + ("\n" if stderr_lines else "")

        if event_name == "Stop":
            block_reasons: list[str] = []
            for plugin in plugins:
                res = getattr(plugin, method_name)(event)
                if not res:
                    continue
                stderr_lines.extend(res.stderr_messages)
                if res.stop_block_reason:
                    block_reasons.append(res.stop_block_reason)
            stdout_text = ""
            if block_reasons:
                payload = {
                    "decision": "block",
                    "reason": "\n".join(block_reasons),
                }
                stdout_text = json.dumps(payload) + "\n"
            return 0, stdout_text, "\n".join(stderr_lines) + ("\n" if stderr_lines else "")

        if event_name == "statusLine":
            fragments: list[str] = []
            for plugin in plugins:
                res = getattr(plugin, method_name)(event)
                if res and res.status_fragment:
                    fragments.append(res.status_fragment)
            return 0, (" \033[2m|\033[0m ".join(fragments) + "\n") if fragments else "\n", ""

        return 0, "", ""
    finally:
        if owns_store:
            st.close()
