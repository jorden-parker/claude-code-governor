"""fast_check plugin: opt-in linter/check runner on Stop (after a batch of edits completes)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from core.plugin_base import GovernorPlugin, HookResult


class Plugin(GovernorPlugin):
    name = "fast_check"
    description = "Opt-in fast linter/check on edited files when Claude finishes a turn (Stop hook)."
    hooks = ("Stop",)

    def on_stop(self, event: dict) -> HookResult | None:
        # Never loop if Stop hook already triggered a continuation turn
        if event.get("stop_hook_active"):
            return None

        session_id = event.get("session_id") or "default"
        edited_files = self.store.pop_unchecked_edits(session_id)
        if not edited_files:
            return None

        cmds_by_ext: dict[str, list[str]] = self.cfg.get("commands_by_ext", {})
        timeout_s = float(self.cfg.get("timeout_seconds", 8))
        run_cwd = event.get("cwd") or None
        failures: list[str] = []

        for fp in edited_files:
            p = Path(fp)
            if not p.exists() or not p.is_file():
                continue
            template = cmds_by_ext.get(p.suffix.lower())
            if not template:
                continue
            if not shutil.which(template[0]):
                continue
            cmd = [arg.replace("{file}", str(p)) for arg in template]
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=run_cwd,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                )
            except subprocess.TimeoutExpired:
                continue
            if proc.returncode != 0:
                out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                snippet = "\n".join(out.splitlines()[:15])
                failures.append(f"{p.name}: {snippet}")

        if not failures:
            return None

        msg = "[cc-gov:fast_check] Lint/check issues in edited files:\n" + "\n---\n".join(failures)
        if self.cfg.get("block_on_failure", False):
            return HookResult(stop_block_reason=msg)
        return HookResult(stderr_messages=[msg])
