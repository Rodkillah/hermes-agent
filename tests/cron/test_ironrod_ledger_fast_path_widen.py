"""Iron Rod: the schema fast path of cron/executions.py must not skip the status CHECK widening.

Regression of 10/12/2026 (v1.0.0 cutover): a ledger created under v0.23.2 already carried every
column and index, so the fast path returned before ``_widen_status_check`` and every
``record_missed_occurrences`` failed with ``CHECK constraint failed``.
"""
import sqlite3

from cron import executions as ex

_OLD_TABLE = """CREATE TABLE executions (
     id TEXT PRIMARY KEY, job_id TEXT NOT NULL, source TEXT NOT NULL,
     process_id TEXT NOT NULL, pid INTEGER NOT NULL, process_started_at INTEGER,
     status TEXT NOT NULL CHECK(status IN
       ('claimed','running','completed','failed','unknown')),
     handoff_pending INTEGER NOT NULL DEFAULT 0, handoff_started_at REAL,
     claimed_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, error TEXT,
     delivery_outcome TEXT, scheduled_instant TEXT, progress_at TEXT)"""


def _old_ledger(path):
    conn = sqlite3.connect(path)
    conn.execute(_OLD_TABLE)
    conn.execute("CREATE INDEX idx_executions_job_claimed ON executions(job_id, claimed_at DESC, id DESC)")
    conn.execute("CREATE INDEX idx_executions_status_claimed ON executions(status, claimed_at DESC, id DESC)")
    conn.execute("CREATE INDEX idx_executions_occurrence ON executions(job_id, scheduled_instant) "
                 "WHERE status='completed'")
    conn.commit()
    conn.close()


def test_pre_widen_ledger_with_all_columns_accepts_missed(tmp_path, monkeypatch):
    db = tmp_path / "executions.db"
    _old_ledger(db)
    monkeypatch.setattr(ex, "EXECUTIONS_FILE", db)
    record = ex.record_missed_occurrences("job-1", count=2, first_instant=None, detail="test")
    assert record is not None and record["status"] == "missed"
    sql = sqlite3.connect(db).execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='executions'").fetchone()[0]
    assert "'missed'" in sql and "'cancelled'" in sql
