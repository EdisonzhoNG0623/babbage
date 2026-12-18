import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .schemas import ALLOWED_TRANSITIONS, InvalidStateTransitionError, State, TicketSpec


DDL = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    ticket_json TEXT NOT NULL,
    worker_model TEXT NOT NULL,
    verifier_model TEXT NOT NULL,
    worktree_path TEXT,
    branch_name TEXT,
    base_sha TEXT,
    head_sha TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 2,
    last_feedback TEXT,
    escalation_reason TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    stage TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

UPDATE_COLUMNS = {
    "worktree_path", "branch_name", "base_sha", "head_sha",
    "retry_count", "last_feedback", "escalation_reason",
}


def private_dir(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Runtime directory is a symlink: {path}")
    path.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)


@contextmanager
def open_db(db_path: Path):
    for suffix in ("", "-wal", "-shm"):
        if db_path.with_name(db_path.name + suffix).is_symlink():
            raise ValueError(f"SQLite file is a symlink: {db_path.name}{suffix}")
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        yield conn
    finally:
        conn.close()


def init_db(db_path: Path) -> None:
    private_dir(db_path.parent)
    with open_db(db_path) as conn:
        conn.executescript(DDL)


@contextmanager
def write_transaction(conn):
    # A CLI operation may already hold the write lock across Git and DB changes.
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def insert_task(conn, ticket: TicketSpec) -> None:
    try:
        conn.execute(
            """INSERT INTO tasks
               (task_id, state, ticket_json, worker_model, verifier_model, max_retries, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (ticket.task_id, State.PENDING, ticket.model_dump_json(), ticket.worker_model,
             ticket.verifier_model, ticket.max_retries, utc_now()),
        )
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"Task already exists: {ticket.task_id}") from exc


def get_task(conn, task_id: str) -> dict:
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        raise KeyError(f"Unknown task: {task_id}")
    return dict(row)


def list_tasks(conn) -> list[dict]:
    rows = conn.execute(
        """SELECT task_id, state, worker_model, verifier_model, head_sha,
                  retry_count, max_retries, escalation_reason, updated_at
           FROM tasks ORDER BY updated_at DESC, task_id"""
    )
    return [dict(row) for row in rows]


def _update(conn, task_id: str, updates: dict) -> dict:
    values = {**updates, "updated_at": utc_now()}
    assignments = ", ".join(f"{column} = ?" for column in values)
    conn.execute(f"UPDATE tasks SET {assignments} WHERE task_id = ?", (*values.values(), task_id))
    return get_task(conn, task_id)


def _check_columns(updates: dict) -> None:
    invalid = updates.keys() - UPDATE_COLUMNS
    if invalid:
        raise ValueError(f"Invalid task fields: {', '.join(sorted(invalid))}")


def transition_state(conn, task_id: str, next_state: str, **updates) -> dict:
    _check_columns(updates)
    with write_transaction(conn):
        current_state = get_task(conn, task_id)["state"]
        if next_state not in ALLOWED_TRANSITIONS[current_state]:
            raise InvalidStateTransitionError(f"Cannot transition from {current_state} to {next_state}")
        return _update(conn, task_id, {**updates, "state": next_state})


def update_task_fields(conn, task_id: str, **updates) -> dict:
    _check_columns(updates)
    with write_transaction(conn):
        return _update(conn, task_id, updates)


def save_artifact(conn, task_id: str, stage: str, payload: dict) -> str:
    if stage not in {"WORKER_OUTPUT", "VERIFIER_REPORT", "GATE_ERROR"}:
        raise ValueError(f"Unknown artifact stage: {stage}")
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    conn.execute(
        """INSERT INTO artifacts (task_id, stage, payload_json, content_digest, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (task_id, stage, payload_json, digest, utc_now()),
    )
    return digest


def get_latest_artifact(conn, task_id: str, stage: str) -> dict | None:
    row = conn.execute(
        """SELECT payload_json FROM artifacts WHERE task_id = ? AND stage = ?
           ORDER BY id DESC LIMIT 1""",
        (task_id, stage),
    ).fetchone()
    return json.loads(row["payload_json"]) if row else None
