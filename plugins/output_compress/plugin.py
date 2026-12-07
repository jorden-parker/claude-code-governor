"""output_compress plugin: rewrites noisy Bash commands to route through bin/compact-cmd."""

from __future__ import annotations

import shlex

from core.plugin_base import GovernorPlugin, HookResult
from core.state import ROOT, get_cache_dir

COMPACT_BIN = str(ROOT / "bin" / "compact-cmd")


class Plugin(GovernorPlugin):
    name = "output_compress"
    description = "Rewrites verbose test, build, lint, and git commands through compact-cmd."
    hooks = ("PreToolUse",)

    def on_pre_tool_use(self, event: dict) -> HookResult | None:
        if event.get("tool_name") != "Bash":
            return None

        tool_input = event.get("tool_input") or {}
        command = (tool_input.get("command") or "").strip()
        if not command:
            return None

        if "compact-cmd" in command or "\n" in command or "<<" in command:
            return None
        if any(op in command for op in ("|", "&&", "||", ";", ">", "<", "$(", "`")):
            return None

        prefixes = self.cfg.get("wrap_prefixes", [])
        lowered = command.lower()
        if not any(lowered == p.lower() or lowered.startswith(p.lower() + " ") for p in prefixes):
            return None

        max_lines = int(self.cfg.get("max_lines", 120))
        max_chars = int(self.cfg.get("max_chars", 12000))
        log_dir = str(self.cfg.get("log_dir") or (get_cache_dir() / "logs"))
        session_id = event.get("session_id") or "default"

        wrapped = (
            f"{shlex.quote(COMPACT_BIN)} "
            f"--session-id {shlex.quote(session_id)} "
            f"--max-lines {max_lines} --max-chars {max_chars} "
            f"--log-dir {shlex.quote(log_dir)} "
            f"{shlex.quote(command)}"
        )
        updated = dict(tool_input)
        updated["command"] = wrapped
        # Intentionally omit permission_decision so Claude Code still applies normal permission checks.
        return HookResult(updated_input=updated)
