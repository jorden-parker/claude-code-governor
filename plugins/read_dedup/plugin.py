"""read_dedup plugin: compaction-aware re-read guard + lightweight symbol outline index."""

from __future__ import annotations

import re
from pathlib import Path

from core.plugin_base import GovernorPlugin, HookResult

# Lightweight regex symbol extractors (zero external dependencies)
SYMBOL_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|enum)\s+([A-Za-z0-9_]+)"),
    re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z0-9_]+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z0-9_]+)\s*=>"),
    re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z0-9_]+)\s*\("),
    re.compile(r"^\s*class\s+([A-Za-z0-9_]+)"),
    re.compile(r"^\s*func\s+(?:\([^)]+\)\s*)?([A-Za-z0-9_]+)\s*\("),
    re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl)\s+([A-Za-z0-9_]+)"),
]


def extract_outline(file_path: Path, max_symbols: int = 25) -> str:
    if not file_path.exists() or not file_path.is_file():
        return ""
    try:
        if file_path.stat().st_size > 512 * 1024:
            return ""
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""

    hits: list[str] = []
    for lineno, line in enumerate(lines, start=1):
        for pat in SYMBOL_PATTERNS:
            m = pat.match(line)
            if m:
                hits.append(f"L{lineno}: {line.strip()[:80]}")
                break
        if len(hits) >= max_symbols:
            break
    return "; ".join(hits)


class Plugin(GovernorPlugin):
    name = "read_dedup"
    description = "Soft-blocks redundant re-reads of unchanged files with a symbol outline; resets on PreCompact."
    hooks = ("PreToolUse", "PostToolUse", "PreCompact")

    def on_pre_tool_use(self, event: dict) -> HookResult | None:
        if event.get("tool_name") != "Read":
            return None

        tool_input = event.get("tool_input") or {}
        file_path = tool_input.get("file_path") or tool_input.get("path") or ""
        if not file_path:
            return None

        p = Path(file_path)
        if not p.exists() or not p.is_file():
            return None

        session_id = event.get("session_id") or "default"
        resolved = str(p.resolve())
        stat_info = p.stat()
        mtime_ns = stat_info.st_mtime_ns
        offset_val = max(1, int(tool_input.get("offset") or 1))
        limit_val = int(tool_input.get("limit")) if tool_input.get("limit") is not None else -1

        meta = self.store.get_session_meta(session_id)
        current_turn = int(meta["turn_count"])
        window = int(self.cfg.get("recent_turn_window", 12))
        min_turn = max(0, current_turn - window)

        match = self.store.find_matching_read(
            session_id=session_id,
            file_path=resolved,
            offset_val=offset_val,
            limit_val=limit_val,
            mtime_ns=mtime_ns,
            min_turn=min_turn,
        )
        if not match:
            return None

        # Soft-block once: if Claude deliberately retries, let it through so it never gets stuck
        soft_once = bool(self.cfg.get("soft_block_once", True))
        if soft_once and int(match.get("nudge_count", 0)) >= 1:
            return None

        self.store.bump_read_nudge(int(match["id"]))
        self.store.record_saving(session_id, self.name, "deduped_read", stat_info.st_size, p.name)

        turns_ago = max(1, current_turn - int(match["turn_num"]))
        outline = match.get("outline") or ""
        outline_note = f"\nOutline: {outline}" if outline else ""
        return HookResult(
            permission_decision="deny",
            permission_reason=(
                f"[cc-gov:read_dedup] You already read '{p.name}' {turns_ago} turn(s) ago and it has "
                "not changed on disk. Reuse your earlier context, or request a specific line range "
                "(offset/limit). Re-issuing the exact same Read will be allowed if you truly need it."
                f"{outline_note}"
            ),
        )

    def on_post_tool_use(self, event: dict) -> HookResult | None:
        session_id = event.get("session_id") or "default"
        tool_name = event.get("tool_name", "")
        tool_input = event.get("tool_input") or {}
        turn_num = self.store.increment_turn(session_id)

        if tool_name in ("Edit", "Write", "MultiEdit"):
            fp = tool_input.get("file_path") or tool_input.get("path") or ""
            if fp:
                try:
                    self.store.invalidate_file_reads(session_id, str(Path(fp).resolve()))
                except Exception:
                    pass
            return None

        if tool_name == "Read":
            fp = tool_input.get("file_path") or tool_input.get("path") or ""
            if not fp:
                return None
            p = Path(fp)
            if not p.exists() or not p.is_file():
                return None
            offset_val = max(1, int(tool_input.get("offset") or 1))
            limit_val = int(tool_input.get("limit")) if tool_input.get("limit") is not None else -1
            outline = (
                extract_outline(p, max_symbols=int(self.cfg.get("max_outline_symbols", 25)))
                if self.cfg.get("include_outline", True)
                else ""
            )
            self.store.record_read(
                session_id=session_id,
                file_path=str(p.resolve()),
                offset_val=offset_val,
                limit_val=limit_val,
                mtime_ns=p.stat().st_mtime_ns,
                turn_num=turn_num,
                outline=outline,
            )
        return None

    def on_pre_compact(self, event: dict) -> HookResult | None:
        # Reset dedup ledger on compaction so post-compaction reads are never falsely blocked
        session_id = event.get("session_id") or "default"
        self.store.clear_session_reads(session_id)
        return None
