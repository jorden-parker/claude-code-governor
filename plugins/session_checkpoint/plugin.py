"""session_checkpoint plugin: automatic per-branch progress ledger for long sessions."""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from pathlib import Path

from core.plugin_base import GovernorPlugin, HookResult


def unwrap_compact_cmd(cmd: str) -> str:
    """If `cmd` was wrapped through bin/compact-cmd, return the original command string."""
    stripped = (cmd or "").strip()
    if "compact-cmd" not in stripped:
        return stripped
    try:
        tokens = shlex.split(stripped)
        if tokens and "compact-cmd" in Path(tokens[0]).name and len(tokens) >= 2:
            return tokens[-1].strip()
    except ValueError:
        pass
    return stripped


def detect_repo_and_branch(cwd: str) -> tuple[str, str]:
    target = cwd or os.getcwd()
    try:
        top = subprocess.run(
            ["git", "-C", target, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        if top.returncode == 0 and top.stdout.strip():
            root = str(Path(top.stdout.strip()).resolve())
            br = subprocess.run(
                ["git", "-C", root, "symbolic-ref", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            branch = br.stdout.strip() if (br.returncode == 0 and br.stdout.strip()) else "detached"
            return f"{root}::{branch}", branch
    except Exception:
        pass
    return f"{Path(target).resolve()}::default", "default"


def find_latest_plan(
    cwd: str,
    plans_directory: str | None,
    global_plans_dir: Path | None = None,
    global_max_age_hours: float = 24.0,
) -> str | None:
    if plans_directory:
        plans_dir = Path(cwd or os.getcwd()) / plans_directory
        if plans_dir.is_dir():
            mds = sorted(plans_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
            if mds:
                try:
                    return str(mds[0].relative_to(Path(cwd or os.getcwd()).resolve()))
                except Exception:
                    return str(mds[0])

    global_dir = global_plans_dir if global_plans_dir is not None else (Path.home() / ".claude" / "plans")
    if global_dir.is_dir():
        cutoff = time.time() - max(0.0, global_max_age_hours) * 3600.0
        recent = [p for p in global_dir.glob("*.md") if p.stat().st_mtime >= cutoff]
        if recent:
            recent.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return str(recent[0])
    return None


def format_checkpoint_brief(cp: dict, latest_plan: str | None = None) -> str:
    lines = [f"[cc-gov checkpoint | branch: {cp.get('branch') or 'default'}]"]
    if cp.get("goal"):
        lines.append(f"- Goal: {cp['goal']}")
    if latest_plan:
        lines.append(f"- Active plan file: {latest_plan}")
    files = cp.get("files") or []
    if files:
        lines.append(f"- Files touched: {', '.join(files)}")
    if cp.get("last_test"):
        lines.append(f"- Last test/check: {cp['last_test']}")
    if cp.get("notes"):
        lines.append(f"- Notes / next step: {cp['notes']}")
    return "\n".join(lines)


class Plugin(GovernorPlugin):
    name = "session_checkpoint"
    description = "Tracks edited files, test outcomes, and branch progress across /compact and /clear."
    hooks = ("SessionStart", "PostToolUse", "PostToolUseFailure", "PreCompact")

    def on_session_start(self, event: dict) -> HookResult | None:
        if not self.cfg.get("inject_on_session_start", True):
            return None
        cwd = event.get("cwd") or os.getcwd()
        repo_key, branch = detect_repo_and_branch(cwd)
        cp = self.store.get_checkpoint(repo_key) or {"branch": branch}
        max_age_h = float(self.cfg.get("global_plan_max_age_hours", 24.0))
        latest_plan = find_latest_plan(
            cwd,
            self.full_config.get("plans_directory"),
            global_max_age_hours=max_age_h,
        )

        parts: list[str] = []
        if cp.get("goal") or cp.get("notes") or cp.get("files") or cp.get("last_test") or latest_plan:
            parts.append(format_checkpoint_brief(cp, latest_plan=latest_plan))
        if self.cfg.get("descriptive_plan_names", False):
            parts.append(
                "[cc-gov] Plan files: when creating a plan file outside built-in plan mode, name it descriptively "
                "based on the task using kebab-case (e.g., add-user-auth.md, refactor-session-manager.md)."
            )
        if not parts:
            return None
        return HookResult(additional_context="\n\n".join(parts))

    def _record_test_outcome(self, event: dict, forced_fail: bool = False) -> None:
        tool_input = event.get("tool_input") or {}
        raw_cmd = (tool_input.get("command") or "").strip()
        cmd = unwrap_compact_cmd(raw_cmd)
        lowered = cmd.lower()
        is_test = any(tok in lowered for tok in ("pytest", "jest", "vitest", "npm test", "cargo test", "go test", "playwright"))
        if not is_test:
            return
        resp = event.get("tool_response") or {}
        failed = (
            forced_fail
            or (isinstance(resp, dict) and (resp.get("is_error") is True or resp.get("exitCode") not in (None, 0) or resp.get("exit_code") not in (None, 0)))
            or event.get("is_error") is True
        )
        status = "FAIL" if failed else "PASS"
        cwd = event.get("cwd") or os.getcwd()
        repo_key, branch = detect_repo_and_branch(cwd)
        self.store.upsert_checkpoint(repo_key, branch=branch, last_test=f"{status}: {cmd[:100]}")

    def on_post_tool_use(self, event: dict) -> HookResult | None:
        tool_name = event.get("tool_name", "")
        tool_input = event.get("tool_input") or {}
        cwd = event.get("cwd") or os.getcwd()
        session_id = event.get("session_id") or "default"

        if tool_name in ("Edit", "Write", "MultiEdit"):
            fp = tool_input.get("file_path") or tool_input.get("path") or ""
            if not fp:
                return None
            self.store.record_edit(session_id, str(Path(fp).resolve()) if Path(fp).exists() else fp)
            repo_key, branch = detect_repo_and_branch(cwd)
            cp = self.store.get_checkpoint(repo_key) or {}
            files = list(cp.get("files") or [])
            try:
                rel = str(Path(fp).resolve().relative_to(Path(cwd).resolve()))
            except Exception:
                rel = Path(fp).name
            if rel in files:
                files.remove(rel)
            files.insert(0, rel)
            max_files = int(self.cfg.get("max_recent_files", 12))
            self.store.upsert_checkpoint(repo_key, branch=branch, files=files[:max_files])
            return None

        if tool_name == "Bash":
            self._record_test_outcome(event, forced_fail=False)
        return None

    def on_post_tool_use_failure(self, event: dict) -> HookResult | None:
        if event.get("tool_name") == "Bash":
            self._record_test_outcome(event, forced_fail=True)
        return None

    def on_pre_compact(self, event: dict) -> HookResult | None:
        if not self.cfg.get("emit_precompact_guidance", True):
            return None
        cwd = event.get("cwd") or os.getcwd()
        repo_key, _ = detect_repo_and_branch(cwd)
        cp = self.store.get_checkpoint(repo_key)
        guidance = [
            "Preserve in the compaction summary: (1) exact user goal and constraints, "
            "(2) files already modified and why, (3) current test/build status, and (4) the exact next step."
        ]
        if cp:
            guidance.append(format_checkpoint_brief(cp))
        return HookResult(compaction_guidance="\n".join(guidance))
