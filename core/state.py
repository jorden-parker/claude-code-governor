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
CACHE_DIR = Path(
    os.environ.get("CC_GOV_CACHE_DIR", str(Path.home() / ".cache" / "claude-code-governor"))
)


def load_config(path: Path | None = None) -> dict:
    target = path or CONFIG_PATH
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return {}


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
        self.db_path = db_path or (CACHE_DIR / "state.db")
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
            }
        return dict(row)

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
        for row in rows:
            prev_off = int(row["offset_val"])
            prev_lim = int(row["limit_val"])
            # Previous read was full file (limit_val == -1 and offset_val == 0)
            if prev_lim == -1 and prev_off == 0:
                return dict(row)
            # Current request is a subset of previous bounded read
            if prev_lim > 0 and limit_val > 0:
                if offset_val >= prev_off and (offset_val + limit_val) <= (prev_off + prev_lim):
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
