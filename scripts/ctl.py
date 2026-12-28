#!/usr/bin/env python3
"""Babbage's local state machine, Git gates, routing, batches, and forge controller."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from babbage_gate import db, forge, git_ops, render, routing
from babbage_gate.schemas import (
    ALLOWED_TRANSITIONS, InvalidStateTransitionError, State, TicketSpec, VerifierReport, WorkerOutput,
    get_model_family,
)


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)

    def print_help(self, file=None):
        print(json.dumps({"ok": True, "help": self.format_help()}), file=file)


def parse_args(argv):
    parser = JsonArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."))
    commands = parser.add_subparsers(dest="command", required=True)

    init_p = commands.add_parser("init")
    init_p.add_argument("--forge", choices=["github", "gitea"])
    init_p.add_argument("--api-base")
    init_p.add_argument("--repo-slug")
    init_p.add_argument("--token-env")
    init_p.add_argument("--required-ci", action="append", help="Exact CI context required for PR delivery; repeat for each context")

    submit_p = commands.add_parser("submit")
    submit_p.add_argument("--ticket", type=Path, required=True)
    submit_p.add_argument("--batch")
    submit_p.add_argument("--delivery", choices=["local", "pr"])
    submit_p.add_argument("--review-mode", type=str.lower, choices=["auto", "single", "dual", "lite"])
    submit_p.add_argument("--worker-target", metavar="INSTANCE/MODEL", help="Pin a configured Lite worker for this ticket")
    submit_p.add_argument("--auto-route", action="store_true")

    status_p = commands.add_parser("status")
    status_p.add_argument("task_id", nargs="?")
    status_p.add_argument("--batch")

    for name in ("preflight", "next", "gate-worker", "gate-verifier", "approve", "abort"):
        command = commands.add_parser(name)
        command.add_argument("task_id")
        if name == "gate-verifier":
            command.add_argument("--slot", type=int, choices=[1, 2])
        if name == "approve":
            command.add_argument("--sha", required=True)
            command.add_argument("--pr-number", type=int)
            command.add_argument("--merge-method", choices=["merge", "squash", "rebase"], default="merge")

    tower = commands.add_parser("gate-tower")
    tower.add_argument("task_id")
    tower.add_argument("--sha", required=True)
    tower.add_argument("--decision", choices=["accept", "reject"], required=True)
    tower.add_argument("--summary", required=True, help="Diff findings and test results, or actionable rejection")

    execution = commands.add_parser("execution")
    execution.add_argument("task_id")
    execution.add_argument("--role", required=True, choices=["worker", "verifier-1", "verifier-2"])
    execution.add_argument("--request-id", required=True)
    execution.add_argument("--thread-id", required=True)
    execution.add_argument("--instance-id")
    execution.add_argument("--outcome", choices=["LAUNCHED", "TIMEOUT"], default="LAUNCHED")

    # Batch orchestration
    batch_p = commands.add_parser("batch")
    batch_sub = batch_p.add_subparsers(dest="batch_cmd", required=True)
    bc = batch_sub.add_parser("create")
    bc.add_argument("batch_id")
    bc.add_argument("--max-concurrency", type=int, default=3)
    bc.add_argument("--pr-only", action="store_true")
    bc.add_argument("--base")
    batch_sub.add_parser("brake").add_argument("batch_id")
    batch_sub.add_parser("resume").add_argument("batch_id")
    batch_sub.add_parser("status").add_argument("batch_id", nargs="?")

    nb_p = commands.add_parser("next-batch")
    nb_p.add_argument("batch_id", nargs="?")
    nb_p.add_argument("--max-concurrency", type=int)

    # Routing & account pool cooldowns
    route_p = commands.add_parser("route")
    route_sub = route_p.add_subparsers(dest="route_cmd", required=True)
    rc_chk = route_sub.add_parser("check")
    rc_chk.add_argument("--config", type=Path)
    rc_imp = route_sub.add_parser("import-md")
    rc_imp.add_argument("--path", type=Path)
    rc_imp.add_argument("--out", type=Path)
    rc_res = route_sub.add_parser("resolve")
    rc_res.add_argument("--track", default="backend")
    rc_res.add_argument("--kind", default="CODE", choices=["CODE", "SWEEPER", "EXPLORE", "RUNNER"])
    rc_res.add_argument("--review-mode", type=str.lower, default="auto", choices=["auto", "single", "dual"])
    rc_res.add_argument("--config", type=Path)
    rc_cd = route_sub.add_parser("cooldown")
    rc_cd.add_argument("instance_id")
    rc_cd.add_argument("--model", required=True)
    rc_cd.add_argument("--source", required=True)
    rc_cd.add_argument("--reset-at")
    rc_clr = route_sub.add_parser("clear-cooldown")
    rc_clr.add_argument("instance_id")
    rc_clr.add_argument("--if-record", required=True)

    # Forge (GitHub / Gitea)
    forge_p = commands.add_parser("forge")
    forge_sub = forge_p.add_subparsers(dest="forge_cmd", required=True)
    fd = forge_sub.add_parser("detect")
    fd.add_argument("--forge", choices=["github", "gitea"])
    fri = forge_sub.add_parser("read-issue")
    fri.add_argument("number", type=int)
    fri.add_argument("--forge", choices=["github", "gitea"])
    fci = forge_sub.add_parser("create-issue")
    fci.add_argument("--title", required=True)
    fci.add_argument("--body", required=True)
    fci.add_argument("--label", action="append", default=[])
    fci.add_argument("--forge", choices=["github", "gitea"])
    fcpr = forge_sub.add_parser("create-pr")
    fcpr.add_argument("task_id")
    fcpr.add_argument("--base")
    fcpr.add_argument("--no-push", action="store_true")
    fcpr.add_argument("--forge", choices=["github", "gitea"])
    fprs = forge_sub.add_parser("pr-status")
    fprs.add_argument("number", type=int)
    fprs.add_argument("--forge", choices=["github", "gitea"])
    fcs = forge_sub.add_parser("commit-status")
    fcs.add_argument("sha")
    fcs.add_argument("--forge", choices=["github", "gitea"])

    # Structured retro
    retro_p = commands.add_parser("retro")
    retro_p.add_argument("--since")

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


def init(repo: Path, db_path: Path, args) -> dict:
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
    forge_cfg = {
        k: v for k, v in (
            ("forge", getattr(args, "forge", None)),
            ("api_base", getattr(args, "api_base", None)),
            ("repo_slug", getattr(args, "repo_slug", None)),
            ("token_env", getattr(args, "token_env", None)),
            ("required_ci", args.required_ci),
        ) if v
    }
    if forge_cfg:
        cfg_path = db_path.parent / "config.json"
        if cfg_path.is_symlink():
            raise ValueError(f"Cannot update symlink: {cfg_path}")
        forge_cfg = {**forge._load_repo_forge_config(repo), **forge_cfg}
        cfg_path.write_text(json.dumps(forge_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"ok": True, "babbage_dir": str(db_path.parent), "db_path": str(db_path)}


def require_state(task: dict, expected: State) -> None:
    if task["state"] != expected:
        raise InvalidStateTransitionError(f"Expected {expected}, found {task['state']}")


def task_result(task: dict, **fields) -> dict:
    return {"ok": True, "task_id": task["task_id"], "state": task["state"], **fields}


@contextmanager
def operation_lock(runtime: Path, name: str):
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


def batch_lock_name(batch_id: str) -> str:
    return f"batch-{hashlib.sha256(batch_id.encode()).hexdigest()}"


@contextmanager
def batch_delivery(conn, repo: Path, task: dict):
    batch_id = task["batch_id"]
    if batch_id:
        with operation_lock(repo / ".babbage", batch_lock_name(batch_id)):
            check_batch_policy(conn, task)
            yield
    else:
        yield


@contextmanager
def task_update(conn, task: dict):
    with db.write_transaction(conn):
        if db.get_task(conn, task["task_id"]) != task:
            raise ValueError(f"Task changed during command: {task['task_id']}")
        yield


def _load_overrides() -> dict[str, str]:
    try:
        cfg = routing.load_routing_config()
    except Exception:
        return {}
    return routing.family_overrides(cfg)


def _task_verifiers(task: dict, ticket: TicketSpec) -> list[str]:
    raw = task.get("verifier_models_json")
    if raw:
        parsed = json.loads(raw)
        if isinstance(parsed, list) and parsed:
            return [str(m) for m in parsed]
    return ticket.effective_verifiers()


def _task_review_mode(task: dict, ticket: TicketSpec) -> str:
    mode = task.get("review_mode")
    if mode in {"single", "dual", "lite"}:
        return mode
    return ticket.effective_review_mode()


ACTIVE_STATES = (State.DISPATCHED, State.IMPLEMENTED, State.VERIFYING)


def tickets_conflict(left: TicketSpec, right: TicketSpec) -> bool:
    if left.task_kind in {"EXPLORE", "RUNNER"} or right.task_kind in {"EXPLORE", "RUNNER"}:
        return True
    return git_ops.paths_overlap(left.allowed_paths, right.allowed_paths)


def check_batch_policy(conn, task: dict, *, admission: bool = False) -> None:
    batch = db.get_batch(conn, task["batch_id"]) if task["batch_id"] else None
    if batch and batch["state"] == "BRAKED":
        raise ValueError("Batch is braked")
    if batch and batch["pr_only"] and task["delivery_mode"] != "pr":
        raise ValueError("Batch requires PR delivery")
    if not admission:
        return
    for dep in db.get_task_deps(conn, task["task_id"]):
        row = conn.execute("SELECT state, cleanup_pending FROM tasks WHERE task_id = ?", (dep,)).fetchone()
        if row is None or row["state"] not in (State.MERGED, State.COMPLETED) or row["cleanup_pending"]:
            raise ValueError(f"Dependency is incomplete: {dep}")
    active = [dict(row) for row in conn.execute(
        "SELECT * FROM tasks WHERE state IN (?, ?, ?) OR cleanup_pending = 1", ACTIVE_STATES,
    )]
    if sum(other["batch_id"] == task["batch_id"] for other in active) >= (batch["max_concurrency"] if batch else 3):
        raise ValueError("Concurrency limit reached")
    ticket = TicketSpec.model_validate_json(task["ticket_json"])
    for other in active:
        other_ticket = TicketSpec.model_validate_json(other["ticket_json"])
        if tickets_conflict(ticket, other_ticket):
            raise ValueError(f"Exclusive execution or paths overlap active task {other['task_id']}")


def preflight(conn, repo: Path, task: dict) -> dict:
    require_state(task, State.PENDING)
    check_batch_policy(conn, task, admission=True)
    ticket = TicketSpec.model_validate_json(task["ticket_json"])
    overrides = _load_overrides()
    base_sha = None
    try:
        if ticket.task_kind in {"CODE", "SWEEPER"}:
            if not task["worker_model"]:
                raise ValueError("Missing worker_model (provide in ticket or use --auto-route)")
            verifiers = _task_verifiers(task, ticket)
            review_mode = _task_review_mode(task, ticket)
            needed = {"lite": 0, "single": 1, "dual": 2}[review_mode]
            if len(verifiers) < needed:
                raise ValueError(f"review_mode={review_mode} requires {needed} verifier model(s), found {len(verifiers)}")
            families = [get_model_family(task["worker_model"], overrides)]
            for v_model in verifiers[:needed]:
                v_fam = get_model_family(v_model, overrides)
                if v_fam in families:
                    raise ValueError("SAME_MODEL_FAMILY")
                families.append(v_fam)
        base_sha = git_ops.get_head_sha(repo)
        path, branch = git_ops.create_worktree(repo, task["task_id"], base_sha)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        feedback = error_message(exc)
        with task_update(conn, task):
            check_batch_policy(conn, task, admission=True)
            task = db.transition_state(
                conn, task["task_id"], State.ABORTED, base_sha=base_sha,
                escalation_reason="SAME_MODEL_FAMILY" if feedback == "SAME_MODEL_FAMILY" else "PREFLIGHT_FAILED",
                last_feedback=feedback,
            )
            db.record_run(conn, task["task_id"], "preflight", task["worker_model"] or "-", "ABORTED", detail=feedback)
        return task_result(task, ok=False, error=feedback, worktree_path=None, branch_name=None, base_sha=base_sha)
    try:
        with task_update(conn, task):
            check_batch_policy(conn, task, admission=True)
            task = db.transition_state(
                conn, task["task_id"], State.DISPATCHED,
                worktree_path=str(path), branch_name=branch, base_sha=base_sha,
            )
            db.record_run(conn, task["task_id"], "preflight", task["worker_model"] or "-", "DISPATCHED")
    except Exception:
        git_ops.remove_read_only_worktree(repo, path, branch, base_sha)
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


def require_clean(path: Path, *, include_ignored: bool = False) -> None:
    clean, status = git_ops.is_working_tree_clean(path, include_ignored=include_ignored)
    if not clean:
        raise ValueError(f"Working tree is not clean: {path}\n{status.strip()}")


def review_card(conn, repo: Path, task: dict, ticket: TicketSpec) -> Path:
    head = task["head_sha"]
    report = db.get_latest_artifact(conn, ticket.task_id, "VERIFIER_REPORT")
    reviews_list: list[dict] = []
    if head:
        by_slot = db.get_reviews_for_sha(conn, ticket.task_id, head)
        reviews_list = [by_slot[k] for k in sorted(by_slot)]
    if not head or not report or not head.startswith(report["reviewed_sha"].lower()):
        report = None
    diff_head = head or (git_ops.branch_head(repo, task["branch_name"]) if task.get("branch_name") else None)
    diff = ""
    files = None
    if diff_head and task["base_sha"]:
        diff = git_ops.get_diff_text(repo, task["base_sha"], diff_head)
        files = {"changed_files": git_ops.get_changed_files(repo, task["base_sha"], diff_head)}
    compare_png = repo / ".babbage" / "reports" / f"{ticket.task_id}_compare.png"
    return render.render_html_card(
        repo, task, ticket, files, report, diff,
        reviews=reviews_list or None,
        visual_compare_path=compare_png if compare_png.is_file() else None,
        family_overrides=_load_overrides(),
    )


def execution_request_id(repo: Path, task: dict, role: str) -> str:
    fields = [str(repo), task["task_id"], role, task["retry_count"], task["head_sha"]]
    return "babbage-" + hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def record_execution(conn, repo: Path, task: dict, args) -> dict:
    expected_state = State.DISPATCHED if args.role == "worker" else State.VERIFYING
    require_state(task, expected_state)
    if args.request_id != execution_request_id(repo, task, args.role):
        raise ValueError("Execution request does not match the current task attempt")
    route = json.loads(task.get("route_json") or "{}")
    if args.role == "worker":
        entry = route.get("worker", {})
        model = task["worker_model"]
    else:
        slot = int(args.role[-1])
        ticket = TicketSpec.model_validate_json(task["ticket_json"])
        verifiers = _task_verifiers(task, ticket)
        if slot > len(verifiers) or (slot == 2 and _task_review_mode(task, ticket) != "dual"):
            raise ValueError("Verifier slot is not configured")
        routes = route.get("verifiers", [])
        entry = routes[slot - 1] if len(routes) >= slot else {}
        model = verifiers[slot - 1]
    if entry and args.instance_id != entry["instance_id"]:
        raise ValueError("T3 instance does not match the recorded route")
    detail = json.dumps({"request_id": args.request_id, "thread_id": args.thread_id})
    with task_update(conn, task):
        existing = conn.execute(
            "SELECT detail FROM runs WHERE task_id = ? AND role = ? AND outcome = 'LAUNCHED'",
            (task["task_id"], args.role),
        )
        launches = [json.loads(row["detail"]) for row in existing if row["detail"]]
        if task["review_mode"] == "lite":
            if not args.thread_id.strip() or any(
                item["thread_id"] == args.thread_id and item["request_id"] != args.request_id for item in launches
            ):
                raise ValueError("Lite requires a fresh worker thread for each attempt")
        matching = [item for item in launches if item["request_id"] == args.request_id]
        if matching and matching[0]["thread_id"] != args.thread_id:
            raise ValueError("A different thread is already registered for this attempt")
        if args.outcome == "TIMEOUT":
            if not matching:
                raise ValueError("Record the launched thread before its timeout")
            task = db.transition_state(
                conn, task["task_id"], State.AWAITING_HUMAN, escalation_reason="THREAD_TIMEOUT",
            )
        if not matching or args.outcome == "TIMEOUT":
            db.record_run(conn, task["task_id"], args.role, model, args.outcome, detail=detail, instance_id=args.instance_id)
    return task_result(task, thread_id=args.thread_id, outcome=args.outcome)


def thread_payload(task: dict, role: str, prompt: Path, repo: Path, *, model_override: str | None = None, slot: int | None = None) -> dict:
    request_role = f"verifier-{slot or 1}" if role == "verifier" else role
    route = json.loads(task.get("route_json") or "{}")
    routes = route.get("verifiers", [])
    entry = route.get("worker") if role == "worker" else (routes[(slot or 1) - 1] if len(routes) >= (slot or 1) else None)
    model = model_override or task[f"{role}_model"]
    model_selection = routing.t3_target(entry, worker_effort=route["worker"]["effort"]) if entry else None
    data = {
        "model": model,
        "model_selection": model_selection,
        "client_request_id": execution_request_id(repo, task, request_role),
        "timeout_seconds": 1800,
        "worktree_path": str(require_worktree(repo, task)),
        "prompt_path": str(prompt),
        "expected_output_path": str(render.inbox_path(repo, task["task_id"], role, slot=slot)),
    }
    if slot is not None:
        data["slot"] = slot
    return data


def next_action(conn, repo: Path, task: dict, ticket: TicketSpec) -> dict:
    state = task["state"]
    payload: dict[str, Any] = {}
    if state == State.PENDING:
        action = "RUN_PREFLIGHT"
    elif state == State.DISPATCHED:
        check_batch_policy(conn, task)
        action = "LAUNCH_WORKER_THREAD"
        prompt = render.render_worker_prompt(repo, task, ticket)
        payload = thread_payload(task, "worker", prompt, repo)
    elif state in (State.IMPLEMENTED, State.VERIFYING):
        check_batch_policy(conn, task)
        worker = db.get_latest_artifact(conn, ticket.task_id, "WORKER_OUTPUT")
        if not worker:
            raise ValueError("Missing validated Worker output")
        diff = git_ops.get_diff_text(repo, task["base_sha"], task["head_sha"])
        review_mode = _task_review_mode(task, ticket)
        verifiers = _task_verifiers(task, ticket)
        if review_mode == "lite":
            action = "REVIEW_BY_TOWER"
            payload = {
                "worktree_path": str(require_worktree(repo, task)), "base_sha": task["base_sha"],
                "head_sha": task["head_sha"], "diff": diff, "worker_output": worker,
                "test_commands": ticket.test_commands, "description": ticket.description,
                "allowed_paths": ticket.allowed_paths, "exclusions": ticket.exclusions,
            }
            compare_png = repo / ".babbage" / "reports" / f"{ticket.task_id}_compare.png"
            if compare_png.is_file():
                payload["compare_path"] = str(compare_png)
        elif review_mode == "dual":
            action = "LAUNCH_VERIFIER_THREADS"
            approved_slots = {
                slot for slot, rev in db.get_reviews_for_sha(conn, ticket.task_id, task["head_sha"]).items()
                if rev["decision"] == "APPROVE"
            }
            launch_list = []
            for idx, model_name in enumerate(verifiers[:2], start=1):
                if idx in approved_slots:
                    continue
                prompt = render.render_verifier_prompt(repo, task, ticket, worker, diff, slot=idx)
                launch_list.append(thread_payload(task, "verifier", prompt, repo, model_override=model_name, slot=idx))
            payload = {"review_mode": "dual", "verifiers": launch_list}
        else:
            action = "LAUNCH_VERIFIER_THREAD"
            prompt = render.render_verifier_prompt(repo, task, ticket, worker, diff)
            payload = thread_payload(task, "verifier", prompt, repo, model_override=verifiers[0] if verifiers else task["verifier_model"])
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
            "approve_cmd": render.approve_command(repo, task),
            "delivery_mode": task.get("delivery_mode", ticket.delivery_mode),
        }
        if task.get("pr_url"):
            payload["pr_url"] = task["pr_url"]
    elif state == State.COMPLETED and task["cleanup_pending"]:
        action = "RETRY_WORKER_CLEANUP"
    else:
        action = "STOP"
    return task_result(task, action=action, payload=payload)


def run_test_command(command: str, path: Path, timeout: float, *, pytest_cache: str | None = None) -> None:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    if pytest_cache:
        override = shlex.quote(f"cache_dir={pytest_cache}")
        env["PYTEST_ADDOPTS"] = f'{env.get("PYTEST_ADDOPTS", "")} -o {override}'
    with subprocess.Popen(
        command, shell=True, cwd=path, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, errors="replace", env=env,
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


def _stitch_visual(repo: Path, task_id: str, before_str: str, after_str: str) -> Path:
    before, after = Path(before_str), Path(after_str)
    if not before.is_file() or not after.is_file():
        raise ValueError(f"Visual screenshots not found: before={before_str!r}, after={after_str!r}")
    stitch_script = Path(__file__).resolve().parents[1] / "babbage" / "scripts" / "stitch-compare.py"
    if not stitch_script.is_file():
        stitch_script = Path(__file__).resolve().parents[2] / "babbage" / "scripts" / "stitch-compare.py"
    out_png = repo / ".babbage" / "reports" / f"{task_id}_compare.png"
    if stitch_script.is_file():
        proc = subprocess.run(
            [sys.executable, str(stitch_script), str(before), str(after), str(out_png)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise ValueError(f"Visual stitch failed: {(proc.stderr or proc.stdout).strip()}")
    return out_png


def verify_tests_and_head(ticket: TicketSpec, path: Path, repo: Path, task: dict, actual_head: str) -> None:
    read_only = ticket.task_kind in {"EXPLORE", "RUNNER"}
    if ticket.test_commands:
        timeout = float(os.environ.get("BABBAGE_TEST_TIMEOUT_SECONDS", "300"))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("BABBAGE_TEST_TIMEOUT_SECONDS must be a positive finite number")
        cache = TemporaryDirectory(dir=repo / ".babbage", prefix="pytest-") if read_only else nullcontext()
        with cache as pytest_cache:
            for command in ticket.test_commands:
                run_test_command(command, path, timeout, pytest_cache=pytest_cache)
    require_clean(path, include_ignored=read_only)
    if git_ops.get_head_sha(path) != actual_head or git_ops.branch_head(repo, task["branch_name"]) != actual_head:
        raise ValueError("Worktree HEAD and task branch must match the validated commit")


def check_worker(repo: Path, task: dict, ticket: TicketSpec, handoff: Path) -> dict:
    output = read_handoff(handoff, WorkerOutput, ticket.task_id)
    path = require_worktree(repo, task)
    read_only = ticket.task_kind in {"EXPLORE", "RUNNER"}
    require_clean(path, include_ignored=read_only)
    actual_head = git_ops.get_head_sha(path)
    base_sha = task["base_sha"]

    if ticket.task_kind in {"EXPLORE", "RUNNER"}:
        if actual_head != base_sha:
            raise ValueError(f"{ticket.task_kind} task must not commit repository changes")
        if not base_sha.startswith(output.head_sha.lower()) or output.changed_files:
            raise ValueError(f"{ticket.task_kind} must report the base SHA and no file changes")
        verify_tests_and_head(ticket, path, repo, task, actual_head)
        return {**output.model_dump(), "head_sha": base_sha, "changed_files": []}

    if actual_head == base_sha or not actual_head.startswith(output.head_sha.lower()):
        raise ValueError("Worker must commit changes and report the current HEAD")
    if ticket.review_mode == "lite" and task["head_sha"] and (
        git_ops.git(path, "rev-parse", f"{actual_head}^{{tree}}")
        == git_ops.git(path, "rev-parse", f"{task['head_sha']}^{{tree}}")
    ):
        raise ValueError("Lite rework must produce a new commit that changes files")
    if not git_ops.is_ancestor(path, base_sha, actual_head):
        raise ValueError("Worker HEAD does not descend from base_sha")
    changed_files = git_ops.get_changed_files(path, base_sha, actual_head)
    violations = git_ops.check_scope_guard(changed_files, ticket.allowed_paths, ticket.exclusions)
    if violations:
        raise ValueError(f"Scope Guard rejected paths: {violations!r}")
    if ticket.task_kind == "SWEEPER" and not git_ops.is_deletion_only(path, base_sha, actual_head):
        raise ValueError("SWEEPER requires deletion-only changes (+0 added lines)")
    if ticket.pr_budget_check:
        ok_budget, budget_out = git_ops.check_pr_budget(repo, base_sha, actual_head)
        if not ok_budget:
            raise ValueError(f"PR budget gate failed: {budget_out}")
    if ticket.outbound_check:
        forge.check_outbound_diff(repo, base_sha, actual_head)
    if ticket.visual_evidence:
        if not output.before_screenshot or not output.after_screenshot:
            raise ValueError("Visual task requires before_screenshot and after_screenshot paths in WorkerOutput")
        _stitch_visual(repo, ticket.task_id, output.before_screenshot, output.after_screenshot)
    verify_tests_and_head(ticket, path, repo, task, actual_head)
    return {**output.model_dump(), "head_sha": actual_head, "changed_files": changed_files}


def _latest_launched_thread_id(conn, repo: Path, task: dict, role: str) -> str | None:
    expected_request_id = execution_request_id(repo, task, role)
    rows = conn.execute(
        "SELECT detail FROM runs WHERE task_id = ? AND role = ? AND outcome = 'LAUNCHED' ORDER BY id DESC",
        (task["task_id"], role),
    ).fetchall()
    for row in rows:
        if not row["detail"]:
            continue
        try:
            detail = json.loads(row["detail"])
        except (TypeError, ValueError):
            continue
        if not isinstance(detail, dict) or detail.get("request_id") != expected_request_id:
            continue
        thread_id = detail.get("thread_id")
        if isinstance(thread_id, str) and thread_id:
            return thread_id
    return None


def finish_read_only_worker(conn, repo: Path, task: dict, stage: str) -> dict:
    report = db.get_latest_artifact(conn, task["task_id"], stage)
    if task["cleanup_pending"]:
        path = worktree_path(repo, task)
        git_ops.remove_read_only_worktree(repo, path, task["branch_name"], task["base_sha"])
        with task_update(conn, task):
            task = db.update_task_fields(conn, task["task_id"], worktree_path=None, branch_name=None, cleanup_pending=0)
    return task_result(
        task, passed=True, report=report,
        launched_thread_id=_latest_launched_thread_id(conn, repo, task, "worker"),
    )


def gate_worker(conn, repo: Path, task: dict, ticket: TicketSpec) -> dict:
    read_only = ticket.task_kind in {"EXPLORE", "RUNNER"}
    stage = "EXPLORE_REPORT" if ticket.task_kind == "EXPLORE" else "RUNNER_REPORT"
    if read_only and task["state"] == State.COMPLETED:
        return finish_read_only_worker(conn, repo, task, stage)
    require_state(task, State.DISPATCHED)
    worker_thread_id = _latest_launched_thread_id(conn, repo, task, "worker")
    if ticket.review_mode == "lite" and not worker_thread_id:
        raise ValueError("Register the Lite worker execution before gate-worker")
    handoff = render.inbox_path(repo, ticket.task_id, "worker")
    try:
        output = check_worker(repo, task, ticket, handoff)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        feedback = error_message(exc)
        with task_update(conn, task):
            db.save_artifact(conn, ticket.task_id, "GATE_ERROR", {"feedback": feedback})
            db.record_run(conn, ticket.task_id, "worker", task["worker_model"], "GATE_ERROR", detail=feedback[:500])
            new_retry = task["retry_count"] + 1
            escalated = new_retry > task["max_retries"]
            fields = {"retry_count": new_retry, "last_feedback": feedback}
            extra: dict[str, Any] = {}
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
        return task_result(
            task, ok=False, error=feedback, passed=False, escalated=escalated, feedback=feedback,
            launched_thread_id=worker_thread_id, **extra,
        )

    if read_only:
        with task_update(conn, task):
            db.save_artifact(conn, ticket.task_id, stage, output)
            db.record_run(conn, ticket.task_id, ticket.task_kind.lower(), task["worker_model"], "COMPLETED")
            task = db.transition_state(conn, ticket.task_id, State.COMPLETED, last_feedback=None, cleanup_pending=1)
        handoff.unlink(missing_ok=True)
        return finish_read_only_worker(conn, repo, task, stage)

    with task_update(conn, task):
        db.save_artifact(conn, ticket.task_id, "WORKER_OUTPUT", output)
        db.record_run(conn, ticket.task_id, "worker", task["worker_model"], "PASSED", detail=output["head_sha"])
        task = db.transition_state(conn, ticket.task_id, State.IMPLEMENTED, head_sha=output["head_sha"], last_feedback=None)
    handoff.unlink()
    return task_result(task, passed=True, escalated=False, feedback=None, launched_thread_id=worker_thread_id)


def gate_tower(conn, repo: Path, task: dict, ticket: TicketSpec, args) -> dict:
    require_state(task, State.VERIFYING)
    if task["review_mode"] != "lite" or ticket.review_mode != "lite" or task["delivery_mode"] != "local":
        raise ValueError("Tower review requires a local Lite ticket")
    check_batch_policy(conn, task)
    if args.sha != task["head_sha"] or not args.summary.strip():
        raise ValueError("Tower review requires the exact validated head_sha and a summary")
    path = require_worktree(repo, task)
    accepted = args.decision == "accept"
    # A rejection must stay possible when review or test runs left the worktree dirty.
    if accepted:
        if not any(command.strip() for command in ticket.test_commands):
            raise ValueError("Lite acceptance requires test_commands")
        require_clean(path)
        if (git_ops.current_branch(path) != task["branch_name"] or git_ops.get_head_sha(path) != args.sha
                or git_ops.branch_head(repo, task["branch_name"]) != args.sha):
            raise ValueError("Worktree HEAD or branch moved after gate-worker")
        verify_tests_and_head(ticket, path, repo, task, args.sha)
    retries = task["retry_count"] + (not accepted)
    escalated = retries > task["max_retries"]
    review = {"head_sha": args.sha, "decision": args.decision, "summary": args.summary}
    with task_update(conn, task):
        db.save_artifact(conn, ticket.task_id, "REVIEW_BY_TOWER", review)
        db.record_run(
            conn, ticket.task_id, "tower", "tower", "APPROVE" if accepted else "REJECT", detail=json.dumps(review),
        )
        task = db.transition_state(
            conn, ticket.task_id, State.AWAITING_HUMAN if accepted or escalated else State.DISPATCHED,
            retry_count=retries, last_feedback=args.summary,
            escalation_reason="MAX_RETRIES_EXCEEDED" if escalated else None,
        )
    if task["state"] == State.AWAITING_HUMAN:
        review_card(conn, repo, task, ticket)
    return task_result(task, decision=args.decision, escalated=escalated, head_sha=args.sha)


def gate_verifier(conn, repo: Path, task: dict, ticket: TicketSpec, *, slot: int | None = None) -> dict:
    require_state(task, State.VERIFYING)
    review_mode = _task_review_mode(task, ticket)
    verifiers = _task_verifiers(task, ticket)
    if review_mode == "lite":
        raise ValueError("Use gate-tower for Lite")
    effective_slot = slot if slot is not None else 1
    if review_mode == "dual":
        handoff = render.inbox_path(repo, ticket.task_id, "verifier", slot=effective_slot)
        if not handoff.exists() and slot is None:
            handoff = render.inbox_path(repo, ticket.task_id, "verifier")
    else:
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
        if review_mode == "dual" and slot is not None and report.slot != slot:
            raise ValueError(f"Verifier report slot {report.slot} does not match expected slot {slot}")
        report_slot = report.slot if review_mode == "dual" else 1
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        return task_result(
            task, ok=False, error=error_message(exc), passed=False,
            decision=None, escalated=False, report_path=None,
            launched_thread_id=_latest_launched_thread_id(conn, repo, task, f"verifier-{effective_slot}"),
        )

    verifier_thread_id = _latest_launched_thread_id(conn, repo, task, f"verifier-{report_slot}")
    v_model = verifiers[report_slot - 1] if len(verifiers) >= report_slot else task["verifier_model"]
    approved = report.decision == "APPROVE"
    new_retry = task["retry_count"] + (not approved)
    escalated = not approved and new_retry > task["max_retries"]
    fields = {
        "retry_count": new_retry,
        "last_feedback": None if approved else json.dumps(report.issues, ensure_ascii=False),
    }
    report_html = None
    pending_slots: list[int] = []
    with task_update(conn, task):
        db.save_artifact(conn, ticket.task_id, "VERIFIER_REPORT", report.model_dump())
        db.record_review(
            conn, ticket.task_id, task["head_sha"], report_slot, v_model,
            report.decision, report.summary, report.issues,
        )
        db.record_run(conn, ticket.task_id, f"verifier-{report_slot}", v_model, report.decision)
        if not approved:
            if escalated:
                task = db.transition_state(
                    conn, ticket.task_id, State.AWAITING_HUMAN, **fields,
                    escalation_reason="MAX_RETRIES_EXCEEDED",
                )
            else:
                task = db.transition_state(conn, ticket.task_id, State.DISPATCHED, head_sha=None, **fields)
        elif review_mode == "dual":
            reviews_by_slot = db.get_reviews_for_sha(conn, ticket.task_id, task["head_sha"])
            approved_slots = {s for s, r in reviews_by_slot.items() if r["decision"] == "APPROVE"}
            pending_slots = [s for s in (1, 2) if s not in approved_slots]
            if not pending_slots:
                task = db.transition_state(
                    conn, ticket.task_id, State.AWAITING_HUMAN, **fields, escalation_reason=None,
                )
        else:
            task = db.transition_state(
                conn, ticket.task_id, State.AWAITING_HUMAN, **fields, escalation_reason=None,
            )

    handoff.unlink()
    if task["state"] == State.AWAITING_HUMAN:
        report_html = str(review_card(conn, repo, task, ticket))
    result = task_result(
        task, passed=approved, decision=report.decision, escalated=escalated,
        report_path=report_html, slot=report_slot,
        launched_thread_id=verifier_thread_id,
    )
    if review_mode == "dual":
        result["pending_slots"] = pending_slots
    if not approved:
        result.update(ok=False, error=fields["last_feedback"])
    return result


def require_approvals(conn, task: dict, ticket: TicketSpec) -> None:
    if task["escalation_reason"]:
        raise ValueError("Escalated tasks require resolution before approval")
    if task["review_mode"] == "lite" or ticket.review_mode == "lite":
        review = db.get_latest_artifact(conn, ticket.task_id, "REVIEW_BY_TOWER")
        if (task["review_mode"] != "lite" or ticket.review_mode != "lite" or task["delivery_mode"] != "local"
                or not review or review["decision"] != "accept" or review["head_sha"] != task["head_sha"]):
            raise ValueError("Missing local Tower acceptance for current SHA")
        return
    needed = 2 if _task_review_mode(task, ticket) == "dual" else 1
    expected = _task_verifiers(task, ticket)[:needed]
    reviews = db.get_reviews_for_sha(conn, task["task_id"], task["head_sha"])
    # Old single-review databases stored validated reports before the reviews table existed.
    if not reviews and needed == 1 and not task["verifier_models_json"].strip("[]"):
        report = db.get_latest_artifact(conn, task["task_id"], "VERIFIER_REPORT")
        if report:
            validated = VerifierReport.model_validate(report)
            if task["head_sha"].startswith(validated.reviewed_sha.lower()):
                reviews = {1: {"decision": validated.decision, "verifier_model": task["verifier_model"]}}
    overrides = _load_overrides()
    families = {get_model_family(task["worker_model"], overrides)}
    if len(expected) != needed:
        raise ValueError("Missing configured verifier")
    for slot, model in enumerate(expected, 1):
        row = reviews.get(slot, {})
        family = get_model_family(model, overrides)
        if family in families or row.get("verifier_model") != model or row.get("decision") != "APPROVE":
            raise ValueError(f"Missing independent approval for current SHA in slot {slot}")
        families.add(family)


def approve(conn, repo: Path, task: dict, sha: str, *, pr_number: int | None = None, merge_method: str = "merge") -> dict:
    require_state(task, State.AWAITING_HUMAN)
    if not task["head_sha"] or sha != task["head_sha"]:
        raise ValueError("Approval SHA must exactly match the validated head_sha")
    ticket = TicketSpec.model_validate_json(task["ticket_json"])
    require_approvals(conn, task, ticket)
    check_batch_policy(conn, task)
    if task["batch_id"] and db.get_batch(conn, task["batch_id"])["pr_only"]:
        raise ValueError("This batch permits publishing PRs only")
    path = worktree_path(repo, task)
    branch = task["branch_name"]
    branch_sha = git_ops.branch_head(repo, branch)
    if branch_sha is not None and branch_sha != sha:
        raise ValueError("Task branch has moved since validation")
    if path.exists():
        require_clean(require_worktree(repo, task))
        if git_ops.get_head_sha(path) != sha:
            raise ValueError("Worktree HEAD has moved since validation")

    delivery_mode = task.get("delivery_mode", "local")
    if delivery_mode == "pr":
        identity = json.loads(task["pr_identity_json"] or "null")
        if not identity:
            raise ValueError("PR identity is missing; run forge create-pr to verify and record it")
        pr_num = identity["number"]
        if pr_number is not None and pr_number != pr_num:
            raise ValueError("PR number does not match the recorded task PR")
        cfg = forge.detect_forge(repo)
        if identity["api_base"] != cfg.api_base or identity["slug"] != cfg.slug:
            raise ValueError("Forge differs from the recorded task PR")
        target = {"expected_sha": sha, "head": branch, "base": identity["base"]}
        pr = forge.get_pr(cfg, pr_num)
        forge.verify_pr(cfg, pr, pr_num, **target)
        if not pr["merged"]:
            if not cfg.required_ci:
                raise ValueError("Register required CI contexts using init --required-ci before approving a PR")
            ci = forge.get_commit_status(cfg, sha)
            if not ci["total"] or ci["state"] != "success":
                raise ValueError(f"CI checks for {sha} are not green: state={ci['state']}")
        with batch_delivery(conn, repo, task):
            merge_info = forge.merge_pr(cfg, pr_num, **target, method=merge_method)
        git_ops.remove_worktree(repo, str(path), branch)
        with task_update(conn, task):
            task = db.transition_state(conn, task["task_id"], State.MERGED)
            db.record_run(conn, task["task_id"], "approve", "-", "MERGED", detail=merge_info["merge_sha"])
        return task_result(task, merged_sha=merge_info["merge_sha"], pr_number=pr_num)

    require_clean(repo)
    if git_ops.is_ancestor(repo, sha, git_ops.get_head_sha(repo)):
        merged_sha = git_ops.get_head_sha(repo)
    else:
        if branch_sha is None or not path.exists():
            raise ValueError("Validated worktree or branch is missing")
        with batch_delivery(conn, repo, task):
            merged_sha = git_ops.merge_branch(repo, sha)
    git_ops.remove_worktree(repo, str(path), branch)
    with task_update(conn, task):
        task = db.transition_state(conn, task["task_id"], State.MERGED)
        db.record_run(conn, task["task_id"], "approve", "-", "MERGED", detail=merged_sha)
    return task_result(task, merged_sha=merged_sha)


def abort(conn, repo: Path, task: dict) -> dict:
    if State.ABORTED not in ALLOWED_TRANSITIONS[task["state"]]:
        raise InvalidStateTransitionError(f"Cannot abort from {task['state']}")
    if task["worktree_path"]:
        path = worktree_path(repo, task)
        git_ops.remove_worktree(repo, str(path), task["branch_name"])
    with task_update(conn, task):
        updated = db.transition_state(conn, task["task_id"], State.ABORTED)
        db.record_run(conn, task["task_id"], "abort", "-", "ABORTED")
        return task_result(updated)


def next_batch(conn, repo: Path, *, batch_id: str | None = None, max_concurrency: int | None = None) -> dict:
    if max_concurrency is not None and max_concurrency < 1:
        raise ValueError("Concurrency must be positive")
    limit = min(max_concurrency or 3, 3)
    braked = False
    if batch_id:
        batch = db.get_batch(conn, batch_id)
        limit = min(max_concurrency or batch["max_concurrency"], batch["max_concurrency"])
        braked = batch["state"] == "BRAKED"

    rows = conn.execute(
        "SELECT * FROM tasks WHERE (? IS NULL OR batch_id = ?) ORDER BY task_id ASC",
        (batch_id, batch_id),
    ).fetchall()
    tasks = [dict(r) for r in rows]
    state_by_id = {t["task_id"]: t["state"] for t in tasks}
    # Also fetch global states for cross-batch dependencies.
    all_rows = conn.execute("SELECT task_id, state, cleanup_pending FROM tasks").fetchall()
    all_states = {r["task_id"]: r["state"] for r in all_rows}
    all_cleanup_pending = {r["task_id"]: bool(r["cleanup_pending"]) for r in all_rows}
    batches = {batch["batch_id"]: batch for batch in db.list_batches(conn)}
    deps_map = db.get_all_deps(conn)

    active_states = {State.DISPATCHED, State.IMPLEMENTED, State.VERIFYING}
    active_tasks = [t for t in tasks if t["state"] in active_states or t["cleanup_pending"]]
    occupied = [
        TicketSpec.model_validate_json(row["ticket_json"])
        for row in conn.execute(
            "SELECT ticket_json FROM tasks WHERE state IN (?, ?, ?) OR cleanup_pending = 1",
            ACTIVE_STATES,
        )
    ]

    actions: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    skipped_collision: list[str] = []

    for t in tasks:
        if not t["cleanup_pending"] and (
            t["state"] not in active_states or batches.get(t["batch_id"], {}).get("state") == "BRAKED"
        ):
            continue
        ticket = TicketSpec.model_validate_json(t["ticket_json"])
        try:
            with operation_lock(repo / ".babbage", f"task-{t['task_id']}"):
                fresh = db.get_task(conn, t["task_id"])
                actions.append(next_action(conn, repo, fresh, ticket))
        except ValueError as exc:
            if "Another command is operating on" in str(exc):
                actions.append({"ok": True, "task_id": t["task_id"], "state": t["state"], "action": "IN_PROGRESS", "payload": {}})
            else:
                raise

    open_slots = max(0, limit - len(active_tasks))
    for t in tasks:
        if t["state"] != State.PENDING:
            continue
        unmet = [
            dep for dep in deps_map.get(t["task_id"], ())
            if all_states.get(dep) not in (State.MERGED, State.COMPLETED) or all_cleanup_pending.get(dep)
        ]
        if unmet:
            blocked.append({"task_id": t["task_id"], "blocked_by": unmet})
            continue
        if braked or batches.get(t["batch_id"], {}).get("state") == "BRAKED" or open_slots <= 0:
            continue
        ticket = TicketSpec.model_validate_json(t["ticket_json"])
        policy = batches.get(t["batch_id"], {})
        if sum(item.batch_id == t["batch_id"] for item in occupied) >= policy.get("max_concurrency", 3):
            continue
        if policy.get("pr_only") and t["delivery_mode"] != "pr":
            continue
        if any(tickets_conflict(ticket, other) for other in occupied):
            skipped_collision.append(t["task_id"])
            continue
        actions.append({"ok": True, "task_id": t["task_id"], "state": State.PENDING, "action": "RUN_PREFLIGHT", "payload": {}})
        occupied.append(ticket)
        open_slots -= 1

    awaiting = [t["task_id"] for t in tasks if t["state"] == State.AWAITING_HUMAN]
    return {
        "ok": True,
        "batch_id": batch_id,
        "braked": braked,
        "max_concurrency": limit,
        "active_count": len(active_tasks),
        "actions": actions,
        "awaiting_human": awaiting,
        "blocked": blocked,
        "skipped_collision": skipped_collision,
        "summary": {s: sum(1 for st in state_by_id.values() if st == s) for s in State},
    }


def run_route(args) -> dict:
    cmd = args.route_cmd
    if cmd == "import-md":
        src = args.path or routing.routing_md_path()
        parsed = routing.import_markdown_routing(src)
        out = routing.save_routing_config(parsed, args.out)
        return {"ok": True, "source": str(src), "output": str(out), "review_mode": parsed["review_mode"], "slots": len(parsed["slots"])}
    if cmd == "check":
        cfg = routing.load_routing_config(args.config)
        if cfg is None:
            raise ValueError("No routing.json or routing.md found")
        instances = [e["instance_id"] for entries in cfg["slots"].values() for e in entries]
        return {"ok": True, "review_mode": cfg["review_mode"], "slots": sorted(cfg["slots"].keys()), "cooldowns": routing.cooldown_status(instances)}
    if cmd == "resolve":
        cfg = routing.load_routing_config(args.config)
        if cfg is None:
            raise ValueError("No routing.json or routing.md found")
        resolved = routing.resolve_route(cfg, track=args.track, task_kind=args.kind, review_mode=args.review_mode)
        return {"ok": True, **resolved}
    if cmd == "cooldown":
        entry = routing.record_cooldown(args.instance_id, args.model, source=args.source, reset_at=args.reset_at)
        return {"ok": True, "instance_id": args.instance_id, "entry": entry}
    if cmd == "clear-cooldown":
        entry = routing.clear_cooldown(args.instance_id, args.if_record)
        return {"ok": True, "instance_id": args.instance_id, "entry": entry}
    raise ValueError(f"Unknown route subcommand: {cmd}")


def run_forge(args, repo: Path, db_path: Path | None) -> dict:
    cfg = forge.detect_forge(repo, explicit_forge=getattr(args, "forge", None))
    cmd = args.forge_cmd
    if cmd == "detect":
        return {"ok": True, "forge_type": cfg.forge_type, "host": cfg.host, "slug": cfg.slug, "api_base": cfg.api_base}
    if cmd == "read-issue":
        return {"ok": True, "issue": forge.read_issue(cfg, args.number)}
    if cmd == "create-issue":
        return {"ok": True, "issue": forge.create_issue(cfg, args.title, args.body, labels=args.label)}
    if cmd == "pr-status":
        return {"ok": True, "pr": forge.get_pr(cfg, args.number)}
    if cmd == "commit-status":
        return {"ok": True, "status": forge.get_commit_status(cfg, args.sha)}
    if cmd == "create-pr":
        if db_path is None or not db_path.is_file():
            raise ValueError("Missing state database. Run init first.")
        with db.open_db(db_path) as conn:
            task = db.get_task(conn, args.task_id)
            with operation_lock(db_path.parent, f"task-{task['task_id']}"):
                task = db.get_task(conn, args.task_id)
                require_state(task, State.AWAITING_HUMAN)
                ticket = TicketSpec.model_validate_json(task["ticket_json"])
                require_approvals(conn, task, ticket)
                check_batch_policy(conn, task)
                sha, branch = task["head_sha"], task["branch_name"]
                if task["delivery_mode"] != "pr" or not sha or not branch:
                    raise ValueError("Task is not ready for PR delivery")
                batch = db.get_batch(conn, task["batch_id"]) if task["batch_id"] else {}
                target_base = batch.get("target_base")
                base = args.base or target_base or git_ops.current_branch(repo)
                if target_base and base != target_base:
                    raise ValueError("PR base does not match batch target")
                identity = json.loads(task["pr_identity_json"] or "null")
                target = {"expected_sha": sha, "head": branch, "base": base}
                if identity:
                    if identity["api_base"] != cfg.api_base or identity["slug"] != cfg.slug or identity["base"] != base:
                        raise ValueError("Forge or base differs from recorded PR identity")
                    pr = forge.get_pr(cfg, identity["number"])
                    forge.verify_pr(cfg, pr, identity["number"], **target)
                    return {"ok": True, "task_id": task["task_id"], "pr": pr}
                marker_digest = hashlib.sha256(json.dumps([cfg.slug, ticket.task_id, branch, base, sha]).encode()).hexdigest()
                marker = f"<!-- babbage-publication:{marker_digest} -->"
                body = f"Task `{ticket.task_id}` ({ticket.track})\n\n{ticket.description}\n\nValidated HEAD: `{sha}`\n\n{marker}"
                forge.check_outbound_text(f"{ticket.title}\n\n{body}", label="pull_request")
                forge.check_outbound_diff(repo, task["base_sha"], sha)
                budget_ok, budget_detail = git_ops.check_pr_budget(repo, task["base_sha"], sha)
                if not budget_ok:
                    raise ValueError(budget_detail)
                if git_ops.branch_head(repo, branch) != sha:
                    raise ValueError("Task branch moved since validation")
                git_ops.require_published_base(repo, task["base_sha"], base)
                if not args.no_push:
                    forge.verify_push_destination(cfg, repo)
                    with batch_delivery(conn, repo, task):
                        git_ops.push_branch(repo, branch, sha)
                if git_ops.remote_branch_head(repo, branch) != sha:
                    raise ValueError("Remote branch does not match validated SHA")
                legacy_url = task["pr_url"]
                if legacy_url:
                    match = re.search(r"/(?:pull|pulls)/(\d+)$", legacy_url)
                    if not match:
                        raise ValueError("Invalid recorded PR URL")
                    number = int(match.group(1))
                else:
                    number = forge.find_publication(cfg, marker)
                    if number is None:
                        with batch_delivery(conn, repo, task):
                            try:
                                created = forge.create_pr(cfg, title=ticket.title, body=body, head=branch, base=base)
                                number = created["number"]
                            except (ValueError, OSError):
                                number = forge.find_publication(cfg, marker)
                                if number is None:
                                    raise
                if type(number) is not int or number < 1:
                    raise ValueError("Forge did not return a PR number")
                pr = forge.get_pr(cfg, number)
                forge.verify_pr(cfg, pr, number, **target)
                if legacy_url and legacy_url != pr["url"]:
                    raise ValueError("Recorded PR URL does not match forge result")
                if not legacy_url and marker not in pr["body"].splitlines():
                    raise ValueError("Remote PR body is missing the publication marker")
                with task_update(conn, task):
                    db.update_task_fields(
                        conn, task["task_id"], pr_url=pr["url"],
                        pr_identity_json=json.dumps({"number": number, "api_base": cfg.api_base, "slug": cfg.slug, "base": base}),
                    )
                return {"ok": True, "task_id": task["task_id"], "pr": pr}
    raise ValueError(f"Unknown forge subcommand: {cmd}")


def run_retro(conn, *, since: str | None = None) -> dict:
    if since:
        start = datetime.fromisoformat(since)
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        since = start.astimezone(timezone.utc).isoformat()
    tasks = conn.execute("SELECT state FROM tasks WHERE updated_at >= ?", (since or "",)).fetchall()
    runs = db.list_runs(conn, since=since)
    review_count = conn.execute(
        "SELECT COUNT(*) FROM reviews WHERE created_at >= ?", (since or "",),
    ).fetchone()[0]
    artifacts = conn.execute(
        "SELECT payload_json FROM artifacts WHERE stage = 'GATE_ERROR' AND created_at >= ?", (since or "",),
    )

    by_state: dict[str, int] = {}
    for t in tasks:
        by_state[t["state"]] = by_state.get(t["state"], 0) + 1

    model_stats: dict[str, dict[str, int]] = {}
    for run in runs:
        m = run["model"]
        if m == "-" or run["outcome"] in {"DISPATCHED", "LAUNCHED"}:
            continue
        bucket = model_stats.setdefault(m, {"total": 0, "passed": 0, "failed": 0, "approved": 0, "rejected": 0})
        bucket["total"] += 1
        out = run["outcome"]
        if out in {"PASSED", "COMPLETED"}:
            bucket["passed"] += 1
        elif out in {"GATE_ERROR", "ABORTED", "TIMEOUT"}:
            bucket["failed"] += 1
        elif out == "APPROVE":
            bucket["approved"] += 1
        elif out == "REJECT":
            bucket["rejected"] += 1

    error_reasons: dict[str, int] = {}
    for art in artifacts:
        fb = json.loads(art["payload_json"]).get("feedback", "")
        key = fb.splitlines()[0][:80] if fb else "unknown"
        error_reasons[key] = error_reasons.get(key, 0) + 1

    top_errors = sorted(
        ({"reason": k, "count": v} for k, v in error_reasons.items()),
        key=lambda x: (-x["count"], x["reason"]),
    )[:10]
    return {
        "ok": True,
        "total_tasks": len(tasks),
        "by_state": by_state,
        "total_runs": len(runs),
        "total_reviews": review_count,
        "executions": [run for run in runs if run["outcome"] in {"LAUNCHED", "TIMEOUT"}],
        "model_stats": model_stats,
        "top_gate_errors": top_errors,
    }


def run(args) -> dict:
    if args.command == "route":
        return run_route(args)

    root = git_ops.git(args.repo.resolve(), "rev-parse", "--show-toplevel")
    repo = Path(root.removesuffix("\n")).resolve()

    if args.command == "forge":
        db_p = repo / ".babbage" / "state.db"
        return run_forge(args, repo, db_p if db_p.is_file() else None)

    db_path = prepare_paths(repo, initialize=args.command == "init")
    if args.command == "init":
        return init(repo, db_path, args)
    if not db_path.is_file():
        raise ValueError("Missing state database. Run init first.")

    with db.open_db(db_path) as conn:
        if args.command == "status":
            return {"ok": True, "task": db.get_task(conn, args.task_id)} if args.task_id else {
                "ok": True, "tasks": db.list_tasks(conn, batch_id=args.batch),
            }
        if args.command == "retro":
            return run_retro(conn, since=args.since)
        if args.command == "batch":
            bcmd = args.batch_cmd
            if bcmd == "status":
                return {"ok": True, "batch": db.get_batch(conn, args.batch_id)} if args.batch_id else {
                    "ok": True, "batches": db.list_batches(conn),
                }
            if bcmd == "create":
                with db.write_transaction(conn):
                    return {"ok": True, "batch": db.create_batch(
                        conn, args.batch_id, max_concurrency=args.max_concurrency,
                        pr_only=args.pr_only, target_base=args.base,
                    )}
            if bcmd in {"brake", "resume"}:
                with operation_lock(db_path.parent, batch_lock_name(args.batch_id)), db.write_transaction(conn):
                    state = "BRAKED" if bcmd == "brake" else "ACTIVE"
                    return {"ok": True, "batch": db.update_batch(conn, args.batch_id, state=state)}
            raise ValueError(f"Unknown batch subcommand: {bcmd}")

        if args.command == "next-batch":
            return next_batch(conn, repo, batch_id=args.batch_id, max_concurrency=args.max_concurrency)

        if args.command == "submit":
            raw_obj = json.loads(args.ticket.read_text(encoding="utf-8"))
            if not isinstance(raw_obj, dict):
                raise ValueError("TicketSpec must be a JSON object")
            if args.batch:
                raw_obj["batch_id"] = args.batch
            if args.delivery:
                raw_obj["delivery_mode"] = args.delivery
            if args.review_mode:
                raw_obj["review_mode"] = args.review_mode
            if str(raw_obj.get("review_mode")).lower() == "lite":
                raw_obj.setdefault("delivery_mode", "local")
            elif args.worker_target is not None:
                raise ValueError("--worker-target requires Lite")
            default_delivery = "delivery_mode" not in raw_obj
            raw_obj.setdefault("delivery_mode", "pr")
            if str(raw_obj.get("task_kind", "CODE")).upper() == "CODE":
                raw_obj.setdefault("review_mode", "dual")
            ticket = TicketSpec.model_validate(raw_obj, reject_unknown=True)
            if ticket.review_mode == "lite" and not any(command.strip() for command in ticket.test_commands):
                raise ValueError("Lite requires at least one test command")
            with db.write_transaction(conn):
                resolved = None
                needs_reviewers = ticket.task_kind in {"CODE", "SWEEPER"} and ticket.review_mode != "lite"
                if args.worker_target == "":
                    raise ValueError("Empty worker target")
                if args.auto_route or args.worker_target or not ticket.worker_model or (needs_reviewers and not ticket.effective_verifiers()):
                    cfg = routing.load_routing_config()
                    if cfg is None:
                        raise ValueError("Missing worker/verifier models and no routing.json/routing.md found")
                    rotation = conn.execute("SELECT COUNT(*) FROM tasks WHERE route_json IS NOT NULL").fetchone()[0]
                    resolved = routing.resolve_route(
                        cfg, track=ticket.track, task_kind=ticket.task_kind, review_mode=ticket.review_mode,
                        rotation=rotation, worker_target=args.worker_target,
                    )
                    ticket.worker_model = resolved["worker"]["model"]
                    ticket.verifier_models = [v["model"] for v in resolved["verifiers"]]
                    ticket.verifier_model = ticket.verifier_models[0] if ticket.verifier_models else ""
                    ticket.review_mode = resolved["review_mode"]
                    if default_delivery and cfg.get("default_delivery_mode"):
                        ticket.delivery_mode = cfg["default_delivery_mode"]
                        if ticket.delivery_mode == "pr":
                            ticket.pr_budget_check = True
                            ticket.outbound_check = True
                if needs_reviewers:
                    verifiers = ticket.effective_verifiers()
                    review_mode = ticket.effective_review_mode()
                    needed = 2 if review_mode == "dual" else 1
                    if len(verifiers) < needed:
                        raise ValueError(f"review_mode={review_mode} requires {needed} verifier model(s), found {len(verifiers)}")
                if ticket.batch_id:
                    batch = db.get_batch(conn, ticket.batch_id)
                    if batch["pr_only"] and ticket.delivery_mode != "pr":
                        raise ValueError("Batch requires PR delivery")
                db.insert_task(conn, ticket)
                if resolved:
                    db.update_task_fields(conn, ticket.task_id, route_json=json.dumps(resolved))
            return {
                "ok": True, "task_id": ticket.task_id, "state": State.PENDING,
                "worker_model": ticket.worker_model,
                "verifier_models": ticket.effective_verifiers(),
                "review_mode": ticket.effective_review_mode(),
                "delivery_mode": ticket.delivery_mode,
            }

        task = db.get_task(conn, args.task_id)
        with operation_lock(db_path.parent, f"task-{task['task_id']}"):
            task = db.get_task(conn, args.task_id)
            if args.command == "preflight":
                with operation_lock(db_path.parent, "admit"):
                    return preflight(conn, repo, db.get_task(conn, args.task_id))
            if args.command == "approve":
                with operation_lock(db_path.parent, "approve"):
                    return approve(
                        conn, repo, db.get_task(conn, args.task_id), args.sha,
                        pr_number=args.pr_number, merge_method=args.merge_method,
                    )
            if args.command == "execution":
                return record_execution(conn, repo, task, args)
            if args.command == "abort":
                return abort(conn, repo, task)
            ticket = TicketSpec.model_validate_json(task["ticket_json"])
            if args.command == "gate-tower":
                return gate_tower(conn, repo, task, ticket, args)
            if args.command == "gate-verifier":
                return gate_verifier(conn, repo, task, ticket, slot=args.slot)
            action = {"next": next_action, "gate-worker": gate_worker}[args.command]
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
