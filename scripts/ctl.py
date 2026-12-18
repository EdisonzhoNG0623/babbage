#!/usr/bin/env python3
"""Babbage's local state machine and Git gates."""

import argparse
import json
import math
import os
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

try:
    from babbage_gate import db, git_ops, render
    from babbage_gate.schemas import (
        ALLOWED_TRANSITIONS, InvalidStateTransitionError, State, TicketSpec, VerifierReport, WorkerOutput,
        get_model_family,
    )
except ModuleNotFoundError as exc:
    if __name__ != "__main__":
        raise
    print(json.dumps({"ok": False, "error": str(exc)}))
    sys.exit(1)


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)

    def print_help(self, file=None):
        print(json.dumps({"ok": True, "help": self.format_help()}), file=file)


def parse_args(argv):
    parser = JsonArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("submit").add_argument("--ticket", type=Path, required=True)
    commands.add_parser("status").add_argument("task_id", nargs="?")
    for name in ("preflight", "next", "gate-worker", "gate-verifier", "approve", "abort"):
        command = commands.add_parser(name)
        command.add_argument("task_id")
        if name == "approve":
            command.add_argument("--sha", required=True)
    return parser.parse_args(argv)


def error_message(exc: Exception) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        return (exc.stderr or exc.stdout or str(exc)).strip()
    if isinstance(exc, KeyError):
        return str(exc.args[0])
    return str(exc)


def prepare_paths(repo: Path, *, initialize: bool) -> Path:
    runtime = repo / ".babbage"
    for path in (runtime, *(runtime / name for name in ("inbox", "prompts", "reports", "worktrees"))):
        if initialize:
            db.private_dir(path)
        elif not path.is_dir() or path.is_symlink():
            raise ValueError(f"Missing or invalid runtime directory: {path}. Run init first.")
    return runtime / "state.db"


def init(repo: Path, db_path: Path) -> dict:
    db.init_db(db_path)
    gitignore = repo / ".gitignore"
    with db.open_db(db_path) as conn, db.write_transaction(conn):
        if gitignore.is_symlink():
            raise ValueError(f"Cannot update a symlink: {gitignore}")
        existing = gitignore.read_bytes() if gitignore.exists() else b""
        if b".babbage/" not in existing.splitlines():
            with gitignore.open("ab") as handle:
                if existing and not existing.endswith(b"\n"):
                    handle.write(b"\n")
                handle.write(b".babbage/\n")
    return {"ok": True, "babbage_dir": str(db_path.parent), "db_path": str(db_path)}


def require_state(task: dict, expected: State) -> None:
    if task["state"] != expected:
        raise InvalidStateTransitionError(f"Expected {expected}, found {task['state']}")


def task_result(task: dict, **fields) -> dict:
    return {"ok": True, "task_id": task["task_id"], "state": task["state"], **fields}


@contextmanager
def operation_lock(runtime: Path, name: str):
    # Keep the inode stable across invocations. Closing the handle releases
    # the OS lock even if a command crashes.
    locks = runtime / "locks"
    db.private_dir(locks)
    path = locks / name
    if path.is_symlink():
        raise ValueError(f"Invalid operation lock: {path}")
    with path.open("ab") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError(f"Another command is operating on {name}") from exc
        yield


@contextmanager
def task_update(conn, task: dict):
    with db.write_transaction(conn):
        if db.get_task(conn, task["task_id"]) != task:
            raise ValueError(f"Task changed during command: {task['task_id']}")
        yield


def preflight(conn, repo: Path, task: dict) -> dict:
    require_state(task, State.PENDING)
    base_sha = None
    try:
        if get_model_family(task["worker_model"]) == get_model_family(task["verifier_model"]):
            raise ValueError("SAME_MODEL_FAMILY")
        base_sha = git_ops.get_head_sha(repo)
        path, branch = git_ops.create_worktree(repo, task["task_id"], base_sha)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        feedback = error_message(exc)
        with task_update(conn, task):
            task = db.transition_state(
                conn, task["task_id"], State.ABORTED, base_sha=base_sha,
                escalation_reason="SAME_MODEL_FAMILY" if feedback == "SAME_MODEL_FAMILY" else "PREFLIGHT_FAILED",
                last_feedback=feedback,
            )
        return task_result(task, ok=False, error=feedback, worktree_path=None, branch_name=None, base_sha=base_sha)
    try:
        with task_update(conn, task):
            task = db.transition_state(
                conn, task["task_id"], State.DISPATCHED,
                worktree_path=str(path), branch_name=branch, base_sha=base_sha,
            )
    except Exception:
        git_ops.remove_worktree(repo, str(path), branch)
        raise
    return task_result(task, worktree_path=str(path), branch_name=branch, base_sha=base_sha)


def worktree_path(repo: Path, task: dict) -> Path:
    path = repo / ".babbage" / "worktrees" / task["task_id"]
    if str(path) != task["worktree_path"] or path.resolve() != path:
        raise ValueError(f"Invalid worktree path: {path}")
    return path


def require_worktree(repo: Path, task: dict) -> Path:
    path = worktree_path(repo, task)
    if Path(git_ops.git(path, "rev-parse", "--show-toplevel").removesuffix("\n")) != path:
        raise ValueError(f"Git worktree is missing: {path}")
    return path


def read_handoff(path: Path, model, task_id: str):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or invalid handoff file: {path}")
    output = model.model_validate(json.loads(path.read_text(encoding="utf-8")))
    if output.task_id != task_id:
        raise ValueError(f"Handoff task_id {output.task_id!r} does not match {task_id!r}")
    return output


def require_clean(path: Path) -> None:
    clean, status = git_ops.is_working_tree_clean(path)
    if not clean:
        raise ValueError(f"Working tree is not clean: {path}\n{status.strip()}")


def review_card(conn, repo: Path, task: dict, ticket: TicketSpec) -> Path:
    head = task["head_sha"]
    report = db.get_latest_artifact(conn, ticket.task_id, "VERIFIER_REPORT")
    if not head or not report or not head.startswith(report["reviewed_sha"].lower()):
        report = None
    # For worker escalation, show the attempted commits even without a validated SHA.
    diff_head = head or git_ops.branch_head(repo, task["branch_name"])
    diff = ""
    files = None
    if diff_head and task["base_sha"]:
        diff = git_ops.get_diff_text(repo, task["base_sha"], diff_head)
        files = {"changed_files": git_ops.get_changed_files(repo, task["base_sha"], diff_head)}
    return render.render_html_card(repo, task, ticket, files, report, diff)


def next_action(conn, repo: Path, task: dict, ticket: TicketSpec) -> dict:
    state = task["state"]
    payload = {}
    if state == State.PENDING:
        action = "RUN_PREFLIGHT"
    elif state == State.DISPATCHED:
        action = "LAUNCH_WORKER_THREAD"
        prompt = render.render_worker_prompt(repo, task, ticket)
        payload = thread_payload(task, "worker", prompt, repo)
    elif state in (State.IMPLEMENTED, State.VERIFYING):
        action = "LAUNCH_VERIFIER_THREAD"
        worker = db.get_latest_artifact(conn, ticket.task_id, "WORKER_OUTPUT")
        if not worker:
            raise ValueError("Missing validated Worker output")
        diff = git_ops.get_diff_text(repo, task["base_sha"], task["head_sha"])
        prompt = render.render_verifier_prompt(repo, task, ticket, worker, diff)
        payload = thread_payload(task, "verifier", prompt, repo)
        if state == State.IMPLEMENTED:
            with task_update(conn, task):
                task = db.transition_state(conn, ticket.task_id, State.VERIFYING)
    elif state == State.AWAITING_HUMAN:
        action = "AWAIT_HUMAN_APPROVAL"
        path = render.report_path(repo, ticket.task_id)
        if not path.is_file() or path.is_symlink():
            review_card(conn, repo, task, ticket)
        payload = {
            "report_path": str(path), "head_sha": task["head_sha"],
            "approve_cmd": render.approve_command(task),
        }
    else:
        action = "STOP"
    return task_result(task, action=action, payload=payload)


def thread_payload(task: dict, role: str, prompt: Path, repo: Path) -> dict:
    return {
        "model": task[f"{role}_model"],
        "worktree_path": str(require_worktree(repo, task)),
        "prompt_path": str(prompt),
        "expected_output_path": str(render.inbox_path(repo, task["task_id"], role)),
    }


def run_test_command(command: str, path: Path, timeout: float) -> None:
    with subprocess.Popen(
        command, shell=True, cwd=path, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, errors="replace", env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        start_new_session=os.name == "posix",
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            raise ValueError(f"Test command timed out after {timeout:g}s: {command}") from exc
    if process.returncode:
        feedback = (stderr + stdout)[-2000:]
        raise ValueError(feedback or f"Test command exited {process.returncode}: {command}")


def check_worker(repo: Path, task: dict, ticket: TicketSpec, handoff: Path) -> dict:
    output = read_handoff(handoff, WorkerOutput, ticket.task_id)
    path = require_worktree(repo, task)
    require_clean(path)
    actual_head = git_ops.get_head_sha(path)
    base_sha = task["base_sha"]
    if actual_head == base_sha or not actual_head.startswith(output.head_sha.lower()):
        raise ValueError("Worker must commit changes and report the current HEAD")
    if not git_ops.is_ancestor(path, base_sha, actual_head):
        raise ValueError("Worker HEAD does not descend from base_sha")
    changed_files = git_ops.get_changed_files(path, base_sha, actual_head)
    violations = git_ops.check_scope_guard(changed_files, ticket.allowed_paths)
    if violations:
        raise ValueError(f"Scope Guard rejected paths: {violations!r}")
    if ticket.test_commands:
        timeout = float(os.environ.get("BABBAGE_TEST_TIMEOUT_SECONDS", "300"))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("BABBAGE_TEST_TIMEOUT_SECONDS must be a positive finite number")
        for command in ticket.test_commands:
            run_test_command(command, path, timeout)
    require_clean(path)
    if git_ops.get_head_sha(path) != actual_head or git_ops.branch_head(repo, task["branch_name"]) != actual_head:
        raise ValueError("Worktree HEAD and task branch must match the validated commit")
    return {**output.model_dump(), "head_sha": actual_head, "changed_files": changed_files}


def gate_worker(conn, repo: Path, task: dict, ticket: TicketSpec) -> dict:
    require_state(task, State.DISPATCHED)
    handoff = render.inbox_path(repo, ticket.task_id, "worker")
    try:
        output = check_worker(repo, task, ticket, handoff)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        feedback = error_message(exc)
        with task_update(conn, task):
            db.save_artifact(conn, ticket.task_id, "GATE_ERROR", {"feedback": feedback})
            new_retry = task["retry_count"] + 1
            escalated = new_retry > task["max_retries"]
            fields = {"retry_count": new_retry, "last_feedback": feedback}
            extra = {}
            if escalated:
                task = db.transition_state(
                    conn, ticket.task_id, State.AWAITING_HUMAN, **fields,
                    escalation_reason="MAX_RETRIES_EXCEEDED",
                )
            else:
                task = db.update_task_fields(conn, ticket.task_id, **fields)
        if handoff.is_file() or handoff.is_symlink():
            handoff.unlink()
        if escalated:
            extra["report_path"] = str(review_card(conn, repo, task, ticket))
        return task_result(task, ok=False, error=feedback, passed=False, escalated=escalated, feedback=feedback, **extra)

    with task_update(conn, task):
        db.save_artifact(conn, ticket.task_id, "WORKER_OUTPUT", output)
        task = db.transition_state(conn, ticket.task_id, State.IMPLEMENTED, head_sha=output["head_sha"], last_feedback=None)
    handoff.unlink()
    return task_result(task, passed=True, escalated=False, feedback=None)


def gate_verifier(conn, repo: Path, task: dict, ticket: TicketSpec) -> dict:
    require_state(task, State.VERIFYING)
    handoff = render.inbox_path(repo, ticket.task_id, "verifier")
    try:
        path = require_worktree(repo, task)
        require_clean(path)
        if git_ops.get_head_sha(path) != task["head_sha"]:
            raise ValueError("Verifier changed worktree HEAD")
        if git_ops.branch_head(repo, task["branch_name"]) != task["head_sha"]:
            raise ValueError("Verifier changed task branch ref")
        report = read_handoff(handoff, VerifierReport, ticket.task_id)
        if not task["head_sha"].startswith(report.reviewed_sha.lower()):
            raise ValueError("Verifier reviewed_sha does not match validated HEAD")
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        return task_result(
            task, ok=False, error=error_message(exc), passed=False,
            decision=None, escalated=False, report_path=None,
        )

    approved = report.decision == "APPROVE"
    new_retry = task["retry_count"] + (not approved)
    escalated = not approved and new_retry > task["max_retries"]
    fields = {
        "retry_count": new_retry,
        "last_feedback": None if approved else json.dumps(report.issues, ensure_ascii=False),
    }
    path = None
    with task_update(conn, task):
        db.save_artifact(conn, ticket.task_id, "VERIFIER_REPORT", report.model_dump())
        if approved or escalated:
            task = db.transition_state(
                conn, ticket.task_id, State.AWAITING_HUMAN, **fields,
                escalation_reason="MAX_RETRIES_EXCEEDED" if escalated else None,
            )
        else:
            task = db.transition_state(conn, ticket.task_id, State.DISPATCHED, head_sha=None, **fields)
    handoff.unlink()
    if approved or escalated:
        path = str(review_card(conn, repo, task, ticket))
    result = task_result(task, passed=approved, decision=report.decision, escalated=escalated, report_path=path)
    if not approved:
        result.update(ok=False, error=fields["last_feedback"])
    return result


def approve(conn, repo: Path, task: dict, sha: str) -> dict:
    require_state(task, State.AWAITING_HUMAN)
    require_clean(repo)
    if not task["head_sha"] or sha != task["head_sha"]:
        raise ValueError("Approval SHA must exactly match the validated head_sha")
    path = worktree_path(repo, task)
    branch = task["branch_name"]
    branch_sha = git_ops.branch_head(repo, branch)
    if branch_sha is not None and branch_sha != sha:
        raise ValueError("Task branch has moved since validation")
    if path.exists():
        require_clean(require_worktree(repo, task))
        if git_ops.get_head_sha(path) != sha:
            raise ValueError("Worktree HEAD has moved since validation")

    # Permit a cleanup retry after Git already incorporated the reviewed commit.
    if git_ops.is_ancestor(repo, sha, git_ops.get_head_sha(repo)):
        merged_sha = git_ops.get_head_sha(repo)
    else:
        if branch_sha is None or not path.exists():
            raise ValueError("Validated worktree or branch is missing")
        merged_sha = git_ops.merge_branch(repo, sha)
    git_ops.remove_worktree(repo, str(path), branch)
    with task_update(conn, task):
        task = db.transition_state(conn, task["task_id"], State.MERGED)
    return task_result(task, merged_sha=merged_sha)


def abort(conn, repo: Path, task: dict) -> dict:
    if State.ABORTED not in ALLOWED_TRANSITIONS[task["state"]]:
        raise InvalidStateTransitionError(f"Cannot abort from {task['state']}")
    if task["worktree_path"]:
        path = worktree_path(repo, task)
        git_ops.remove_worktree(repo, str(path), task["branch_name"])
    with task_update(conn, task):
        return task_result(db.transition_state(conn, task["task_id"], State.ABORTED))


def run(args) -> dict:
    root = git_ops.git(args.repo.resolve(), "rev-parse", "--show-toplevel")
    repo = Path(root.removesuffix("\n")).resolve()
    db_path = prepare_paths(repo, initialize=args.command == "init")
    if args.command == "init":
        return init(repo, db_path)
    if not db_path.is_file():
        raise ValueError("Missing state database. Run init first.")

    with db.open_db(db_path) as conn:
        if args.command == "status":
            return {"ok": True, "task": db.get_task(conn, args.task_id)} if args.task_id else {
                "ok": True, "tasks": db.list_tasks(conn),
            }
        if args.command == "submit":
            ticket = TicketSpec.model_validate_json(args.ticket.read_bytes())
            with db.write_transaction(conn):
                db.insert_task(conn, ticket)
            return {"ok": True, "task_id": ticket.task_id, "state": State.PENDING}

        task = db.get_task(conn, args.task_id)
        # Serialize external effects on the same task without blocking other
        # tasks' database writes. Approvals also share the main checkout.
        with operation_lock(db_path.parent, f"task-{task['task_id']}"):
            task = db.get_task(conn, args.task_id)
            if args.command == "preflight":
                return preflight(conn, repo, task)
            if args.command == "approve":
                with operation_lock(db_path.parent, "approve"):
                    return approve(conn, repo, task, args.sha)
            if args.command == "abort":
                return abort(conn, repo, task)
            ticket = TicketSpec.model_validate_json(task["ticket_json"])
            action = {"next": next_action, "gate-worker": gate_worker, "gate-verifier": gate_verifier}[args.command]
            return action(conn, repo, task, ticket)


def main(argv=None) -> int:
    try:
        result = run(parse_args(argv))
    except Exception as exc:
        result = {"ok": False, "error": error_message(exc)}
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
