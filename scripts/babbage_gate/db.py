from __future__ import annotations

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
    updated_at TEXT NOT NULL,
    batch_id TEXT,
    task_kind TEXT NOT NULL DEFAULT 'CODE',
    track TEXT NOT NULL DEFAULT 'backend',
    delivery_mode TEXT NOT NULL DEFAULT 'local',
    review_mode TEXT NOT NULL DEFAULT 'single',
    verifier_models_json TEXT NOT NULL DEFAULT '[]',
    issue_ref TEXT,
    pr_url TEXT,
    pr_identity_json TEXT,
    route_json TEXT,
    cleanup_pending INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    stage TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    max_concurrency INTEGER NOT NULL DEFAULT 3,
    pr_only INTEGER NOT NULL DEFAULT 0,
    target_base TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_deps (
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    blocked_by TEXT NOT NULL,
    PRIMARY KEY (task_id, blocked_by)
);

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    head_sha TEXT NOT NULL,
    slot INTEGER NOT NULL,
    verifier_model TEXT NOT NULL,
    decision TEXT NOT NULL,
    summary TEXT NOT NULL,
    issues_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    role TEXT NOT NULL,
    model TEXT NOT NULL,
    instance_id TEXT,
    outcome TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);
"""

MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("batch_id", "TEXT"),
    ("task_kind", "TEXT NOT NULL DEFAULT 'CODE'"),
    ("track", "TEXT NOT NULL DEFAULT 'backend'"),
    ("delivery_mode", "TEXT NOT NULL DEFAULT 'local'"),
    ("review_mode", "TEXT NOT NULL DEFAULT 'single'"),
    ("verifier_models_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("issue_ref", "TEXT"),
    ("pr_url", "TEXT"),
    ("pr_identity_json", "TEXT"),
    ("route_json", "TEXT"),
    ("cleanup_pending", "INTEGER NOT NULL DEFAULT 0"),
)

UPDATE_COLUMNS = {
    "worktree_path", "branch_name", "base_sha", "head_sha",
    "retry_count", "last_feedback", "escalation_reason",
    "worker_model", "verifier_model", "verifier_models_json",
    "review_mode", "delivery_mode", "batch_id", "issue_ref", "pr_url", "pr_identity_json", "route_json", "cleanup_pending",
}

ARTIFACT_STAGES = {
    "REVIEW_BY_TOWER", "WORKER_OUTPUT", "VERIFIER_REPORT", "GATE_ERROR",
    "EXPLORE_REPORT", "RUNNER_REPORT", "VISUAL_EVIDENCE",
}


def private_dir(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Runtime directory is a symlink: {path}")
    path.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)


def _migrate(conn: sqlite3.Connection) -> None:
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "tasks" not in tables:
        return
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
    if any(col not in existing for col, _ in MIGRATION_COLUMNS):
        with write_transaction(conn):
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
            for col, col_def in MIGRATION_COLUMNS:
                if col not in existing:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {col_def}")
    conn.executescript(DDL)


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
        _migrate(conn)
        yield conn
    finally:
        conn.close()


def init_db(db_path: Path) -> None:
    private_dir(db_path.parent)
    with open_db(db_path) as conn:
        conn.executescript(DDL)


@contextmanager
def write_transaction(conn):
    # A CLI operation can group artifact writes and a state update.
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


def _detect_cycle(edges: dict[str, list[str]], start: str) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for nxt in edges.get(node, ()):
            if dfs(nxt):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    return dfs(start)


def get_all_deps(conn) -> dict[str, list[str]]:
    deps: dict[str, list[str]] = {}
    for row in conn.execute("SELECT task_id, blocked_by FROM task_deps ORDER BY task_id, blocked_by"):
        deps.setdefault(row["task_id"], []).append(row["blocked_by"])
    return deps


def get_task_deps(conn, task_id: str) -> list[str]:
    rows = conn.execute("SELECT blocked_by FROM task_deps WHERE task_id = ? ORDER BY blocked_by", (task_id,))
    return [row["blocked_by"] for row in rows]


def insert_task(conn, ticket: TicketSpec) -> None:
    verifiers = ticket.effective_verifiers()
    review_mode = ticket.effective_review_mode()
    if ticket.blocked_by:
        edges = get_all_deps(conn)
        edges[ticket.task_id] = list(ticket.blocked_by)
        if _detect_cycle(edges, ticket.task_id):
            raise ValueError(f"Dependency cycle detected involving task: {ticket.task_id}")
    try:
        conn.execute(
            """INSERT INTO tasks
               (task_id, state, ticket_json, worker_model, verifier_model, max_retries, updated_at,
                batch_id, task_kind, track, delivery_mode, review_mode, verifier_models_json, issue_ref)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ticket.task_id, State.PENDING, ticket.model_dump_json(),
                ticket.worker_model, ticket.verifier_model, ticket.max_retries, utc_now(),
                ticket.batch_id, ticket.task_kind, ticket.track, ticket.delivery_mode,
                review_mode, json.dumps(verifiers, ensure_ascii=False), ticket.issue_ref,
            ),
        )
        for dep in dict.fromkeys(ticket.blocked_by):
            conn.execute(
                "INSERT INTO task_deps (task_id, blocked_by) VALUES (?, ?)",
                (ticket.task_id, dep),
            )
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"Task already exists: {ticket.task_id}") from exc


def get_task(conn, task_id: str) -> dict:
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        raise KeyError(f"Unknown task: {task_id}")
    return dict(row)


def list_tasks(conn, *, batch_id: str | None = None) -> list[dict]:
    if batch_id is not None:
        rows = conn.execute(
            """SELECT task_id, state, batch_id, task_kind, track, delivery_mode, review_mode,
                      worker_model, verifier_model, head_sha, pr_url,
                      retry_count, max_retries, escalation_reason, updated_at
               FROM tasks WHERE batch_id = ? ORDER BY updated_at DESC, task_id""",
            (batch_id,),
        )
    else:
        rows = conn.execute(
            """SELECT task_id, state, batch_id, task_kind, track, delivery_mode, review_mode,
                      worker_model, verifier_model, head_sha, pr_url,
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
    if stage not in ARTIFACT_STAGES:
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


def create_batch(conn, batch_id: str, *, max_concurrency: int = 3, pr_only: bool = False, target_base: str | None = None) -> dict:
    if max_concurrency < 1:
        raise ValueError("Concurrency must be positive")
    now = utc_now()
    try:
        conn.execute(
            """INSERT INTO batches (batch_id, state, max_concurrency, pr_only, target_base, created_at, updated_at)
               VALUES (?, 'ACTIVE', ?, ?, ?, ?, ?)""",
            (batch_id, max_concurrency, int(pr_only), target_base, now, now),
        )
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"Batch already exists: {batch_id}") from exc
    return get_batch(conn, batch_id)


def get_batch(conn, batch_id: str) -> dict:
    row = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
    if row is None:
        raise KeyError(f"Unknown batch: {batch_id}")
    data = dict(row)
    data["pr_only"] = bool(data["pr_only"])
    return data


def list_batches(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM batches ORDER BY updated_at DESC, batch_id")
    result = []
    for row in rows:
        data = dict(row)
        data["pr_only"] = bool(data["pr_only"])
        result.append(data)
    return result


def update_batch(conn, batch_id: str, **updates) -> dict:
    allowed = {"state", "max_concurrency", "pr_only", "target_base"}
    invalid = updates.keys() - allowed
    if invalid:
        raise ValueError(f"Invalid batch fields: {', '.join(sorted(invalid))}")
    values = {**updates, "updated_at": utc_now()}
    if "pr_only" in values:
        values["pr_only"] = int(bool(values["pr_only"]))
    assignments = ", ".join(f"{k} = ?" for k in values)
    conn.execute(f"UPDATE batches SET {assignments} WHERE batch_id = ?", (*values.values(), batch_id))
    return get_batch(conn, batch_id)


def record_review(
    conn, task_id: str, head_sha: str, slot: int, verifier_model: str,
    decision: str, summary: str, issues: list[str],
) -> None:
    conn.execute(
        """INSERT INTO reviews (task_id, head_sha, slot, verifier_model, decision, summary, issues_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (task_id, head_sha, slot, verifier_model, decision, summary, json.dumps(issues, ensure_ascii=False), utc_now()),
    )


def get_reviews_for_sha(conn, task_id: str, head_sha: str) -> dict[int, dict]:
    rows = conn.execute(
        """SELECT * FROM reviews WHERE task_id = ? AND head_sha = ?
           ORDER BY id ASC""",
        (task_id, head_sha),
    )
    by_slot: dict[int, dict] = {}
    for row in rows:
        item = dict(row)
        item["issues"] = json.loads(item["issues_json"])
        by_slot[item["slot"]] = item
    return by_slot


def record_run(
    conn, task_id: str, role: str, model: str, outcome: str,
    *, instance_id: str | None = None, detail: str | None = None,
) -> None:
    conn.execute(
        """INSERT INTO runs (task_id, role, model, instance_id, outcome, detail, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (task_id, role, model, instance_id, outcome, detail, utc_now()),
    )


def list_runs(conn, *, since: str | None = None) -> list[dict]:
    if since:
        rows = conn.execute("SELECT * FROM runs WHERE created_at >= ? ORDER BY id ASC", (since,))
    else:
        rows = conn.execute("SELECT * FROM runs ORDER BY id ASC")
    return [dict(row) for row in rows]
