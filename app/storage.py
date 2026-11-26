"""SQLite persistence.

Only rows with ``status = 'published'`` define the active configuration;
the active one is the most recent such row.  Failed / infeasible attempts are
kept as an audit trail but never become active, so after any error the
application keeps using the last published whole configuration.

The drill runs single-process (the container uses one gunicorn worker with
threads), so one shared connection guarded by an RLock is sufficient and
avoids connection leaks.  Each method finishes quickly; the slow simulated
device push happens outside the database.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    version_no    INTEGER,
    status        TEXT NOT NULL,          -- published | no_solution | publish_failed | invalid_rules
    created_at    TEXT NOT NULL,
    simulate_fail INTEGER NOT NULL DEFAULT 0,
    message       TEXT,
    entries       INTEGER,
    cpu_frames    INTEGER,
    hw_limit      INTEGER,
    cpu_limit     INTEGER,
    payload_json  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_revisions_status_id ON revisions(status, id);

CREATE TABLE IF NOT EXISTS replay_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    revision_id    INTEGER,
    created_at     TEXT NOT NULL,
    total_frames   INTEGER,
    cpu_frames     INTEGER,
    hw_frames      INTEGER,
    all_correct    INTEGER NOT NULL DEFAULT 1,
    detail_json    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_replay_runs_rev ON replay_runs(revision_id, id);

CREATE TABLE IF NOT EXISTS queue_drill_reports (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        TEXT NOT NULL,
    rev_a             INTEGER,
    rev_b             INTEGER,
    switch_tick       INTEGER NOT NULL,
    queue_capacity    INTEGER NOT NULL,
    cpu_rate          INTEGER NOT NULL,
    batch_count       INTEGER NOT NULL DEFAULT 0,
    arrived_frames    INTEGER NOT NULL DEFAULT 0,
    hardware_frames   INTEGER NOT NULL DEFAULT 0,
    overflow_frames   INTEGER NOT NULL DEFAULT 0,
    accepted_frames   INTEGER NOT NULL DEFAULT 0,
    served_frames     INTEGER NOT NULL DEFAULT 0,
    peak_backlog      INTEGER NOT NULL DEFAULT 0,
    drain_tick        INTEGER,
    params_json       TEXT NOT NULL,
    summary_json      TEXT NOT NULL,
    index_json        TEXT NOT NULL,
    detail_json       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_queue_reports_created
    ON queue_drill_reports(created_at);
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Storage:
    def __init__(self, db_path: str):
        self.db_path = db_path
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._index_cache: dict[int, dict] = {}
        self._conn = sqlite3.connect(
            db_path, timeout=15, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # ---------------- revisions ----------------

    def insert_revision(self, *, status: str, payload: dict,
                        version_no: int | None = None,
                        message: str | None = None,
                        entries: int | None = None,
                        cpu_frames: int | None = None,
                        hw_limit: int | None = None,
                        cpu_limit: int | None = None,
                        simulate_fail: bool = False) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO revisions
                   (version_no, status, created_at, simulate_fail, message,
                    entries, cpu_frames, hw_limit, cpu_limit, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (version_no, status, utcnow_iso(), 1 if simulate_fail else 0,
                 message, entries, cpu_frames, hw_limit, cpu_limit,
                 json.dumps(payload, ensure_ascii=False)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def next_version_no(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(version_no), 0) + 1 AS v "
                "FROM revisions WHERE status='published'"
            ).fetchone()
            return int(row["v"])

    def get_revision(self, revision_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM revisions WHERE id = ?", (revision_id,)
            ).fetchone()
        return self._row_to_revision(row) if row else None

    def latest_published(self) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM revisions WHERE status='published' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return self._row_to_revision(row) if row else None

    def list_revisions(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM revisions ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_revision(r) for r in rows]

    @staticmethod
    def _row_to_revision(row: sqlite3.Row) -> dict:
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        return item

    # ---------------- replay runs ----------------

    def insert_replay_run(self, *, revision_id: int | None, detail: dict,
                          total_frames: int, cpu_frames: int,
                          hw_frames: int, all_correct: bool) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO replay_runs
                   (revision_id, created_at, total_frames, cpu_frames,
                    hw_frames, all_correct, detail_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (revision_id, utcnow_iso(), total_frames, cpu_frames,
                 hw_frames, 1 if all_correct else 0,
                 json.dumps(detail, ensure_ascii=False)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_replay_run(self, run_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM replay_runs WHERE id = ?", (run_id,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["detail"] = json.loads(item.pop("detail_json"))
        return item

    def list_replay_runs(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, revision_id, created_at, total_frames, "
                "cpu_frames, hw_frames, all_correct "
                "FROM replay_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------- CPU queue drill reports ----------------

    def insert_queue_drill_report(self, *, params: dict, summary: dict,
                                  query_index: dict, detail: dict) -> int:
        """Atomically persist one report; return its new report number.

        The id is only observable after commit, so a failed write can never
        hand a caller a usable report number.
        """
        totals = summary or {}
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO queue_drill_reports
                   (created_at, rev_a, rev_b, switch_tick, queue_capacity,
                    cpu_rate, batch_count, arrived_frames, hardware_frames,
                    overflow_frames, accepted_frames, served_frames,
                    peak_backlog, drain_tick,
                    params_json, summary_json, index_json, detail_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (utcnow_iso(),
                 params.get("revision_id_a"), params.get("revision_id_b"),
                 params.get("switch_tick"), params.get("queue_capacity"),
                 params.get("cpu_rate"), params.get("batch_count", 0),
                 totals.get("arrived_frames", 0),
                 totals.get("hardware_frames", 0),
                 totals.get("overflow_frames", 0),
                 totals.get("accepted_frames", 0),
                 totals.get("served_frames", 0),
                 totals.get("peak_backlog", 0),
                 totals.get("drain_tick"),
                 json.dumps(params, ensure_ascii=False),
                 json.dumps(summary, ensure_ascii=False),
                 json.dumps(query_index, ensure_ascii=False),
                 json.dumps(detail, ensure_ascii=False)),
            )
            report_id = int(cur.lastrowid)
            self._conn.commit()
            return report_id

    def get_queue_drill_report(self, report_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM queue_drill_reports WHERE id = ?",
                (report_id,),
            ).fetchone()
        return self._row_to_queue_report(row) if row else None

    def get_queue_query_index(self, report_id: int) -> dict | None:
        """Load only the compact query projection.

        The per-batch detail_json is deliberately not read here: tick-window
        queries never scan raw batch results.  Parsed indexes are cached
        in-process (report rows are immutable once committed).
        """
        cache = self._index_cache
        cached = cache.get(report_id)
        if cached is not None:
            return cached
        with self._lock:
            row = self._conn.execute(
                "SELECT id, index_json FROM queue_drill_reports WHERE id = ?",
                (report_id,),
            ).fetchone()
        if row is None:
            return None
        index = json.loads(row["index_json"])
        if len(cache) >= 64:
            cache.pop(next(iter(cache)))
        cache[report_id] = index
        return index

    def get_queue_report_meta(self, report_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, created_at, rev_a, rev_b, switch_tick, "
                "queue_capacity, cpu_rate, batch_count, arrived_frames, "
                "hardware_frames, overflow_frames, accepted_frames, "
                "served_frames, peak_backlog, drain_tick, "
                "params_json, summary_json "
                "FROM queue_drill_reports WHERE id = ?",
                (report_id,),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["params"] = json.loads(item.pop("params_json"))
        item["summary"] = json.loads(item.pop("summary_json"))
        return item

    def list_queue_drill_reports(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, created_at, rev_a, rev_b, switch_tick, "
                "queue_capacity, cpu_rate, batch_count, arrived_frames, "
                "hardware_frames, overflow_frames, accepted_frames, "
                "served_frames, peak_backlog, drain_tick "
                "FROM queue_drill_reports ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _row_to_queue_report(row: sqlite3.Row) -> dict:
        item = dict(row)
        for col in ("params_json", "summary_json", "index_json",
                    "detail_json"):
            item[col[:-5]] = json.loads(item.pop(col))
        return item
