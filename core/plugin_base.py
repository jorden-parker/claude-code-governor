"""Base plugin contract for claude-code-governor."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.state import StateStore


@dataclass
class HookResult:
    """Normalized return value from a plugin handler."""

    # PreToolUse
    permission_decision: str | None = None  # "allow" | "deny" | "ask" | "defer"
    permission_reason: str | None = None
    updated_input: dict[str, Any] | None = None

    # SessionStart / PostToolUse / PostToolUseFailure (hookSpecificOutput.additionalContext)
    additional_context: str | None = None

    # PreCompact (plain text stdout appended as compaction guidance)
    compaction_guidance: str | None = None

    # Stop (decision: "block" + reason)
    stop_block_reason: str | None = None

    # Universal hard halt (emits {"continue": false, "stopReason": ...} with exit 0)
    stop_session: bool = False
    stop_reason: str | None = None

    # General warnings or legacy exit-code-2 block
    stderr_messages: list[str] = field(default_factory=list)
    hard_block: bool = False

    # statusLine fragment
    status_fragment: str | None = None


class GovernorPlugin:
    """Subclass this to add a plugin under plugins/<name>/plugin.py."""

    name: str = "base"
    description: str = ""
    hooks: tuple[str, ...] = ()

    def __init__(self, plugin_config: dict, full_config: dict, store: StateStore) -> None:
        self.cfg = plugin_config
        self.full_config = full_config
        self.store = store

    def on_session_start(self, event: dict) -> HookResult | None:
        return None

    def on_pre_tool_use(self, event: dict) -> HookResult | None:
        return None

    def on_post_tool_use(self, event: dict) -> HookResult | None:
        return None

    def on_post_tool_use_failure(self, event: dict) -> HookResult | None:
        return None

    def on_pre_compact(self, event: dict) -> HookResult | None:
        return None

    def on_stop(self, event: dict) -> HookResult | None:
        return None

    def on_status_line(self, event: dict) -> HookResult | None:
        return None
