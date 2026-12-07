"""Shared SQLite (WAL) state store and config loader for claude-code-governor."""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("CC_GOV_CONFIG", str(ROOT / "config" / "governor.json")))
USER_CONFIG_PATH = Path(
    os.environ.get("CC_GOV_USER_CONFIG", str(Path.home() / ".config" / "claude-code-governor" / "config.json"))
)
CACHE_DIR = Path(
    os.environ.get("CC_GOV_CACHE_DIR", str(Path.home() / ".cache" / "claude-code-governor"))
)
DEFAULT_UNBOUNDED_READ_LINES = 2000


def get_cache_dir() -> Path:
    return Path(os.environ.get("CC_GOV_CACHE_DIR", str(Path.home() / ".cache" / "claude-code-governor")))


def _deep_merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def load_config(path: Path | None = None) -> dict:
    target = path or Path(os.environ.get("CC_GOV_CONFIG", str(CONFIG_PATH)))
    try:
        base = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        base = {}
    if path is None:
        user_path = Path(os.environ.get("CC_GOV_USER_CONFIG", str(USER_CONFIG_PATH)))
        if user_path.exists():
            try:
                override = json.loads(user_path.read_text(encoding="utf-8"))
                if isinstance(override, dict):
                    base = _deep_merge(base, override)
            except Exception:
                pass
    return base


def calculate_usage_cost(usage: dict, rates: dict) -> float:
    """Compute USD cost for a single Anthropic/Bedrock usage payload."""
    inp = int(usage.get("input_tokens", 0) or 0)
    out = int(usage.get("output_tokens", 0) or 0)
    cw_total = int(usage.get("cache_creation_input_tokens", 0) or 0)
    cr = int(usage.get("cache_read_input_tokens", 0) or 0)

    input_rate = float(rates.get("input", 5.0))
    output_rate = float(rates.get("output", 25.0))
    cw_5m_rate = float(rates.get("cache_write", input_rate * 1.25))
    cw_1h_rate = float(rates.get("cache_write_1h", input_rate * 2.0))
    cr_rate = float(rates.get("cache_read", input_rate * 0.1))

    cc_detail = usage.get("cache_creation")
    if isinstance(cc_detail, dict) and (
        cc_detail.get("ephemeral_1h_input_tokens") or cc_detail.get("ephemeral_5m_input_tokens")
    ):
        cw_5m = int(cc_detail.get("ephemeral_5m_input_tokens", 0) or 0)
        cw_1h = int(cc_detail.get("ephemeral_1h_input_tokens", 0) or 0)
        cw_cost = cw_5m * cw_5m_rate + cw_1h * cw_1h_rate
    else:
        cw_cost = cw_total * cw_5m_rate

    return (inp * input_rate + out * output_rate + cw_cost + cr * cr_rate) / 1_000_000.0


def env_float(name: str, default: float) -> float:
    val = os.environ.get(name)
    if val is None or val == "":
        return default
    try:
        return float(val)
    except ValueError:
        return default


def classify_model_tier(model_id: str) -> str:
    lowered = (model_id or "").lower()
    if "haiku" in lowered:
        return "haiku"
    if "sonnet" in lowered:
        return "sonnet"
    if "opus" in lowered:
        return "opus"
    return "opus"


class StateStore:
    """Concurrency-safe SQLite store (WAL mode) shared across all plugins."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or (get_cache_dir() / "state.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS session_meta (
                session_id TEXT PRIMARY KEY,
                turn_count INTEGER NOT NULL DEFAULT 0,
                error_streak INTEGER NOT NULL DEFAULT 0,
                last_usd REAL NOT NULL DEFAULT 0.0,
                authoritative_usd REAL,
                authoritative_at REAL NOT NULL DEFAULT 0.0,
                warned_session_cap INTEGER NOT NULL DEFAULT 0,
                warned_daily_cap INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS daily_spend (
                day TEXT NOT NULL,
                session_id TEXT NOT NULL,
                usd REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (day, session_id)
            );

            CREATE TABLE IF NOT EXISTS session_reads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                file_path TEXT NOT NULL,
                offset_val INTEGER NOT NULL DEFAULT 0,
                limit_val INTEGER NOT NULL DEFAULT -1,
                mtime_ns INTEGER NOT NULL DEFAULT 0,
                turn_num INTEGER NOT NULL DEFAULT 0,
                outline TEXT DEFAULT '',
                nudge_count INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_reads_session_file
                ON session_reads(session_id, file_path);

            CREATE TABLE IF NOT EXISTS session_edits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                file_path TEXT NOT NULL,
                checked INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_edits_session
                ON session_edits(session_id, checked);

            CREATE TABLE IF NOT EXISTS checkpoints (
                repo_key TEXT PRIMARY KEY,
                branch TEXT NOT NULL DEFAULT '',
                goal TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                files_json TEXT NOT NULL DEFAULT '[]',
                last_test TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS savings_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL,
                session_id TEXT NOT NULL,
                plugin TEXT NOT NULL,
                event_type TEXT NOT NULL,
                saved_bytes INTEGER NOT NULL DEFAULT 0,
                detail TEXT DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_savings_day ON savings_events(day);
            """
        )
        # Lightweight forward-compatible migration for existing SQLite DBs
        cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(session_meta)").fetchall()}
        if "authoritative_usd" not in cols:
            self.conn.execute("ALTER TABLE session_meta ADD COLUMN authoritative_usd REAL")
        if "authoritative_at" not in cols:
            self.conn.execute("ALTER TABLE session_meta ADD COLUMN authoritative_at REAL NOT NULL DEFAULT 0.0")
        if "warned_session_cap" not in cols:
            self.conn.execute("ALTER TABLE session_meta ADD COLUMN warned_session_cap INTEGER NOT NULL DEFAULT 0")
        if "warned_daily_cap" not in cols:
            self.conn.execute("ALTER TABLE session_meta ADD COLUMN warned_daily_cap INTEGER NOT NULL DEFAULT 0")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # -- Session turn & error tracking --
    def get_session_meta(self, session_id: str) -> dict:
        row = self.conn.execute(
            "SELECT * FROM session_meta WHERE session_id = ?", (session_id,)
        ).fetchone()
        if not row:
            return {
                "session_id": session_id,
                "turn_count": 0,
                "error_streak": 0,
                "last_usd": 0.0,
                "authoritative_usd": None,
                "authoritative_at": 0.0,
                "warned_session_cap": 0,
                "warned_daily_cap": 0,
            }
        return dict(row)

    def mark_warned(self, session_id: str, kind: str) -> bool:
        """Mark a budget warning ('session' or 'daily') once per session. Returns True if newly marked."""
        col = "warned_session_cap" if kind == "session" else "warned_daily_cap"
        meta = self.get_session_meta(session_id)
        if int(meta.get(col, 0)):
            return False
        now = time.time()
        self.conn.execute(
            f"""
            INSERT INTO session_meta(session_id, turn_count, error_streak, last_usd, {col}, updated_at)
            VALUES (?, 0, 0, 0.0, 1, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                {col} = 1,
                updated_at = excluded.updated_at
            """,
            (session_id, now),
        )
        self.conn.commit()
        return True

    def get_daily_spend(self, day: str | None = None) -> float:
        target_day = day or dt.date.today().isoformat()
        row = self.conn.execute(
            "SELECT COALESCE(SUM(usd), 0.0) AS total FROM daily_spend WHERE day = ?", (target_day,)
        ).fetchone()
        return float(row["total"]) if row else 0.0

    def record_authoritative_cost(self, session_id: str, total_usd: float) -> None:
        now = time.time()
        self.conn.execute(
            """
            INSERT INTO session_meta(
                session_id, turn_count, error_streak, last_usd, authoritative_usd, authoritative_at, updated_at
            ) VALUES (?, 0, 0, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                last_usd = excluded.last_usd,
                authoritative_usd = excluded.authoritative_usd,
                authoritative_at = excluded.authoritative_at,
                updated_at = excluded.updated_at
            """,
            (session_id, total_usd, total_usd, now, now),
        )
        self.conn.commit()

    def get_authoritative_cost(self, session_id: str, max_age_seconds: float = 120.0) -> float | None:
        meta = self.get_session_meta(session_id)
        val = meta.get("authoritative_usd")
        ts = float(meta.get("authoritative_at") or 0.0)
        if val is None:
            return None
        if (time.time() - ts) > max_age_seconds:
            return None
        return float(val)

    def increment_turn(self, session_id: str) -> int:
        now = time.time()
        self.conn.execute(
            """
            INSERT INTO session_meta(session_id, turn_count, error_streak, last_usd, updated_at)
            VALUES (?, 1, 0, 0.0, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                turn_count = turn_count + 1,
                updated_at = excluded.updated_at
            """,
            (session_id, now),
        )
        self.conn.commit()
        return int(self.get_session_meta(session_id)["turn_count"])

    def update_error_streak(self, session_id: str, failed: bool) -> int:
        now = time.time()
        meta = self.get_session_meta(session_id)
        streak = meta["error_streak"] + 1 if failed else 0
        self.conn.execute(
            """
            INSERT INTO session_meta(session_id, turn_count, error_streak, last_usd, updated_at)
            VALUES (?, 0, ?, 0.0, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                error_streak = excluded.error_streak,
                updated_at = excluded.updated_at
            """,
            (session_id, streak, now),
        )
        self.conn.commit()
        return streak

    def record_spend(self, session_id: str, session_usd: float) -> float:
        today = dt.date.today().isoformat()
        now = time.time()
        self.conn.execute(
            """
            INSERT INTO session_meta(session_id, turn_count, error_streak, last_usd, updated_at)
            VALUES (?, 0, 0, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                last_usd = MAX(last_usd, excluded.last_usd),
                updated_at = excluded.updated_at
            """,
            (session_id, session_usd, now),
        )
        self.conn.execute(
            """
            INSERT INTO daily_spend(day, session_id, usd) VALUES (?, ?, ?)
            ON CONFLICT(day, session_id) DO UPDATE SET usd = MAX(usd, excluded.usd)
            """,
            (today, session_id, session_usd),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT COALESCE(SUM(usd), 0.0) AS total FROM daily_spend WHERE day = ?", (today,)
        ).fetchone()
        return float(row["total"]) if row else session_usd

    # -- Read ledger --
    def record_read(
        self,
        session_id: str,
        file_path: str,
        offset_val: int,
        limit_val: int,
        mtime_ns: int,
        turn_num: int,
        outline: str = "",
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO session_reads(
                session_id, file_path, offset_val, limit_val, mtime_ns, turn_num, outline, nudge_count, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (session_id, file_path, offset_val, limit_val, mtime_ns, turn_num, outline, time.time()),
        )
        self.conn.commit()

    def find_matching_read(
        self,
        session_id: str,
        file_path: str,
        offset_val: int,
        limit_val: int,
        mtime_ns: int,
        min_turn: int,
    ) -> dict | None:
        rows = self.conn.execute(
            """
            SELECT * FROM session_reads
            WHERE session_id = ? AND file_path = ? AND mtime_ns = ? AND turn_num >= ?
            ORDER BY id DESC
            """,
            (session_id, file_path, mtime_ns, min_turn),
        ).fetchall()
        req_off = max(1, offset_val)
        for row in rows:
            prev_off = max(1, int(row["offset_val"]))
            prev_lim = int(row["limit_val"])
            # Previous read was unbounded from start of file (Claude Code truncates at ~2000 lines)
            if prev_lim == -1 and prev_off == 1:
                if limit_val == -1 and req_off == 1:
                    return dict(row)
                if limit_val > 0 and (req_off + limit_val - 1) <= DEFAULT_UNBOUNDED_READ_LINES:
                    return dict(row)
                continue
            # Current request is a subset of previous bounded read
            if prev_lim > 0 and limit_val > 0:
                if req_off >= prev_off and (req_off + limit_val) <= (prev_off + prev_lim):
                    return dict(row)
        return None

    def bump_read_nudge(self, read_id: int) -> None:
        self.conn.execute(
            "UPDATE session_reads SET nudge_count = nudge_count + 1 WHERE id = ?", (read_id,)
        )
        self.conn.commit()

    def invalidate_file_reads(self, session_id: str, file_path: str) -> None:
        self.conn.execute(
            "DELETE FROM session_reads WHERE session_id = ? AND file_path = ?",
            (session_id, file_path),
        )
        self.conn.commit()

    def clear_session_reads(self, session_id: str) -> None:
        self.conn.execute("DELETE FROM session_reads WHERE session_id = ?", (session_id,))
        self.conn.commit()

    # -- Edited files (for fast_check & checkpoints) --
    def record_edit(self, session_id: str, file_path: str) -> None:
        self.conn.execute(
            "INSERT INTO session_edits(session_id, file_path, checked, created_at) VALUES (?, ?, 0, ?)",
            (session_id, file_path, time.time()),
        )
        self.conn.commit()

    def pop_unchecked_edits(self, session_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT file_path FROM session_edits WHERE session_id = ? AND checked = 0",
            (session_id,),
        ).fetchall()
        files = [str(r["file_path"]) for r in rows]
        if files:
            self.conn.execute(
                "UPDATE session_edits SET checked = 1 WHERE session_id = ? AND checked = 0",
                (session_id,),
            )
            self.conn.commit()
        return files

    # -- Checkpoints --
    def get_checkpoint(self, repo_key: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM checkpoints WHERE repo_key = ?", (repo_key,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["files"] = json.loads(d.get("files_json") or "[]")
        except Exception:
            d["files"] = []
        return d

    def upsert_checkpoint(
        self,
        repo_key: str,
        branch: str = "",
        goal: str | None = None,
        notes: str | None = None,
        files: list[str] | None = None,
        last_test: str | None = None,
    ) -> dict:
        existing = self.get_checkpoint(repo_key) or {
            "branch": branch,
            "goal": "",
            "notes": "",
            "files": [],
            "last_test": "",
        }
        new_branch = branch or existing.get("branch", "")
        new_goal = goal if goal is not None else existing.get("goal", "")
        new_notes = notes if notes is not None else existing.get("notes", "")
        new_files = files if files is not None else existing.get("files", [])
        new_test = last_test if last_test is not None else existing.get("last_test", "")
        now = time.time()
        self.conn.execute(
            """
            INSERT INTO checkpoints(repo_key, branch, goal, notes, files_json, last_test, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_key) DO UPDATE SET
                branch = excluded.branch,
                goal = excluded.goal,
                notes = excluded.notes,
                files_json = excluded.files_json,
                last_test = excluded.last_test,
                updated_at = excluded.updated_at
            """,
            (repo_key, new_branch, new_goal, new_notes, json.dumps(new_files), new_test, now),
        )
        self.conn.commit()
        return self.get_checkpoint(repo_key) or {}

    # -- Savings telemetry --
    def record_saving(
        self,
        session_id: str,
        plugin: str,
        event_type: str,
        saved_bytes: int = 0,
        detail: str = "",
    ) -> None:
        today = dt.date.today().isoformat()
        self.conn.execute(
            """
            INSERT INTO savings_events(day, session_id, plugin, event_type, saved_bytes, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (today, session_id, plugin, event_type, int(saved_bytes), detail[:200], time.time()),
        )
        self.conn.commit()

    def get_savings_summary(self, days: int = 7) -> list[dict]:
        cutoff = (dt.date.today() - dt.timedelta(days=max(1, days) - 1)).isoformat()
        rows = self.conn.execute(
            """
            SELECT plugin, event_type, COUNT(*) AS count, COALESCE(SUM(saved_bytes), 0) AS saved_bytes
            FROM savings_events
            WHERE day >= ?
            GROUP BY plugin, event_type
            ORDER BY saved_bytes DESC, count DESC
            """,
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]
