"""Comprehensive stdlib unittest suite for claude-code-governor."""

from __future__ import annotations

import copy
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.analytics import analyze_claude_transcripts, build_report, format_report  # noqa: E402
from core.dispatcher import dispatch_event  # noqa: E402
from core.state import StateStore, load_config  # noqa: E402


def load_cc_gov_module():
    """Load bin/cc-gov (extensionless CLI script) as a Python module."""
    cc_gov_path = ROOT / "bin" / "cc-gov"
    loader = importlib.machinery.SourceFileLoader("cc_gov_cli", str(cc_gov_path))
    spec = importlib.util.spec_from_loader("cc_gov_cli", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class GovernorTestBase(unittest.TestCase):
    """Provides isolated TemporaryDirectory, StateStore, and deep-copied config per test."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "CC_GOV_CACHE_DIR": str(self.tmp / "cache"),
                "CC_GOV_USER_CONFIG": str(self.tmp / "no-user-config.json"),
            },
            clear=False,
        )
        self._env_patch.start()
        self.db_path = self.tmp / "state.db"
        self.store = StateStore(db_path=self.db_path)
        self.config = copy.deepcopy(load_config(ROOT / "config" / "governor.json"))
        # Isolate any log_dir configured in output_compress
        if "output_compress" in self.config.get("plugins", {}):
            self.config["plugins"]["output_compress"]["log_dir"] = str(self.tmp / "logs")

    def tearDown(self) -> None:
        self.store.close()
        self._env_patch.stop()
        self.tmpdir.cleanup()


class TestReadGuard(GovernorTestBase):
    def _pre_read(self, file_path: str | Path, **extra_input) -> tuple[int, str, str]:
        tool_input = {"file_path": str(file_path), **extra_input}
        return dispatch_event(
            "PreToolUse",
            {"session_id": "s-rg", "tool_name": "Read", "tool_input": tool_input},
            config=self.config,
            store=self.store,
        )

    def _assert_denied(self, result: tuple[int, str, str], expected_substr: str = "") -> None:
        code, stdout, _ = result
        self.assertEqual(code, 0)
        self.assertTrue(stdout, "Expected JSON deny output on stdout")
        data = json.loads(stdout)
        hook_out = data["hookSpecificOutput"]
        self.assertEqual(hook_out["hookEventName"], "PreToolUse")
        self.assertEqual(hook_out["permissionDecision"], "deny")
        if expected_substr:
            self.assertIn(expected_substr, hook_out["permissionDecisionReason"])

    def _assert_allowed(self, result: tuple[int, str, str]) -> None:
        code, stdout, _ = result
        self.assertEqual(code, 0)
        if stdout:
            data = json.loads(stdout)
            self.assertNotEqual(data.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

    def test_denies_lockfile_build_artifact_and_generated_code(self) -> None:
        lockfile = self.tmp / "package-lock.json"
        lockfile.write_text("{}\n", encoding="utf-8")
        self._assert_denied(self._pre_read(lockfile), "package-lock.json")

        dist_dir = self.tmp / "dist"
        dist_dir.mkdir()
        min_js = dist_dir / "app.min.js"
        min_js.write_text("console.log(1);\n", encoding="utf-8")
        self._assert_denied(self._pre_read(min_js))

        gen_dir = self.tmp / "__generated__"
        gen_dir.mkdir()
        gen_ts = gen_dir / "types.ts"
        gen_ts.write_text("export type X = string;\n", encoding="utf-8")
        self._assert_denied(self._pre_read(gen_ts), "__generated__")

    def test_large_file_and_asset_bounds(self) -> None:
        big_txt = self.tmp / "huge.txt"
        big_txt.write_bytes(b"a\n" * (85 * 1024))  # ~170 KB (> 150 KB)
        self._assert_denied(self._pre_read(big_txt), "huge.txt")
        # offset alone without limit must still be denied
        self._assert_denied(self._pre_read(big_txt, offset=1), "huge.txt")
        self._assert_allowed(self._pre_read(big_txt, limit=50))

        svg_file = self.tmp / "diagram.svg"
        svg_file.write_text("<svg></svg>\n", encoding="utf-8")
        self._assert_denied(self._pre_read(svg_file), "diagram.svg")
        self._assert_allowed(self._pre_read(svg_file, limit=50))

        csv_file = self.tmp / "data.csv"
        csv_file.write_bytes(b"col1,col2\n" + b"1,2\n" * (45 * 1024))  # >150 KB .csv
        self._assert_denied(self._pre_read(csv_file), "data.csv")
        self._assert_allowed(self._pre_read(csv_file, limit=50))

    def test_relative_segment_matching_and_bash_cat_accuracy(self) -> None:
        # Ancestor directory named "build" outside repo cwd must NOT block repo source files
        repo_root = self.tmp / "build" / "my-repo"
        src_file = repo_root / "src" / "main.py"
        src_file.parent.mkdir(parents=True)
        src_file.write_text("print('ok')\n", encoding="utf-8")
        res = dispatch_event(
            "PreToolUse",
            {
                "session_id": "s-rg-rel",
                "cwd": str(repo_root),
                "tool_name": "Read",
                "tool_input": {"file_path": str(src_file)},
            },
            config=self.config,
            store=self.store,
        )
        self._assert_allowed(res)

        # Bash `cat` on actual lockfile is denied; mentioning lockfile after pipe is allowed
        cat_lock = dispatch_event(
            "PreToolUse",
            {"session_id": "s-rg-cat", "tool_name": "Bash", "tool_input": {"command": "cat ./package-lock.json"}},
            config=self.config,
            store=self.store,
        )
        self._assert_denied(cat_lock, "package-lock.json")

        cat_notes = dispatch_event(
            "PreToolUse",
            {
                "session_id": "s-rg-cat",
                "tool_name": "Bash",
                "tool_input": {"command": "cat README.md | grep package-lock.json"},
            },
            config=self.config,
            store=self.store,
        )
        self._assert_allowed(cat_notes)


class TestReadDedup(GovernorTestBase):
    def _write_sample_py(self) -> Path:
        p = self.tmp / "sample.py"
        p.write_text(
            "class Greeter:\n"
            "    def greet(self, name: str) -> str:\n"
            "        return f'hi {name}'\n\n"
            "def helper(x: int) -> int:\n"
            "    return x + 1\n",
            encoding="utf-8",
        )
        return p

    def _write_sample_ts(self) -> Path:
        p = self.tmp / "sample.ts"
        p.write_text(
            "export interface User {\n"
            "  id: string;\n"
            "}\n"
            "export function loadUser(id: string): User {\n"
            "  return { id };\n"
            "}\n",
            encoding="utf-8",
        )
        return p

    def test_soft_block_once_with_outline_and_retry_allowed(self) -> None:
        for path, expected_symbol in (
            (self._write_sample_py(), "def helper"),
            (self._write_sample_ts(), "export function loadUser"),
        ):
            sid = f"s-dedup-{path.suffix}"
            # 1st read completes -> recorded in PostToolUse
            code, _, _ = dispatch_event(
                "PostToolUse",
                {"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": str(path)}},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0)

            # 2nd PreToolUse(Read) -> soft-blocked once with symbol outline
            code, stdout, _ = dispatch_event(
                "PreToolUse",
                {"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": str(path)}},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0)
            data = json.loads(stdout)
            hook_out = data["hookSpecificOutput"]
            self.assertEqual(hook_out["permissionDecision"], "deny")
            self.assertIn("Outline:", hook_out["permissionDecisionReason"])
            self.assertIn(expected_symbol, hook_out["permissionDecisionReason"])

            # 3rd PreToolUse(Read) (deliberate retry) -> allowed
            code, stdout, _ = dispatch_event(
                "PreToolUse",
                {"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": str(path)}},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0)
            self.assertEqual(stdout, "")

    def test_resets_after_edit_and_after_precompact(self) -> None:
        py_file = self._write_sample_py()
        sid = "s-dedup-reset"

        # Initial Read
        dispatch_event(
            "PostToolUse",
            {"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": str(py_file)}},
            config=self.config,
            store=self.store,
        )
        # Edit invalidates read ledger for this file
        dispatch_event(
            "PostToolUse",
            {"session_id": sid, "tool_name": "Edit", "tool_input": {"file_path": str(py_file)}},
            config=self.config,
            store=self.store,
        )
        code, stdout, _ = dispatch_event(
            "PreToolUse",
            {"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": str(py_file)}},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")

        # Re-record Read, then trigger PreCompact -> should clear read ledger
        dispatch_event(
            "PostToolUse",
            {"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": str(py_file)}},
            config=self.config,
            store=self.store,
        )
        dispatch_event(
            "PreCompact",
            {"session_id": sid, "cwd": str(self.tmp)},
            config=self.config,
            store=self.store,
        )
        code, stdout, _ = dispatch_event(
            "PreToolUse",
            {"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": str(py_file)}},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")

    def test_unbounded_read_does_not_block_reads_past_2000_lines_and_normalizes_offset(self) -> None:
        py_file = self._write_sample_py()
        sid = "s-dedup-bounds"

        # Initial unbounded read covers lines 1..2000
        dispatch_event(
            "PostToolUse",
            {"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": str(py_file)}},
            config=self.config,
            store=self.store,
        )
        # Reading past line 2000 (truncated tail) must NOT be blocked
        code, stdout, _ = dispatch_event(
            "PreToolUse",
            {
                "session_id": sid,
                "tool_name": "Read",
                "tool_input": {"file_path": str(py_file), "offset": 2001, "limit": 200},
            },
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")

        # Bounded read offset=1, limit=100 should cover omitted-offset limit=50
        sid2 = "s-dedup-off1"
        dispatch_event(
            "PostToolUse",
            {
                "session_id": sid2,
                "tool_name": "Read",
                "tool_input": {"file_path": str(py_file), "offset": 1, "limit": 100},
            },
            config=self.config,
            store=self.store,
        )
        code, stdout, _ = dispatch_event(
            "PreToolUse",
            {"session_id": sid2, "tool_name": "Read", "tool_input": {"file_path": str(py_file), "limit": 50}},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


class TestOutputCompress(GovernorTestBase):
    def test_pretooluse_rewrites_pytest_without_auto_allow_and_skips_unsafe_shell(self) -> None:
        code, stdout, _ = dispatch_event(
            "PreToolUse",
            {"session_id": "s-oc", "tool_name": "Bash", "tool_input": {"command": "pytest tests/"}},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        data = json.loads(stdout)
        hook_out = data["hookSpecificOutput"]
        # Must NOT return permissionDecision="allow" (would bypass Claude Code's permission prompt)
        self.assertNotIn("permissionDecision", hook_out)
        rewritten = hook_out["updatedInput"]["command"]
        self.assertIn("compact-cmd", rewritten)
        self.assertIn("pytest tests/", rewritten)

        # Piped and command-substitution commands must be left untouched
        for unsafe_cmd in (
            "pytest tests/ | grep FAIL",
            "git diff $(whoami)",
            "git diff `whoami`",
        ):
            code, stdout, _ = dispatch_event(
                "PreToolUse",
                {"session_id": "s-oc", "tool_name": "Bash", "tool_input": {"command": unsafe_cmd}},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0)
            self.assertEqual(stdout, "", f"Should not rewrite: {unsafe_cmd}")

    def test_compact_cmd_compresses_pytest_verbose_preserves_exit_code_and_records_savings(self) -> None:
        compact_bin = str(ROOT / "bin" / "compact-cmd")
        log_dir = self.tmp / "compact-logs"
        # Emits pytest banner + 200 standard `pytest -v` PASSED lines + a failure line and exits with 2
        inner_script = (
            "import sys; "
            "print('============================= test session starts =============================='); "
            "[print(f'tests/test_mod.py::test_case_{i} PASSED [ 50%]') for i in range(200)]; "
            "print('FAILED tests/test_mod.py::test_broken - AssertionError: boom'); "
            "sys.exit(2)"
        )
        # Include "pytest" comment token so detect_mode chooses "test" mode
        wrapped_cmd = f"python3 -c {json.dumps(inner_script)} # pytest"
        env = dict(os.environ)
        env["CC_GOV_CACHE_DIR"] = str(self.tmp)
        env["CC_GOV_LOG_DIR"] = str(log_dir)

        proc = subprocess.run(
            [
                compact_bin,
                "--mode",
                "test",
                "--session-id",
                "s-compact",
                "--max-lines",
                "40",
                "--log-dir",
                str(log_dir),
                wrapped_cmd,
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("FAILED tests/test_mod.py::test_broken", proc.stdout)
        self.assertIn("[cc-gov: compressed 202 lines", proc.stdout)
        self.assertLess(len(proc.stdout.splitlines()), 40)
        self.assertTrue(any(log_dir.glob("cmd-*.log")))

        # Verify savings recorded in StateStore under CC_GOV_CACHE_DIR
        check_store = StateStore(db_path=self.tmp / "state.db")
        try:
            summary = check_store.get_savings_summary(days=1)
        finally:
            check_store.close()
        self.assertTrue(
            any(r["plugin"] == "output_compress" and r["event_type"] == "compressed_bash" and r["saved_bytes"] > 500 for r in summary),
            f"Expected output_compress savings in {summary}",
        )


class TestCostGuard(GovernorTestBase):
    def _write_transcript(self, entries: list[dict]) -> Path:
        tp = self.tmp / "transcript.jsonl"
        tp.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
        return tp

    def test_posttooluse_hard_cap(self) -> None:
        # 10,000 output tokens on Opus @ $25/M + 1,000 input @ $5/M = $0.255
        tp = self._write_transcript(
            [
                {
                    "message": {
                        "id": "m1",
                        "model": "claude-opus-4-6",
                        "usage": {
                            "input_tokens": 1000,
                            "output_tokens": 10000,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                        },
                    }
                }
            ]
        )

        # Under hard cap ($2.00) -> exit 0
        with mock.patch.dict(os.environ, {"CC_GOV_SESSION_HARD_CAP_USD": "2.00", "CC_GOV_SESSION_WARN_USD": "1.00"}):
            code, _, _ = dispatch_event(
                "PostToolUse",
                {"session_id": "s-cost-ok", "tool_name": "Read", "transcript_path": str(tp)},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0)

        # Over hard cap ($0.20) -> stops session with continue=false on PostToolUse and PreToolUse
        with mock.patch.dict(os.environ, {"CC_GOV_SESSION_HARD_CAP_USD": "0.20", "CC_GOV_SESSION_WARN_USD": "0.10"}):
            code, stdout, _ = dispatch_event(
                "PostToolUse",
                {"session_id": "s-cost-over", "tool_name": "Read", "transcript_path": str(tp)},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0)
            payload = json.loads(stdout)
            self.assertIs(payload["continue"], False)
            self.assertIn("SESSION CAP REACHED", payload["stopReason"])

            # Subsequent PreToolUse is also stopped immediately
            code, pre_out, _ = dispatch_event(
                "PreToolUse",
                {"session_id": "s-cost-over", "tool_name": "Edit", "tool_input": {}},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0)
            pre_payload = json.loads(pre_out)
            self.assertIs(pre_payload["continue"], False)
            self.assertIn("SESSION CAP REACHED", pre_payload["stopReason"])

        # Warning threshold emits additionalContext once, then throttles
        with mock.patch.dict(os.environ, {"CC_GOV_SESSION_HARD_CAP_USD": "2.00", "CC_GOV_SESSION_WARN_USD": "0.20"}):
            code, warn_out, _ = dispatch_event(
                "PostToolUse",
                {"session_id": "s-cost-warn", "tool_name": "Read", "transcript_path": str(tp)},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0)
            warn_payload = json.loads(warn_out)
            self.assertIn("Budget notice", warn_payload["hookSpecificOutput"]["additionalContext"])

            # Second call does not spam the warning again
            code, warn_out2, _ = dispatch_event(
                "PostToolUse",
                {"session_id": "s-cost-warn", "tool_name": "Read", "transcript_path": str(tp)},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0)
            self.assertEqual(warn_out2, "")

    def test_authoritative_cost_from_statusline_overrides_transcript_estimate(self) -> None:
        # Transcript would estimate >$6, but Claude Code statusLine reports $1.99
        tp = self._write_transcript(
            [
                {
                    "message": {
                        "id": "m-big",
                        "model": "claude-opus-4-6",
                        "usage": {
                            "input_tokens": 0,
                            "output_tokens": 300_000,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                        },
                    }
                }
            ]
        )
        dispatch_event(
            "statusLine",
            {
                "session_id": "s-auth",
                "model": {"display_name": "Opus"},
                "cost": {"total_cost_usd": 1.99},
                "context_window": {"used_percentage": 40},
            },
            config=self.config,
            store=self.store,
        )
        with mock.patch.dict(os.environ, {"CC_GOV_SESSION_HARD_CAP_USD": "6.00", "CC_GOV_SESSION_WARN_USD": "2.50"}):
            code, stdout, _ = dispatch_event(
                "PostToolUse",
                {"session_id": "s-auth", "tool_name": "Read", "transcript_path": str(tp)},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0)
            self.assertEqual(stdout, "")

        # Once statusLine reports $6.05, PostToolUse trips the $6.00 cap with continue=false
        dispatch_event(
            "statusLine",
            {
                "session_id": "s-auth",
                "model": {"display_name": "Opus"},
                "cost": {"total_cost_usd": 6.05},
                "context_window": {"used_percentage": 45},
            },
            config=self.config,
            store=self.store,
        )
        with mock.patch.dict(os.environ, {"CC_GOV_SESSION_HARD_CAP_USD": "6.00", "CC_GOV_SESSION_WARN_USD": "2.50"}):
            code, stdout, _ = dispatch_event(
                "PostToolUse",
                {"session_id": "s-auth", "tool_name": "Read", "transcript_path": str(tp)},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0)
            payload = json.loads(stdout)
            self.assertIs(payload["continue"], False)
            self.assertIn("$6.05", payload["stopReason"])

    def test_retry_loop_circuit_breaker_via_posttooluse_failure_and_reset(self) -> None:
        sid = "s-breaker"
        for i in range(4):
            code, stdout, _ = dispatch_event(
                "PostToolUseFailure",
                {"session_id": sid, "tool_name": "Bash", "error": "Command exited 1"},
                config=self.config,
                store=self.store,
            )
            self.assertEqual(code, 0, f"Unexpected exit on error #{i + 1}")
            self.assertEqual(stdout, "", f"Unexpected block on error #{i + 1}")

        # 5th consecutive error trips circuit breaker with continue=false
        code, stdout, _ = dispatch_event(
            "PostToolUseFailure",
            {"session_id": sid, "tool_name": "Bash", "error": "Command exited 1"},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertIs(payload["continue"], False)
        self.assertIn("CIRCUIT BREAKER", payload["stopReason"])

        # Success resets error streak
        code, stdout, _ = dispatch_event(
            "PostToolUse",
            {"session_id": sid, "tool_name": "Bash", "tool_response": {"is_error": False, "exitCode": 0}},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")

        # Next single error does not trip breaker
        code, stdout, _ = dispatch_event(
            "PostToolUseFailure",
            {"session_id": sid, "tool_name": "Bash", "error": "Command exited 1"},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")

    def test_status_line_nudges_and_ansi(self) -> None:
        base_event = {
            "model": {"display_name": "Opus 4.6"},
            "effort": {"level": "medium"},
            "cost": {"total_cost_usd": 1.23},
        }

        code, out_60, _ = dispatch_event(
            "statusLine",
            {**base_event, "context_window": {"used_percentage": 60}},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        self.assertIn("\033[", out_60)
        self.assertIn("60%", out_60)
        self.assertIn("[compact soon]", out_60)

        code, out_75, _ = dispatch_event(
            "statusLine",
            {**base_event, "context_window": {"used_percentage": 75}},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        self.assertIn("\033[", out_75)
        self.assertIn("75%", out_75)
        self.assertIn("[/compact or /clear]", out_75)


class TestSessionCheckpoint(GovernorTestBase):
    def test_checkpoint_edit_pytest_precompact_and_session_start(self) -> None:
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "checkout", "-q", "-b", "feat/cp-test"], cwd=repo, check=True)

        edited = repo / "app.py"
        edited.write_text("print('ok')\n", encoding="utf-8")

        # Edit populates files in branch checkpoint
        code, _, _ = dispatch_event(
            "PostToolUse",
            {
                "session_id": "s-cp",
                "cwd": str(repo),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(edited)},
            },
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)

        # Bash pytest wrapped by compact-cmd unwraps cleanly to the real test command
        wrapped_cmd = (
            "/Users/dev/claude-code-governor/bin/compact-cmd "
            "--session-id s-cp --max-lines 120 --max-chars 12000 "
            "--log-dir /tmp/logs 'pytest tests/test_app.py'"
        )
        code, _, _ = dispatch_event(
            "PostToolUse",
            {
                "session_id": "s-cp",
                "cwd": str(repo),
                "tool_name": "Bash",
                "tool_input": {"command": wrapped_cmd},
                "tool_response": {"exitCode": 0, "is_error": False},
            },
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)

        repo_key = f"{repo.resolve()}::feat/cp-test"
        cp = self.store.get_checkpoint(repo_key)
        self.assertIsNotNone(cp)
        assert cp is not None
        self.assertEqual(cp["branch"], "feat/cp-test")
        self.assertIn("app.py", cp["files"])
        self.assertEqual(cp["last_test"], "PASS: pytest tests/test_app.py")

        # PostToolUseFailure updates last_test to FAIL
        dispatch_event(
            "PostToolUseFailure",
            {
                "session_id": "s-cp",
                "cwd": str(repo),
                "tool_name": "Bash",
                "tool_input": {"command": wrapped_cmd},
            },
            config=self.config,
            store=self.store,
        )
        cp_after_fail = self.store.get_checkpoint(repo_key)
        assert cp_after_fail is not None
        self.assertEqual(cp_after_fail["last_test"], "FAIL: pytest tests/test_app.py")

        # Restore PASS for remaining assertions
        dispatch_event(
            "PostToolUse",
            {
                "session_id": "s-cp",
                "cwd": str(repo),
                "tool_name": "Bash",
                "tool_input": {"command": "pytest tests/test_app.py"},
                "tool_response": {"exitCode": 0, "is_error": False},
            },
            config=self.config,
            store=self.store,
        )

        # PreCompact emits plain-text guidance (NOT JSON hookSpecificOutput)
        code, pre_out, _ = dispatch_event(
            "PreCompact",
            {"session_id": "s-cp", "cwd": str(repo)},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        self.assertNotIn("hookSpecificOutput", pre_out)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(pre_out)
        self.assertIn("Preserve in the compaction summary:", pre_out)
        self.assertIn("feat/cp-test", pre_out)

        # SessionStart outputs JSON with hookSpecificOutput.additionalContext
        # and does NOT emit conflicting Plan Mode filename override by default
        code, ss_out, _ = dispatch_event(
            "SessionStart",
            {"session_id": "s-cp", "cwd": str(repo)},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        payload = json.loads(ss_out)
        hook_out = payload["hookSpecificOutput"]
        self.assertEqual(hook_out["hookEventName"], "SessionStart")
        ctx = hook_out["additionalContext"]
        self.assertIn("feat/cp-test", ctx)
        self.assertIn("app.py", ctx)
        self.assertIn("PASS: pytest tests/test_app.py", ctx)
        self.assertNotIn("kebab-case", ctx)

    def test_find_latest_plan_discovers_recent_global_plans(self) -> None:
        from plugins.session_checkpoint.plugin import find_latest_plan

        global_plans = self.tmp / "claude-plans"
        global_plans.mkdir()
        recent_plan = global_plans / "clever-falcon.md"
        recent_plan.write_text("# Plan\n", encoding="utf-8")

        found = find_latest_plan(str(self.tmp), None, global_plans_dir=global_plans, global_max_age_hours=24.0)
        self.assertEqual(found, str(recent_plan))


class TestFastCheck(GovernorTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.config["plugins"]["fast_check"] = {
            "enabled": True,
            "timeout_seconds": 5,
            "block_on_failure": True,
            "commands_by_ext": {
                ".py": [sys.executable, "-c", "import sys; print('lint error'); sys.exit(1)"],
            },
        }

    def test_stop_hook_active_does_nothing(self) -> None:
        edited = self.tmp / "broken.py"
        edited.write_text("x=1\n", encoding="utf-8")
        self.store.record_edit("s-fc-active", str(edited))

        code, stdout, stderr = dispatch_event(
            "Stop",
            {"session_id": "s-fc-active", "stop_hook_active": True},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")

    def test_stop_blocks_on_failing_check_when_enabled(self) -> None:
        edited = self.tmp / "broken.py"
        edited.write_text("x=1\n", encoding="utf-8")

        # Record edit via PostToolUse(Edit) as happens in live sessions
        dispatch_event(
            "PostToolUse",
            {
                "session_id": "s-fc-block",
                "cwd": str(self.tmp),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(edited)},
            },
            config=self.config,
            store=self.store,
        )

        code, stdout, _ = dispatch_event(
            "Stop",
            {"session_id": "s-fc-block", "stop_hook_active": False},
            config=self.config,
            store=self.store,
        )
        self.assertEqual(code, 0)
        data = json.loads(stdout)
        self.assertEqual(data["decision"], "block")
        self.assertIn("broken.py", data["reason"])
        self.assertIn("lint error", data["reason"])


class TestAnalytics(GovernorTestBase):
    def test_spend_by_tier_cache_hit_rate_and_savings_summary(self) -> None:
        projects_dir = self.tmp / "projects"
        proj = projects_dir / "demo-proj"
        proj.mkdir(parents=True)

        transcript = proj / "session1.jsonl"
        entries = [
            # First partial streaming chunk for msg-opus-1 (should be superseded by final chunk)
            {
                "message": {
                    "id": "msg-opus-1",
                    "model": "us.anthropic.claude-opus-4-6-v1",
                    "usage": {
                        "input_tokens": 1_000_000,
                        "output_tokens": 1,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 3_000_000,
                    },
                }
            },
            # Final complete streaming chunk for msg-opus-1 (must be the one counted!)
            {
                "message": {
                    "id": "msg-opus-1",
                    "model": "us.anthropic.claude-opus-4-6-v1",
                    "usage": {
                        "input_tokens": 1_000_000,
                        "output_tokens": 100_000,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 3_000_000,
                    },
                }
            },
            # Entry from 60 days ago inside the same transcript (must be excluded from 7-day window)
            {
                "timestamp": "2020-01-01T00:00:00Z",
                "message": {
                    "id": "msg-old-1",
                    "model": "us.anthropic.claude-opus-4-6-v1",
                    "usage": {
                        "input_tokens": 9_000_000,
                        "output_tokens": 9_000_000,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                },
            },
            {
                "message": {
                    "id": "msg-haiku-1",
                    "model": "us.anthropic.claude-haiku-4-5-v1",
                    "usage": {
                        "input_tokens": 500_000,
                        "output_tokens": 250_000,
                        "cache_creation_input_tokens": 500_000,
                        "cache_read_input_tokens": 5_000_000,
                    },
                }
            },
        ]
        transcript.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

        pricing = self.config["pricing_per_million_usd"]
        stats = analyze_claude_transcripts(projects_dir, pricing, days=7)

        self.assertEqual(stats["sessions"], 1)
        # Opus: 1M*5 + 0.1M*25 + 3M*0.5 = 5 + 2.5 + 1.5 = 9.0
        self.assertAlmostEqual(stats["by_tier"]["opus"]["usd"], 9.0, places=4)
        # Haiku: 0.5M*1.0 + 0.25M*5.0 + 0.5M*1.25 + 5M*0.1 = 0.5 + 1.25 + 0.625 + 0.5 = 2.875
        self.assertAlmostEqual(stats["by_tier"]["haiku"]["usd"], 2.875, places=4)
        self.assertAlmostEqual(stats["total_usd"], 11.875, places=4)

        # Cache hit rate: (3M + 5M) / (1M + 3M + 0.5M + 0.5M + 5M) = 8M / 10M = 80.0%
        self.assertAlmostEqual(stats["cache_hit_rate_pct"], 80.0, places=2)

        self.store.record_saving("s1", "read_guard", "blocked_lockfile", 40960, "package-lock.json")
        self.store.record_saving("s1", "output_compress", "compressed_bash", 20480, "pytest")
        report = build_report(projects_dir, pricing, self.store, days=7)

        self.assertIn("Cache Hit Rate: 80.0%", report)
        self.assertIn("opus", report)
        self.assertIn("haiku", report)
        self.assertIn("read_guard.blocked_lockfile: 1x (40.0 KB saved)", report)
        self.assertIn("output_compress.compressed_bash: 1x (20.0 KB saved)", report)
        self.assertIn("Total context saved: 60.0 KB", report)

        empty_report = format_report(stats, [])
        self.assertIn("(no savings events recorded yet)", empty_report)


class TestCliAndInstaller(GovernorTestBase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cli = load_cc_gov_module()

    def test_merge_settings_idempotent_and_preserves_user_hooks(self) -> None:
        existing = {
            "theme": "dark",
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Write",
                        "hooks": [{"type": "command", "command": "echo user-pre-write"}],
                    }
                ],
                "Notification": [
                    {
                        "matcher": "*",
                        "hooks": [{"type": "command", "command": "echo notify"}],
                    }
                ],
            },
        }

        merged_once, skipped_once = self.cli.merge_settings(existing, include_statusline=True)
        merged_twice, skipped_twice = self.cli.merge_settings(merged_once, include_statusline=True)
        self.assertEqual(merged_once, merged_twice)
        self.assertEqual(skipped_once, [])
        self.assertEqual(skipped_twice, [])

        # Preserves unrelated keys and user hooks
        self.assertEqual(merged_once["theme"], "dark")
        self.assertEqual(len(merged_once["hooks"]["Notification"]), 1)
        self.assertEqual(len(merged_once["hooks"]["PreToolUse"]), 2)
        self.assertEqual(
            merged_once["hooks"]["PreToolUse"][0]["hooks"][0]["command"],
            "echo user-pre-write",
        )

        # Registers all 6 hook events + statusLine using bin/cc-hook
        for event_name in ("SessionStart", "PreToolUse", "PostToolUse", "PostToolUseFailure", "PreCompact", "Stop"):
            entries = merged_once["hooks"][event_name]
            gov_entries = [e for e in entries if self.cli.is_governor_entry(e)]
            self.assertEqual(len(gov_entries), 1, f"Missing/duplicate governor hook for {event_name}")
            cmd = gov_entries[0]["hooks"][0]["command"]
            self.assertIn("bin/cc-hook", cmd)
            self.assertTrue(cmd.endswith(f" {event_name}"))

        self.assertIn("statusLine", merged_once)
        self.assertIn("bin/cc-hook statusLine", merged_once["statusLine"]["command"])

    def test_merge_settings_preserves_existing_workplace_keys_without_force(self) -> None:
        workplace = {
            "statusLine": {"type": "command", "command": "work-statusline"},
            "plansDirectory": "./work-plans",
            "model": "work-custom-opus",
            "env": {"CLAUDE_CODE_EFFORT_LEVEL": "high", "CLAUDE_CODE_USE_BEDROCK": "1"},
        }
        merged, skipped = self.cli.merge_settings(
            workplace,
            include_statusline=True,
            plans_directory="./plans",
            apply_profile=self.config["profiles"]["opusplan"],
            force_overwrite=False,
        )
        self.assertEqual(merged["statusLine"]["command"], "work-statusline")
        self.assertEqual(merged["plansDirectory"], "./work-plans")
        self.assertEqual(merged["model"], "work-custom-opus")
        self.assertEqual(merged["env"]["CLAUDE_CODE_EFFORT_LEVEL"], "high")
        self.assertEqual(merged["env"]["CLAUDE_CODE_SUBAGENT_MODEL"], "haiku")
        self.assertIn("statusLine", skipped)
        self.assertIn("plansDirectory", skipped)
        self.assertIn("model", skipped)
        self.assertIn("env.CLAUDE_CODE_EFFORT_LEVEL", skipped)

    def test_remove_from_settings_removes_only_governor_entries(self) -> None:
        existing = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Write",
                        "hooks": [{"type": "command", "command": "echo keep-me"}],
                    }
                ],
            }
        }
        merged, _ = self.cli.merge_settings(existing, include_statusline=True)
        cleaned = self.cli.remove_from_settings(merged)

        self.assertNotIn("statusLine", cleaned)
        self.assertEqual(list(cleaned["hooks"].keys()), ["PreToolUse"])
        self.assertEqual(len(cleaned["hooks"]["PreToolUse"]), 1)
        self.assertEqual(cleaned["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "echo keep-me")

        # Removing from governor-only settings cleans out empty hooks dict too
        only_gov, _ = self.cli.merge_settings(
            {"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}},
            include_statusline=True,
            apply_profile=self.config["profiles"]["opusplan"],
            autocompact_pct=65,
        )
        cleaned_empty = self.cli.remove_from_settings(only_gov)
        self.assertNotIn("hooks", cleaned_empty)
        self.assertNotIn("statusLine", cleaned_empty)
        self.assertEqual(cleaned_empty["model"], "opusplan")

        # remove_profile=True also strips governor model & profile env while keeping workplace env
        cleaned_full = self.cli.remove_from_settings(only_gov, remove_profile=True)
        self.assertNotIn("model", cleaned_full)
        self.assertEqual(cleaned_full["env"], {"CLAUDE_CODE_USE_BEDROCK": "1"})

    def test_build_launch_plan_auto_inherits_skips_dup_overlay_and_explicit_bedrock(self) -> None:
        self.assertEqual(self.config["default_profile"], "opusplan")

        empty_settings = self.tmp / "empty-settings.json"
        # In default "auto" mode, does not clobber or force CLAUDE_CODE_USE_BEDROCK,
        # omits deprecated ANTHROPIC_SMALL_FAST_MODEL, and passes an additive --settings overlay file.
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_CODE_USE_BEDROCK", None)
            os.environ.pop("ANTHROPIC_SMALL_FAST_MODEL", None)
            env, cmd = self.cli.build_launch_plan(
                config=self.config,
                profile_name="opusplan",
                extra_claude_args=["-p", "summarize repo"],
                installed_settings_path=empty_settings,
            )
        self.assertNotIn("CLAUDE_CODE_USE_BEDROCK", env)
        self.assertNotIn("ANTHROPIC_SMALL_FAST_MODEL", env)
        self.assertEqual(env["CLAUDE_CODE_EFFORT_LEVEL"], "medium")
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"], "1")
        self.assertEqual(env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"], "65")
        self.assertIn("opusplan", cmd)
        self.assertIn("--settings", cmd)
        overlay_path = Path(cmd[cmd.index("--settings") + 1])
        self.assertTrue(overlay_path.exists())
        overlay_data = json.loads(overlay_path.read_text(encoding="utf-8"))
        self.assertNotIn("plansDirectory", overlay_data)
        self.assertIn("--max-budget-usd", cmd)
        idx = cmd.index("--max-budget-usd")
        self.assertEqual(cmd[idx + 1], "6.00")

        # When hooks are already installed in ~/.claude/settings.json, skip --settings overlay to avoid duplicate hooks
        installed_settings = self.tmp / "installed-settings.json"
        merged_installed, _ = self.cli.merge_settings({}, include_statusline=True)
        installed_settings.write_text(json.dumps(merged_installed), encoding="utf-8")
        _, cmd_no_dup = self.cli.build_launch_plan(
            config=self.config,
            profile_name="opusplan",
            installed_settings_path=installed_settings,
        )
        self.assertNotIn("--settings", cmd_no_dup)

        # When bedrock.enabled is explicitly True, sets CLAUDE_CODE_USE_BEDROCK=1
        cfg_forced = json.loads(json.dumps(self.config))
        cfg_forced["bedrock"]["enabled"] = True
        env2, _ = self.cli.build_launch_plan(
            config=cfg_forced,
            profile_name="opus-lean",
            installed_settings_path=empty_settings,
        )
        self.assertEqual(env2["CLAUDE_CODE_USE_BEDROCK"], "1")

        # apply_profile writes model + subagent/effort env into settings.json cleanly
        merged, skipped = self.cli.merge_settings(
            {"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}},
            plans_directory="./plans",
            apply_profile=self.config["profiles"]["opusplan"],
        )
        self.assertEqual(skipped, [])
        self.assertEqual(merged["model"], "opusplan")
        self.assertEqual(merged["plansDirectory"], "./plans")
        self.assertEqual(merged["env"]["CLAUDE_CODE_USE_BEDROCK"], "1")
        self.assertEqual(merged["env"]["CLAUDE_CODE_SUBAGENT_MODEL"], "haiku")
        self.assertEqual(merged["env"]["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"], "1")
        self.assertNotIn("ANTHROPIC_SMALL_FAST_MODEL", merged["env"])

    def test_plans_handles_null_plans_directory_and_init_repo_writes_permissions_deny(self) -> None:
        # cmd_plans must not crash when plans_directory is null and no plans exist
        empty_home = self.tmp / "empty-home"
        empty_home.mkdir()
        parser = self.cli.build_parser()
        args = parser.parse_args(["--config", str(ROOT / "config" / "governor.json"), "plans", "--cwd", str(self.tmp)])
        with mock.patch("pathlib.Path.home", return_value=empty_home):
            rc = self.cli.cmd_plans(args)
        self.assertEqual(rc, 0)

        # init-repo writes native permissions.deny rules into .claude/settings.local.json and preserves existing keys
        repo = self.tmp / "sample-repo"
        repo.mkdir()
        local_settings = repo / ".claude" / "settings.local.json"
        local_settings.parent.mkdir(parents=True)
        local_settings.write_text(json.dumps({"permissions": {"deny": ["Read(./.env)"]}}), encoding="utf-8")

        init_args = parser.parse_args(["init-repo", str(repo)])
        self.assertEqual(self.cli.cmd_init_repo(init_args), 0)
        data = json.loads(local_settings.read_text(encoding="utf-8"))
        deny = data["permissions"]["deny"]
        self.assertIn("Read(./.env)", deny)
        self.assertIn("Read(./package-lock.json)", deny)
        self.assertIn("Read(./dist/**)", deny)

    def test_user_config_override_deep_merges_with_defaults(self) -> None:
        override_path = self.tmp / "user-config.json"
        override_path.write_text(
            json.dumps({"plugins": {"cost_guard": {"session_hard_cap_usd": 12.5}}}),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"CC_GOV_USER_CONFIG": str(override_path)}, clear=False):
            cfg = load_config()
        self.assertEqual(cfg["plugins"]["cost_guard"]["session_hard_cap_usd"], 12.5)
        self.assertEqual(cfg["plugins"]["cost_guard"]["max_consecutive_tool_errors"], 5)
        self.assertEqual(cfg["default_profile"], "opusplan")

    def test_has_governor_hooks_installed_detection(self) -> None:
        settings_path = self.tmp / "settings.json"
        self.assertFalse(self.cli.has_governor_hooks_installed(settings_path))

        settings_path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"command": "echo hi"}]}]}}), encoding="utf-8")
        self.assertFalse(self.cli.has_governor_hooks_installed(settings_path))

        merged, _ = self.cli.merge_settings({}, include_statusline=True)
        settings_path.write_text(json.dumps(merged), encoding="utf-8")
        self.assertTrue(self.cli.has_governor_hooks_installed(settings_path))

    def test_shell_completions_stay_in_sync_with_all_subcommands_and_profiles(self) -> None:
        parser = self.cli.build_parser()
        zsh_out = self.cli.generate_zsh_completion(parser, self.config)
        bash_out = self.cli.generate_bash_completion(parser, self.config)

        expected_cmds = (
            "launch", "report", "checkpoint", "plugins", "install",
            "uninstall", "plans", "update", "completion", "init-repo",
        )
        for cmd_name in expected_cmds:
            self.assertIn(cmd_name, zsh_out)
            self.assertIn(cmd_name, bash_out)

        for profile_name in self.config["profiles"]:
            self.assertIn(profile_name, zsh_out)
            self.assertIn(profile_name, bash_out)

        comp_dir = self.cli.refresh_cached_completions(self.config)
        self.assertTrue((comp_dir / "cc-gov.zsh").exists())
        self.assertTrue((comp_dir / "cc-gov.bash").exists())


if __name__ == "__main__":
    unittest.main()
