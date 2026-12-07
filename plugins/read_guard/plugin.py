"""read_guard plugin: stack-agnostic rule packs to prevent reading bloated/noisy files."""

from __future__ import annotations

import shlex
from pathlib import Path

from core.plugin_base import GovernorPlugin, HookResult

RULE_PACKS: dict[str, dict[str, list[str]]] = {
    "lockfiles": {
        "basenames": [
            "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock",
            "poetry.lock", "composer.lock", "Gemfile.lock", "go.sum", "uv.lock",
            "bun.lockb", "bun.lock",
        ],
        "segments": [],
        "suffixes": [],
    },
    "build_artifacts": {
        "basenames": [],
        "segments": [
            "node_modules", ".git", "dist", "build", "out", ".next", ".nuxt",
            ".turbo", "storybook-static", "__pycache__", ".venv", "venv",
            "target/debug", "target/release", "coverage",
        ],
        "suffixes": [".min.js", ".min.css", ".bundle.js", ".map"],
    },
    "generated_code": {
        "basenames": [],
        "segments": ["__generated__", ".generated"],
        "suffixes": [".pb.go", "_pb2.py", ".generated.ts", ".g.dart", ".snap"],
    },
    "large_assets": {
        "basenames": [],
        "segments": [],
        "suffixes": [".svg", ".csv", ".parquet", ".sqlite", ".db"],
    },
}


class Plugin(GovernorPlugin):
    name = "read_guard"
    description = "Blocks reading lockfiles, build artifacts, generated code, and unbounded large files."
    hooks = ("PreToolUse",)

    def _collect_rules(self) -> tuple[set[str], list[str], list[str]]:
        packs = self.cfg.get("packs", ["lockfiles", "build_artifacts", "generated_code"])
        basenames: set[str] = set(self.cfg.get("custom_blocked_basenames", []))
        segments: list[str] = list(self.cfg.get("custom_blocked_segments", []))
        suffixes: list[str] = list(self.cfg.get("custom_blocked_suffixes", []))
        for pack_name in packs:
            pack = RULE_PACKS.get(pack_name, {})
            basenames.update(pack.get("basenames", []))
            segments.extend(pack.get("segments", []))
            suffixes.extend(pack.get("suffixes", []))
        return basenames, segments, suffixes

    def on_pre_tool_use(self, event: dict) -> HookResult | None:
        tool_name = event.get("tool_name", "")
        tool_input = event.get("tool_input") or {}
        session_id = event.get("session_id") or "default"

        if tool_name == "Bash":
            cmd = (tool_input.get("command") or "").strip()
            if cmd.startswith("cat "):
                basenames, _, _ = self._collect_rules()
                try:
                    tokens = shlex.split(cmd)
                except ValueError:
                    tokens = cmd.split()
                # Inspect only filename arguments of `cat` before any shell control operator
                args: list[str] = []
                for tok in tokens[1:]:
                    if tok in ("|", "&&", "||", ";", ">", ">>", "<"):
                        break
                    if tok.startswith("-"):
                        continue
                    args.append(tok)
                for arg in args:
                    bn = Path(arg).name
                    if bn in basenames:
                        self.store.record_saving(session_id, self.name, "blocked_cat", 50_000, bn)
                        return HookResult(
                            permission_decision="deny",
                            permission_reason=f"[cc-gov:read_guard] Blocked `cat` on '{bn}'. Use grep/rg instead.",
                        )
            return None

        if tool_name != "Read":
            return None

        file_path = tool_input.get("file_path") or tool_input.get("path") or ""
        if not file_path:
            return None

        p = Path(file_path)
        basename = p.name
        # Prefer repo-relative path for directory segment matching so ancestor paths
        # (e.g. /Users/dev/build/my-app/src/main.py) never trigger false positives.
        cwd = event.get("cwd")
        check_path = p
        if cwd:
            try:
                check_path = p.resolve().relative_to(Path(cwd).resolve())
            except Exception:
                check_path = p
        parts = set(check_path.parts)
        norm_path = str(check_path).replace("\\", "/")
        basenames, segments, suffixes = self._collect_rules()
        # Require explicit `limit` to treat a read as bounded (`offset` alone is unbounded)
        has_bounds = tool_input.get("limit") is not None
        size_bytes = p.stat().st_size if (p.exists() and p.is_file()) else 0

        if basename in basenames:
            self.store.record_saving(session_id, self.name, "blocked_lockfile", max(size_bytes, 40_000), basename)
            return HookResult(
                permission_decision="deny",
                permission_reason=(
                    f"[cc-gov:read_guard] Blocked reading '{basename}' to prevent context bloat. "
                    "Use Grep to inspect specific entries instead."
                ),
            )

        for seg in segments:
            hit = (f"/{seg}/" in f"/{norm_path}/") if "/" in seg else (seg in parts)
            if hit:
                self.store.record_saving(session_id, self.name, "blocked_dir", max(size_bytes, 20_000), seg)
                return HookResult(
                    permission_decision="deny",
                    permission_reason=(
                        f"[cc-gov:read_guard] Blocked reading inside '{seg}/' to avoid context bloat. "
                        "Use Grep if you truly need a specific match."
                    ),
                )

        for suffix in suffixes:
            if basename.endswith(suffix):
                # Allow bounded reads of large_assets like .svg/.csv if explicit offset/limit is passed
                if suffix in RULE_PACKS["large_assets"]["suffixes"] and has_bounds:
                    continue
                self.store.record_saving(session_id, self.name, "blocked_asset", max(size_bytes, 25_000), basename)
                return HookResult(
                    permission_decision="deny",
                    permission_reason=(
                        f"[cc-gov:read_guard] Blocked unbounded read of '{basename}'. "
                        "Inspect source files, use Grep, or pass explicit offset/limit."
                    ),
                )

        max_kb = float(self.cfg.get("max_unbounded_file_kb", 150))
        if not has_bounds and size_bytes > max_kb * 1024:
            self.store.record_saving(session_id, self.name, "blocked_large_file", size_bytes, basename)
            return HookResult(
                permission_decision="deny",
                permission_reason=(
                    f"[cc-gov:read_guard] '{basename}' is {size_bytes / 1024:.0f} KB "
                    f"(unbounded limit: {max_kb:.0f} KB). Re-run Read with `offset` and `limit` "
                    "(e.g., limit=150) or search with Grep first."
                ),
            )

        return None
