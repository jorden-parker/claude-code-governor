"""session_checkpoint plugin: automatic per-branch progress ledger for long sessions."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from core.plugin_base import GovernorPlugin, HookResult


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


def find_latest_plan(cwd: str, plans_directory: str) -> str | None:
    if not plans_directory:
        return None
    plans_dir = Path(cwd or os.getcwd()) / plans_directory
    if not plans_dir.is_dir():
        return None
    mds = sorted(plans_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not mds:
        return None
    try:
        return str(mds[0].relative_to(Path(cwd or os.getcwd()).resolve()))
    except Exception:
        return str(mds[0])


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
    hooks = ("SessionStart", "PostToolUse", "PreCompact")

    def on_session_start(self, event: dict) -> HookResult | None:
        if not self.cfg.get("inject_on_session_start", True):
            return None
        cwd = event.get("cwd") or os.getcwd()
        repo_key, branch = detect_repo_and_branch(cwd)
        cp = self.store.get_checkpoint(repo_key) or {"branch": branch}
        latest_plan = find_latest_plan(cwd, self.full_config.get("plans_directory") or "")

        parts: list[str] = []
        if cp.get("goal") or cp.get("notes") or cp.get("files") or cp.get("last_test") or latest_plan:
            parts.append(format_checkpoint_brief(cp, latest_plan=latest_plan))
        if self.cfg.get("descriptive_plan_names", True):
            parts.append(
                "[cc-gov] Plan files: when creating a plan file in plan mode, name it descriptively "
                "based on the task using kebab-case (e.g., add-user-auth.md, refactor-session-manager.md) "
                "rather than generic or random names."
            )
        if not parts:
            return None
        return HookResult(additional_context="\n\n".join(parts))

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
            cmd = (tool_input.get("command") or "").strip()
            lowered = cmd.lower()
            is_test = any(tok in lowered for tok in ("pytest", "jest", "vitest", "npm test", "cargo test", "go test", "playwright"))
            if is_test:
                resp = event.get("tool_response") or {}
                failed = (
                    (isinstance(resp, dict) and (resp.get("is_error") is True or resp.get("exitCode") not in (None, 0) or resp.get("exit_code") not in (None, 0)))
                    or event.get("is_error") is True
                )
                status = "FAIL" if failed else "PASS"
                repo_key, branch = detect_repo_and_branch(cwd)
                self.store.upsert_checkpoint(repo_key, branch=branch, last_test=f"{status}: {cmd[:100]}")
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
