import hashlib
import json
import os
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest


PROJECT = Path(__file__).resolve().parents[1]
TASK_ID = "task-123"


def git(path, *args):
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True,
    ).stdout.strip()


def cli(repo, *args, succeeds=True):
    env = {**os.environ, "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"]))}
    process = subprocess.run(
        ["python3", "scripts/ctl.py", "--repo", str(repo), *args],
        cwd=PROJECT, capture_output=True, text=True, env=env,
    )
    assert process.stdout, process.stderr
    result = json.loads(process.stdout)
    assert isinstance(result, dict)
    assert result["ok"] is succeeds, (process.returncode, result, process.stderr)
    assert (process.returncode == 0) is succeeds
    if not succeeds:
        assert result["error"]
    return result


@pytest.fixture
def repo(tmp_path, monkeypatch):
    variables = subprocess.check_output(["git", "rev-parse", "--local-env-vars"], text=True).split()
    for name in variables:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "--initial-branch=main")
    git(path, "config", "user.name", "Babbage Test")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "commit.gpgsign", "false")
    (path / "src").mkdir()
    (path / "src/a.py").write_text("value = 1\n")
    (path / "README.md").write_text("Readme\n")
    (path / ".gitignore").write_text("*.pyc")
    git(path, "add", ".")
    git(path, "commit", "-m", "Initial commit")
    initialized = cli(path, "init")
    assert initialized["db_path"] == str(path / ".babbage/state.db")
    assert (path / ".gitignore").read_text() == "*.pyc\n.babbage/\n"
    if os.name == "posix":
        for directory in ("", "inbox", "prompts", "reports", "worktrees"):
            assert stat.S_IMODE((path / ".babbage" / directory).stat().st_mode) == 0o700
    git(path, "add", ".gitignore")
    git(path, "commit", "-m", "Ignore gate runtime files")
    return path


def submit(repo, **overrides):
    ticket = {
        "task_id": TASK_ID,
        "title": "Update value <ticket>",
        "description": "Set the value to 2.",
        "worker_model": "mock-a-worker",
        "verifier_model": "mock-b-verifier",
        "delivery_mode": "local",
        "review_mode": "single",
        "allowed_paths": ["src/*.py"],
        "test_commands": [],
        **overrides,
    }
    ticket_path = repo / ".babbage/inbox/ticket.json"
    ticket_path.write_text(json.dumps(ticket))
    result = cli(repo, "submit", "--ticket", str(ticket_path))
    assert result["task_id"] == ticket["task_id"]
    assert result["state"] == "PENDING"
    assert cli(repo, "next", ticket["task_id"])["action"] == "RUN_PREFLIGHT"


def dispatch(repo, **overrides):
    submit(repo, **overrides)
    result = cli(repo, "preflight", TASK_ID)
    assert result["state"] == "DISPATCHED"
    assert result["branch_name"] == f"babbage/{TASK_ID}"
    assert result["base_sha"] == git(repo, "rev-parse", "HEAD")
    return Path(result["worktree_path"])


def status(repo):
    return cli(repo, "status", TASK_ID)["task"]


def handoff(repo, role, **payload):
    path = repo / ".babbage/inbox" / f"{TASK_ID}_{role}.json"
    path.write_text(json.dumps({"schema_version": "1.0", "task_id": TASK_ID, **payload}))


def worker_commit(repo, worktree, *, outside_scope=False):
    (worktree / "src/a.py").write_text("value = 2\n")
    if outside_scope:
        (worktree / "README.md").write_text("Out of scope\n")
    git(worktree, "add", ".")
    git(worktree, "commit", "-m", "Update value")
    head = git(worktree, "rev-parse", "HEAD")
    handoff(repo, "worker", head_sha=head[:7], summary="Updated value", changed_files=["src/a.py"])
    return head


def reviewing(repo, worktree):
    head = worker_commit(repo, worktree)
    result = cli(repo, "gate-worker", TASK_ID)
    assert result["state"] == "IMPLEMENTED" and result["passed"]
    launch = cli(repo, "next", TASK_ID)
    assert launch["state"] == "VERIFYING" and launch["action"] == "LAUNCH_VERIFIER_THREAD"
    assert launch["payload"]["model"] == "mock-b-verifier"
    assert cli(repo, "next", TASK_ID) == launch
    prompt = Path(launch["payload"]["prompt_path"]).read_text()
    assert head in prompt and "+value = 2" in prompt
    return head


def test_preflight_blocks_same_model_family(repo):
    submit(repo, worker_model="claude-3-7-sonnet", verifier_model="claude-3-5-haiku")
    result = cli(repo, "preflight", TASK_ID, succeeds=False)
    assert result["state"] == "ABORTED"
    assert status(repo)["escalation_reason"] == "SAME_MODEL_FAMILY"
    assert not list((repo / ".babbage/worktrees").iterdir())
    assert cli(repo, "next", TASK_ID)["action"] == "STOP"


def test_worker_scope_guard_blocks_unauthorized_file(repo):
    worktree = dispatch(repo)
    worker_commit(repo, worktree, outside_scope=True)
    result = cli(repo, "gate-worker", TASK_ID, succeeds=False)
    assert result["passed"] is False
    assert result["state"] == "DISPATCHED"
    assert result["escalated"] is False
    assert "README.md" in result["feedback"]
    assert status(repo)["retry_count"] == 1
    stats = cli(repo, "retro")["model_stats"]["mock-a-worker"]
    assert stats["passed"] == 0 and stats["total"] == stats["failed"] == 1
    future = cli(repo, "retro", "--since", "2099-01-01T00:00:00Z")
    assert future["total_tasks"] == future["total_runs"] == 0
    assert future["top_gate_errors"] == []
    with sqlite3.connect(repo / ".babbage/state.db") as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        stage, payload, digest = conn.execute(
            "SELECT stage, payload_json, content_digest FROM artifacts",
        ).fetchone()
    assert stage == "GATE_ERROR"
    assert json.loads(payload)["feedback"] == result["feedback"]
    assert hashlib.sha256(payload.encode()).hexdigest() == digest


def test_worker_dirty_tree_rejected(repo):
    worktree = dispatch(repo, test_commands=['python3 -c "raise SystemExit(4)"'])
    worker_commit(repo, worktree)
    (worktree / "untracked.tmp").touch()
    result = cli(repo, "gate-worker", TASK_ID, succeeds=False)
    assert not result["passed"]
    assert "not clean" in result["feedback"] and "untracked.tmp" in result["feedback"]
    (worktree / "untracked.tmp").unlink()
    head = git(worktree, "rev-parse", "HEAD")
    handoff(repo, "worker", head_sha=head, summary="Updated value", changed_files=["src/a.py"])
    blocked = cli(repo, "gate-worker", TASK_ID, succeeds=False)
    assert "exited 4" in blocked["feedback"]
    assert status(repo)["retry_count"] == 2


def test_verifier_tamper_detection(repo):
    worktree = dispatch(repo)
    head = reviewing(repo, worktree)
    handoff(repo, "verifier", reviewed_sha=head, decision="APPROVE", summary="Approved")
    (worktree / "src/a.py").write_text("value = 3\n")
    dirty = cli(repo, "gate-verifier", TASK_ID, succeeds=False)
    assert "not clean" in dirty["error"]
    assert status(repo)["state"] == "VERIFYING"
    git(worktree, "commit", "-am", "Tamper with HEAD")
    committed = cli(repo, "gate-verifier", TASK_ID, succeeds=False)
    assert "changed worktree HEAD" in committed["error"]
    assert status(repo)["state"] == "VERIFYING"

    git(worktree, "checkout", "--detach", head)
    ref = f"refs/heads/babbage/{TASK_ID}"
    for args in (("update-ref", ref, status(repo)["base_sha"]), ("update-ref", "-d", ref)):
        git(repo, *args)
        blocked = cli(repo, "gate-verifier", TASK_ID, succeeds=False)
        assert "changed task branch ref" in blocked["error"]
        assert status(repo)["state"] == "VERIFYING"


def test_verifier_reject_loops_back_with_ralph_prompt(repo):
    worktree = dispatch(repo)
    head = reviewing(repo, worktree)
    handoff(repo, "verifier", reviewed_sha=head, decision="REJECT", summary="Try again")
    invalid = cli(repo, "gate-verifier", TASK_ID, succeeds=False)
    assert "at least one issue" in invalid["error"]
    assert status(repo)["retry_count"] == 0
    issue = "Explain why <value> changes"
    handoff(repo, "verifier", reviewed_sha=head[:7], decision="REJECT", summary="Try again", issues=[issue])
    result = cli(repo, "gate-verifier", TASK_ID, succeeds=False)
    assert result["state"] == "DISPATCHED" and result["decision"] == "REJECT"
    assert status(repo)["retry_count"] == 1
    launch = cli(repo, "next", TASK_ID)
    assert launch["action"] == "LAUNCH_WORKER_THREAD"
    prompt = Path(launch["payload"]["prompt_path"]).read_text()
    assert f"## 上一轮门禁/审查退回原因\n\n{json.dumps([issue])}" in prompt
    assert "Try again" not in prompt


def test_max_retries_escalates_to_human_with_html_card(repo):
    worktree = dispatch(repo, max_retries=1)
    worker_commit(repo, worktree, outside_scope=True)
    first = cli(repo, "gate-worker", TASK_ID, succeeds=False)
    assert first["state"] == "DISPATCHED" and not first["escalated"]
    handoff(repo, "worker", head_sha=git(worktree, "rev-parse", "HEAD"),
            summary="Still out of scope", changed_files=["src/a.py"])
    second = cli(repo, "gate-worker", TASK_ID, succeeds=False)
    assert second["state"] == "AWAITING_HUMAN" and second["escalated"]
    assert status(repo)["escalation_reason"] == "MAX_RETRIES_EXCEEDED"
    path = repo / ".babbage/reports" / f"{TASK_ID}.html"
    assert path.is_file()
    path.unlink()
    next_step = cli(repo, "next", TASK_ID)
    assert next_step["action"] == "AWAIT_HUMAN_APPROVAL"
    assert next_step["payload"]["head_sha"] is None
    content = path.read_text()
    assert "MAX_RETRIES_EXCEEDED" in content and "README.md" in content
    assert "&lt;ticket&gt;" in content
    assert cli(repo, "abort", TASK_ID)["state"] == "ABORTED"
    assert not worktree.exists()
    assert not git(repo, "branch", "--list", f"babbage/{TASK_ID}")


def test_full_happy_path_and_sha_locked_approve(repo, monkeypatch):
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    worktree = dispatch(repo, test_commands=['python3 -c "from src.a import value; from pathlib import Path; assert value == 2; assert not Path(\'src/__pycache__\').exists()"'])
    launch = cli(repo, "next", TASK_ID)
    assert launch["action"] == "LAUNCH_WORKER_THREAD"
    assert launch["payload"]["model"] == "mock-a-worker"
    assert launch["payload"]["worktree_path"] == str(worktree)
    assert Path(launch["payload"]["expected_output_path"]).parent == repo / ".babbage/inbox"
    assert "上一轮门禁" not in Path(launch["payload"]["prompt_path"]).read_text()
    head = reviewing(repo, worktree)
    handoff(repo, "verifier", reviewed_sha=head, decision="APPROVE", summary="Looks good <review>")
    review = cli(repo, "gate-verifier", TASK_ID)
    assert review["state"] == "AWAITING_HUMAN" and review["passed"]
    assert "Looks good &lt;review&gt;" in Path(review["report_path"]).read_text()

    cli(repo, "approve", TASK_ID, "--sha", "0" * 40, succeeds=False)
    assert status(repo)["state"] == "AWAITING_HUMAN"
    git(worktree, "commit", "--allow-empty", "-m", "Move branch after approval")
    moved = cli(repo, "approve", TASK_ID, "--sha", head, succeeds=False)
    assert "branch has moved" in moved["error"]
    git(worktree, "reset", "--hard", head)

    result = cli(repo, "approve", TASK_ID, "--sha", head)
    assert result["state"] == "MERGED" and result["merged_sha"] == head
    assert git(repo, "rev-parse", "main") == head
    assert (repo / "src/a.py").read_text() == "value = 2\n"
    assert not worktree.exists()
    assert not git(repo, "branch", "--list", f"babbage/{TASK_ID}")
    assert cli(repo, "next", TASK_ID)["action"] == "STOP"


def test_rejected_validated_sha_cannot_be_approved(repo):
    worktree = dispatch(repo, max_retries=0)
    head = reviewing(repo, worktree)
    handoff(repo, "verifier", reviewed_sha=head, decision="REJECT", summary="Rejected", issues=["Fix value"])
    assert cli(repo, "gate-verifier", TASK_ID, succeeds=False)["state"] == "AWAITING_HUMAN"
    assert status(repo)["head_sha"] == head
    assert "Escalated" in cli(repo, "approve", TASK_ID, "--sha", head, succeeds=False)["error"]
    assert cli(repo, "next", TASK_ID)["payload"]["approve_cmd"] is None
    assert worktree.exists()



def test_preflight_leaves_pending_when_batch_brakes_during_worktree_creation(repo, monkeypatch):
    sys.path.insert(0, str(PROJECT / "scripts"))
    import ctl

    cli(repo, "batch", "create", "release")
    submit(repo, batch_id="release")
    create_worktree = ctl.git_ops.create_worktree

    def brake_during_creation(*args):
        path, branch = create_worktree(*args)
        cli(repo, "batch", "brake", "release")
        return path, branch

    with monkeypatch.context() as patch:
        patch.setattr(ctl.git_ops, "create_worktree", brake_during_creation)
        assert ctl.main(["--repo", str(repo), "preflight", TASK_ID]) == 1
    assert cli(repo, "status", TASK_ID)["task"]["state"] == "PENDING"
    assert not (repo / ".babbage/worktrees" / TASK_ID).exists()
    assert not git(repo, "branch", "--list", f"babbage/{TASK_ID}")
    cli(repo, "batch", "resume", "release")
    assert cli(repo, "preflight", TASK_ID)["state"] == "DISPATCHED"


@pytest.mark.parametrize("kind", ["EXPLORE", "RUNNER"])
def test_noncode_completion_records_actual_thread(repo, kind):
    worktree = dispatch(repo, task_kind=kind, allowed_paths=[])
    payload = cli(repo, "next", TASK_ID)["payload"]
    assert cli(repo, "next", TASK_ID)["payload"]["client_request_id"] == payload["client_request_id"]
    launch = [
        "execution", TASK_ID, "--role", "worker", "--request-id", payload["client_request_id"],
        "--thread-id", "actual-thread", "--instance-id", "actual-instance",
    ]
    cli(repo, *launch)
    cli(repo, *launch)
    handoff(repo, "worker", head_sha=git(worktree, "rev-parse", "HEAD"), summary="Done", changed_files=[])
    complete = cli(repo, "gate-worker", TASK_ID)
    assert complete["state"] == "COMPLETED" and complete["report"]["summary"] == "Done"
    assert complete["launched_thread_id"] == "actual-thread"
    assert not worktree.exists()
    runs = cli(repo, "retro")["executions"]
    assert len(runs) == 1
    assert runs[0]["instance_id"] == "actual-instance"
    assert json.loads(runs[0]["detail"])["thread_id"] == "actual-thread"


def test_unregistered_rework_does_not_return_stale_thread_id(repo):
    wt = dispatch(repo)
    w1 = cli(repo, "next", TASK_ID)["payload"]
    cli(
        repo, "execution", TASK_ID, "--role", "worker",
        "--request-id", w1["client_request_id"], "--thread-id", "w-r1", "--instance-id", "inst-w",
    )
    # Round 1 fails gate -> retry_count increments to 1, returns w-r1.
    handoff(repo, "worker", head_sha=git(wt, "rev-parse", "HEAD"), summary="bad", changed_files=["src/a.py"])
    r1 = cli(repo, "gate-worker", TASK_ID, succeeds=False)
    assert r1["launched_thread_id"] == "w-r1"
    # Round 2 skips execution registration -> must return None, not stale w-r1.
    (wt / "src/a.py").write_text("value = 99\n")
    git(wt, "commit", "-am", "Round 2 fix")
    handoff(repo, "worker", head_sha=git(wt, "rev-parse", "HEAD"), summary="fixed", changed_files=["src/a.py"])
    r2 = cli(repo, "gate-worker", TASK_ID)
    assert r2["state"] == "IMPLEMENTED" and r2["launched_thread_id"] is None


def test_runner_cannot_complete_with_failed_tests(repo):
    worktree = dispatch(repo, task_kind="RUNNER", allowed_paths=[], test_commands=['python3 -c "exit(1)"'])
    handoff(repo, "worker", head_sha=git(worktree, "rev-parse", "HEAD"), summary="Done", changed_files=[])
    assert cli(repo, "gate-worker", TASK_ID, succeeds=False)["state"] == "DISPATCHED"
    assert worktree.exists()


@pytest.mark.parametrize(("kind", "command"), [
    ("RUNNER", "python3 -m pytest -q"),
    ("EXPLORE", "pytest -q"),
])
def test_read_only_worker_isolates_pytest_cache(repo, kind, command):
    (repo / "test_smoke.py").write_text("def test_smoke(cache):\n    cache.set('test/ok', True)\n    assert cache.get('test/ok', False)\n")
    with (repo / ".gitignore").open("a") as ignore:
        ignore.write(".pytest_cache/\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Add pytest smoke test")
    worktree = dispatch(repo, task_kind=kind, allowed_paths=[], test_commands=[command])
    launch = cli(repo, "next", TASK_ID)
    prompt = Path(launch["payload"]["prompt_path"]).read_text()
    assert "PYTHONDONTWRITEBYTECODE=1" in prompt
    assert "-o cache_dir=" in prompt
    handoff(repo, "worker", head_sha=git(worktree, "rev-parse", "HEAD"), summary="Done", changed_files=[])
    result = cli(repo, "gate-worker", TASK_ID)
    assert result["state"] == "COMPLETED" and status(repo)["retry_count"] == 0
    assert not list((repo / ".babbage").glob("pytest-*"))


def test_submit_rejects_unknown_fields_without_rejecting_legacy_tickets(repo):
    submit(repo)
    ticket_path = repo / ".babbage/inbox/ticket.json"
    old_ticket = json.loads(ticket_path.read_text())
    old_ticket["depends_on"] = ["missing"]
    with sqlite3.connect(repo / ".babbage/state.db") as conn:
        conn.execute("UPDATE tasks SET ticket_json=? WHERE task_id=?", (json.dumps(old_ticket), TASK_ID))
    assert cli(repo, "next", TASK_ID)["action"] == "RUN_PREFLIGHT"

    old_ticket["task_id"] = "new-ticket"
    old_ticket["unrecognized"] = True
    ticket_path.write_text(json.dumps(old_ticket))
    error = cli(repo, "submit", "--ticket", str(ticket_path), succeeds=False)["error"]
    assert "depends_on, unrecognized" in error and "blocked_by" in error

    del old_ticket["depends_on"]
    ticket_path.write_text(json.dumps(old_ticket))
    non_dep_error = cli(repo, "submit", "--ticket", str(ticket_path), succeeds=False)["error"]
    assert non_dep_error == "Unknown TicketSpec field(s): unrecognized."
    with sqlite3.connect(repo / ".babbage/state.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


def test_worker_escalation_after_verifier_reject_uses_current_diff(repo):
    worktree = dispatch(repo, max_retries=1)
    first_head = reviewing(repo, worktree)
    handoff(repo, "verifier", reviewed_sha=first_head, decision="REJECT",
            summary="Round one rejected", issues=["Fix value"])
    assert cli(repo, "gate-verifier", TASK_ID, succeeds=False)["state"] == "DISPATCHED"
    assert status(repo)["head_sha"] is None

    (worktree / "src/a.py").write_text("value = 3\n")
    (worktree / "README.md").write_text("Round two scope violation\n")
    git(worktree, "commit", "-am", "Round two")
    second_head = git(worktree, "rev-parse", "HEAD")
    handoff(repo, "worker", head_sha=second_head, summary="Round two", changed_files=["src/a.py"])
    result = cli(repo, "gate-worker", TASK_ID, succeeds=False)
    assert result["state"] == "AWAITING_HUMAN" and result["escalated"]
    assert status(repo)["head_sha"] is None
    content = Path(result["report_path"]).read_text()
    assert "+Round two scope violation" in content and "+value = 3" in content
    assert "+value = 2" not in content and "Round one rejected" not in content
    assert first_head not in content
    blocked = cli(repo, "approve", TASK_ID, "--sha", first_head, succeeds=False)
    assert "must exactly match" in blocked["error"]


def test_worker_tests_allow_concurrent_submit(repo):
    started = repo / ".babbage/test-started"
    script = f"from pathlib import Path; import time; Path({str(started)!r}).touch(); time.sleep(6)"
    worktree = dispatch(repo, test_commands=[f"python3 -c {shlex.quote(script)}"])
    worker_commit(repo, worktree)
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(cli, repo, "gate-worker", TASK_ID)
        deadline = time.monotonic() + 5
        while not started.exists():
            assert not worker.done() and time.monotonic() < deadline
            time.sleep(0.02)
        submit(repo, task_id="task-456")
        assert not worker.done()
        assert worker.result()["state"] == "IMPLEMENTED"


def test_worker_test_timeout_records_gate_error(repo, monkeypatch):
    monkeypatch.setenv("BABBAGE_TEST_TIMEOUT_SECONDS", "0.1")
    worktree = dispatch(repo, test_commands=['python3 -c "import time; time.sleep(30)"'])
    worker_commit(repo, worktree)
    result = cli(repo, "gate-worker", TASK_ID, succeeds=False)
    assert result["state"] == "DISPATCHED"
    assert not result["passed"] and "timed out after 0.1s" in result["feedback"]
    assert status(repo)["retry_count"] == 1
    with sqlite3.connect(repo / ".babbage/state.db") as conn:
        payload, = conn.execute("SELECT payload_json FROM artifacts WHERE stage = 'GATE_ERROR'").fetchone()
    assert json.loads(payload)["feedback"] == result["feedback"]


def test_stdlib_only_no_pydantic_dependency():
    source = (PROJECT / "scripts/babbage_gate/schemas.py").read_text(encoding="utf-8")
    assert "pydantic" not in source


def test_sweeper_auto_route_preserves_explicit_dual_mode(repo, tmp_path, monkeypatch):
    # state_path also searches the home directory for an existing cooldown ledger.
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    cli(repo, "route", "import-md", "--path", str(PROJECT / "babbage/docs/routing.example.md"))
    default = cli(repo, "route", "resolve", "--kind", "SWEEPER")
    assert default["review_mode"] == "single" and len(default["verifiers"]) == 1
    dual = cli(repo, "route", "resolve", "--kind", "SWEEPER", "--review-mode", "dual")
    assert cli(repo, "route", "resolve", "--kind", "SWEEPER", "--review-mode", "DUAL") == dual
    assert dual["review_mode"] == "dual" and len(dual["verifiers"]) == 2
    assert len({dual["worker"]["family"], *(v["family"] for v in dual["verifiers"])}) == 3

    path = repo / ".babbage/inbox/sweep.json"
    ticket = dict(task_id="sweep", title="Sweep", description="Delete dead code",
                  task_kind="SWEEPER", allowed_paths=["src/*.py"])
    path.write_text(json.dumps(ticket))
    args = ("submit", "--ticket", str(path), "--auto-route", "--review-mode")
    for command in (args, ("route", "resolve", "--kind", "SWEEPER", "--review-mode")):
        error = cli(repo, *command, "Duall", succeeds=False)["error"]
        assert "--review-mode" in error
    submitted = cli(repo, *args, "DuAl")
    assert submitted["review_mode"] == "dual" and len(submitted["verifier_models"]) == 2

    cli(repo, "route", "cooldown", "codex", "--model", "gpt-5-codex", "--source", "test-quota")
    cli(repo, "route", "cooldown", "antigravity", "--model", "gemini-2.5-pro", "--source", "test-quota")
    ticket["task_id"] = "sweep-short"
    path.write_text(json.dumps(ticket))
    assert "Need 2 distinct cross-family" in cli(repo, *args, "dual", succeeds=False)["error"]
    err = cli(repo, "route", "resolve", "--kind", "SWEEPER", "--review-mode", "dual", succeeds=False)
    assert "Need 2 distinct cross-family" in err["error"]

    sys.path.insert(0, str(PROJECT / "scripts"))
    from babbage_gate import routing
    cfg = routing.load_routing_config()
    with pytest.raises(ValueError, match="Need 2 distinct cross-family"):
        routing.resolve_route(cfg, track="backend", task_kind="SWEEPER", review_mode="DUAL")
    with pytest.raises(ValueError, match="Invalid review_mode"):
        routing.resolve_route(cfg, track="backend", task_kind="SWEEPER", review_mode="invalid")


def test_routing_import_md_cooldown_failover_and_auto_route(repo, tmp_path, monkeypatch):
    # state_path also searches the home directory for an existing cooldown ledger.
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path))
    cfg_dir = tmp_path / "xdg-cfg"
    state_dir = tmp_path / "xdg-state"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_dir))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))

    imported = cli(repo, "route", "import-md", "--path", str(PROJECT / "babbage/docs/routing.example.md"))
    assert imported["review_mode"] == "standard-dual"
    assert imported["slots"] >= 10
    assert (cfg_dir / "babbage/routing.json").is_file()

    resolved = cli(repo, "route", "resolve", "--track", "backend")
    assert resolved["worker"]["instance_id"] == "example-account-a"
    assert resolved["review_mode"] == "dual"
    assert len(resolved["verifiers"]) == 2
    families = {resolved["worker"]["family"], *(v["family"] for v in resolved["verifiers"])}
    assert len(families) == 3

    cd = cli(repo, "route", "cooldown", "example-account-a", "--model", "gpt-5-codex", "--source", "test-quota")
    rec_id = cd["entry"]["record_id"]
    failed_over = cli(repo, "route", "resolve", "--track", "backend")
    assert failed_over["worker"]["instance_id"] == "example-account-b"
    assert "example-account-a" in failed_over["skipped_cooling"]

    ticket_path = repo / ".babbage/inbox/auto-ticket.json"
    ticket_path.write_text(json.dumps({
        "task_id": "auto-routed-1",
        "title": "Auto routed ticket",
        "description": "Populate models from routing.json.",
        "allowed_paths": ["src/*.py"],
    }))
    submitted = cli(repo, "submit", "--ticket", str(ticket_path), "--auto-route")
    assert submitted["worker_model"] == "gpt-5-codex"
    assert len(submitted["verifier_models"]) == 2
    assert submitted["review_mode"] == "dual"
    assert submitted["delivery_mode"] == "pr"

    cli(repo, "route", "clear-cooldown", "example-account-a", "--if-record", rec_id)
    task = "auto-routed-1"
    wt = Path(cli(repo, "preflight", task)["worktree_path"])
    worker = cli(repo, "next", task)["payload"]["model_selection"]
    assert worker == {"instanceId": "example-account-b", "model": "gpt-5-codex", "options": {"reasoningEffort": "xhigh"}}
    (wt / "src/a.py").write_text("value = 2\n")
    git(wt, "commit", "-am", "Check automatic routing")
    (repo / ".babbage/inbox/auto-routed-1_worker.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": task, "head_sha": git(wt, "rev-parse", "HEAD"),
        "summary": "done", "changed_files": ["src/a.py"],
    }))
    cli(repo, "gate-worker", task)
    reviewers = cli(repo, "next", task)["payload"]["verifiers"]
    assert len(reviewers) == 2
    for reviewer in reviewers:
        assert reviewer["model_selection"]["options"]["reasoningEffort"] == "xhigh"



def test_dual_review_cross_family_and_two_slot_gate(repo):
    # Same family between verifier 1 and verifier 2 is rejected at preflight.
    submit(repo, task_id="dual-bad", worker_model="mock-a-w", verifier_models=["mock-b-1", "mock-b-2"], review_mode="dual")
    blocked = cli(repo, "preflight", "dual-bad", succeeds=False)
    assert blocked["state"] == "ABORTED"
    assert cli(repo, "status", "dual-bad")["task"]["escalation_reason"] == "SAME_MODEL_FAMILY"

    # 3 distinct families pass preflight and require both slots to approve.
    submit(repo, task_id="dual-ok", worker_model="mock-a-w", verifier_models=["mock-b-1", "mock-c-2"], review_mode="dual")
    # Round 1 worker launch registered -> returned by gate-worker.
    wt = Path(cli(repo, "preflight", "dual-ok")["worktree_path"])
    w1 = cli(repo, "next", "dual-ok")["payload"]
    cli(
        repo, "execution", "dual-ok", "--role", "worker",
        "--request-id", w1["client_request_id"], "--thread-id", "w-r1", "--instance-id", "inst-w",
    )
    (wt / "src/a.py").write_text("value = 10\n")
    git(wt, "commit", "-am", "Dual review round 1")
    head1 = git(wt, "rev-parse", "HEAD")
    (repo / ".babbage/inbox/dual-ok_worker.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "dual-ok", "head_sha": head1, "summary": "r1", "changed_files": ["src/a.py"],
    }))
    gw1 = cli(repo, "gate-worker", "dual-ok")
    assert gw1["state"] == "IMPLEMENTED" and gw1["launched_thread_id"] == "w-r1"

    nxt = cli(repo, "next", "dual-ok")
    assert nxt["action"] == "LAUNCH_VERIFIER_THREADS"
    assert len(nxt["payload"]["verifiers"]) == 2
    for idx, item in enumerate(nxt["payload"]["verifiers"], start=1):
        cli(
            repo, "execution", "dual-ok", "--role", f"verifier-{idx}",
            "--request-id", item["client_request_id"], "--thread-id", f"v{idx}-r1",
            "--instance-id", f"inst-v{idx}",
        )

    # Slot 1 approves -> stays VERIFYING waiting for slot 2.
    (repo / ".babbage/inbox/dual-ok_verifier_1.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "dual-ok", "reviewed_sha": head1, "decision": "APPROVE", "summary": "v1 ok", "slot": 1,
    }))
    v1 = cli(repo, "gate-verifier", "dual-ok", "--slot", "1")
    assert v1["state"] == "VERIFYING" and v1["pending_slots"] == [2]
    assert v1["launched_thread_id"] == "v1-r1"

    # Slot 2 rejects -> loops back to DISPATCHED and clears head_sha.
    (repo / ".babbage/inbox/dual-ok_verifier_2.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "dual-ok", "reviewed_sha": head1, "decision": "REJECT",
        "summary": "needs edge case", "issues": ["handle zero"], "slot": 2,
    }))
    v2 = cli(repo, "gate-verifier", "dual-ok", "--slot", "2", succeeds=False)
    assert v2["state"] == "DISPATCHED"
    assert v2["launched_thread_id"] == "v2-r1"
    assert cli(repo, "status", "dual-ok")["task"]["head_sha"] is None

    # Round 2: both slots approve -> AWAITING_HUMAN.
    w2 = cli(repo, "next", "dual-ok")["payload"]
    cli(
        repo, "execution", "dual-ok", "--role", "worker",
        "--request-id", w2["client_request_id"], "--thread-id", "w-r2", "--instance-id", "inst-w",
    )
    (wt / "src/a.py").write_text("value = 11\n")
    git(wt, "commit", "-am", "Dual review round 2")
    head2 = git(wt, "rev-parse", "HEAD")
    (repo / ".babbage/inbox/dual-ok_worker.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "dual-ok", "head_sha": head2, "summary": "r2", "changed_files": ["src/a.py"],
    }))
    gw2 = cli(repo, "gate-worker", "dual-ok")
    assert gw2["launched_thread_id"] == "w-r2"
    v_r2 = cli(repo, "next", "dual-ok")["payload"]["verifiers"]
    for item in v_r2:
        cli(
            repo, "execution", "dual-ok", "--role", f"verifier-{item['slot']}",
            "--request-id", item["client_request_id"], "--thread-id", f"v{item['slot']}-r2",
            "--instance-id", f"inst-v{item['slot']}",
        )
    for s in (1, 2):
        (repo / f".babbage/inbox/dual-ok_verifier_{s}.json").write_text(json.dumps({
            "schema_version": "1.0", "task_id": "dual-ok", "reviewed_sha": head2, "decision": "APPROVE", "summary": f"v{s} ok", "slot": s,
        }))
        res = cli(repo, "gate-verifier", "dual-ok", "--slot", str(s))
        assert res["launched_thread_id"] == f"v{s}-r2"
    assert res["state"] == "AWAITING_HUMAN" and res["pending_slots"] == []
    assert "Slot 1: APPROVE" in Path(res["report_path"]).read_text()
    assert "Slot 2: APPROVE" in Path(res["report_path"]).read_text()


def test_batch_dag_collision_guard_and_brake(repo):
    (repo / "src/b.py").write_text("b = 1\n")
    (repo / "src/c.py").write_text("c = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Add b and c")

    cli(repo, "batch", "create", "batch-1", "--max-concurrency", "2")
    submit(repo, task_id="t-1", batch_id="batch-1", allowed_paths=["src/a.py"])
    submit(repo, task_id="t-2", batch_id="batch-1", allowed_paths=["src/a.py"])
    submit(repo, task_id="t-3", batch_id="batch-1", allowed_paths=["src/b.py"])
    submit(repo, task_id="t-4", batch_id="batch-1", allowed_paths=["src/c.py"], blocked_by=["t-1"])

    plan = cli(repo, "next-batch", "batch-1")
    dispatched_ids = [a["task_id"] for a in plan["actions"]]
    assert dispatched_ids == ["t-1", "t-3"]
    assert "t-2" in plan["skipped_collision"]
    assert any(b["task_id"] == "t-4" and b["blocked_by"] == ["t-1"] for b in plan["blocked"])

    # Braking stops new PENDING dispatches.
    cli(repo, "batch", "brake", "batch-1")
    braked = cli(repo, "next-batch", "batch-1")
    assert braked["braked"] is True and braked["actions"] == []

    cli(repo, "batch", "resume", "batch-1")
    wt1 = Path(cli(repo, "preflight", "t-1")["worktree_path"])
    (wt1 / "src/a.py").write_text("value = 99\n")
    git(wt1, "commit", "-am", "t-1 done")
    h1 = git(wt1, "rev-parse", "HEAD")
    (repo / ".babbage/inbox/t-1_worker.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "t-1", "head_sha": h1, "summary": "done", "changed_files": ["src/a.py"],
    }))
    cli(repo, "gate-worker", "t-1")
    cli(repo, "next", "t-1")
    (repo / ".babbage/inbox/t-1_verifier.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "t-1", "reviewed_sha": h1, "decision": "APPROVE", "summary": "ok",
    }))
    cli(repo, "gate-verifier", "t-1")
    cli(repo, "approve", "t-1", "--sha", h1)

    plan2 = cli(repo, "next-batch", "batch-1")
    assert [a["task_id"] for a in plan2["actions"]] == ["t-2", "t-3"]
    assert plan2["blocked"] == []


def test_global_plan_respects_batch_capacity_and_exclusive_runner(repo):
    cli(repo, "batch", "create", "low", "--max-concurrency", "1")
    for task in ("aaa", "bbb"):
        submit(repo, task_id=task, batch_id="low", allowed_paths=[task])
    submit(repo, task_id="run", task_kind="RUNNER", allowed_paths=[])
    assert [a["task_id"] for a in cli(repo, "next-batch")["actions"]] == ["aaa"]
    cli(repo, "preflight", "run")
    assert cli(repo, "next-batch", "low")["actions"] == []
    assert "Exclusive" in cli(repo, "preflight", "aaa", succeeds=False)["error"]


def test_cross_batch_intersecting_globs(repo):
    for batch, pattern in [("one", "src/a?c.py"), ("two", "src/ab*.py")]:
        cli(repo, "batch", "create", batch)
        submit(repo, task_id=batch, batch_id=batch, allowed_paths=[pattern])
    cli(repo, "preflight", "one")
    # Both patterns admit src/abc.py, although neither matches the other's text.
    assert "overlap" in cli(repo, "preflight", "two", succeeds=False)["error"]


def test_sweeper_deletion_only_and_exclusions(repo):
    (repo / "src/a.py").write_text("line1 = 1\nline2 = 2\n")
    (repo / "src/keep.py").write_text("keep = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Add lines")

    submit(
        repo, task_id="sweep-1", task_kind="SWEEPER",
        allowed_paths=["src/*.py"], exclusions=["src/keep.py"], max_retries=3,
    )
    wt = Path(cli(repo, "preflight", "sweep-1")["worktree_path"])

    # Exclusion blocked
    (wt / "src/keep.py").write_text("")
    git(wt, "commit", "-am", "Touch excluded")
    h = git(wt, "rev-parse", "HEAD")
    (repo / ".babbage/inbox/sweep-1_worker.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "sweep-1", "head_sha": h, "summary": "bad", "changed_files": ["src/keep.py"],
    }))
    ex_res = cli(repo, "gate-worker", "sweep-1", succeeds=False)
    assert "src/keep.py" in ex_res["feedback"]

    # Addition blocked in SWEEPER mode
    git(wt, "reset", "--hard", cli(repo, "status", "sweep-1")["task"]["base_sha"])
    (wt / "src/a.py").write_text("line1 = 1\nline3 = 3\n")
    git(wt, "commit", "-am", "Add line")
    h2 = git(wt, "rev-parse", "HEAD")
    (repo / ".babbage/inbox/sweep-1_worker.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "sweep-1", "head_sha": h2, "summary": "add", "changed_files": ["src/a.py"],
    }))
    add_res = cli(repo, "gate-worker", "sweep-1", succeeds=False)
    assert "deletion-only" in add_res["feedback"]

    # Pure deletion passes
    git(wt, "reset", "--hard", cli(repo, "status", "sweep-1")["task"]["base_sha"])
    (wt / "src/a.py").write_text("line1 = 1\n")
    git(wt, "commit", "-am", "Delete dead line")
    h3 = git(wt, "rev-parse", "HEAD")
    (repo / ".babbage/inbox/sweep-1_worker.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "sweep-1", "head_sha": h3, "summary": "clean", "changed_files": ["src/a.py"],
    }))
    ok_res = cli(repo, "gate-worker", "sweep-1")
    assert ok_res["state"] == "IMPLEMENTED" and ok_res["passed"]


def test_gitea_forge_and_retro(repo, monkeypatch):
    sys.path.insert(0, str(PROJECT / "scripts"))
    import ctl

    outer_cli = globals()["cli"]

    def cli(repo, *args, succeeds=True):
        if args[0] not in {"forge", "approve"}:
            return outer_cli(repo, *args, succeeds=succeeds)
        try:
            result = ctl.run(ctl.parse_args(["--repo", str(repo), *args]))
        except ValueError as exc:
            assert not succeeds
            return {"ok": False, "error": str(exc)}
        assert result["ok"] is succeeds
        return result

    # Exercise HTTP responses on loopback. Secure token selection is tested separately.
    monkeypatch.setattr(ctl.forge, "_gitea_token", lambda cfg: "secret-test-tok")
    monkeypatch.setattr(ctl.git_ops, "remote_branch_head", lambda *args: state["pr_head"])

    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    state = {"ci_state": "pending", "merged": False, "pr_head": "", "issues": {}, "prs": {}}

    class MockGitea(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get("Authorization") != "token secret-test-tok":
                return self._send(401, {"message": "unauthorized"})
            if self.path == "/api/v1/repos/acme/demo/issues/7":
                return self._send(200, state["issues"][7])
            if self.path.startswith("/api/v1/repos/acme/demo/pulls?"):
                return self._send(200, list(state["prs"].values()) if self.path.endswith("page=1") else [])
            if self.path == "/api/v1/repos/acme/demo/pulls/12":
                return self._send(200, state["prs"][12])
            if self.path.startswith("/api/v1/repos/acme/demo/commits/") and "/status?" in self.path:
                return self._send(200, {"sha": state["pr_head"], "total_count": state.get("count", 1), "state": state["ci_state"], "statuses": [{"id": 1, "context": "ci", "status": state["ci_state"]}] if state.get("count", 1) else []})
            return self._send(404, {"message": "not found"})

        def do_POST(self):
            if self.headers.get("Authorization") != "token secret-test-tok":
                return self._send(401, {"message": "unauthorized"})
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/api/v1/repos/acme/demo/issues":
                issue = {"number": 7, "title": data["title"], "body": data["body"], "state": "open",
                         "html_url": "http://gitea.local/acme/demo/issues/7", "labels": []}
                state["issues"][7] = issue
                return self._send(201, issue)
            if self.path == "/api/v1/repos/acme/demo/pulls":
                pr = {"number": 12, "title": data["title"], "body": data["body"], "state": "open", "merged": False,
                      "html_url": "http://gitea.local/acme/demo/pulls/12",
                      "head": {"sha": state["pr_head"], "ref": data["head"], "repo": {"full_name": "acme/demo"}},
                      "base": {"ref": data["base"], "repo": {"full_name": "acme/demo"}}}
                state["prs"][12] = pr
                return self._send(503, {"message": "lost creation response"})
            if self.path == "/api/v1/repos/acme/demo/pulls/12/merge":
                if data.get("head_commit_id") != state["pr_head"]:
                    return self._send(409, {"message": "sha mismatch"})
                state["merged"] = True
                state["prs"][12]["merged"] = True
                state["prs"][12]["merge_commit_sha"] = "a" * 40
                return self._send(200, {})
            return self._send(404, {"message": "not found"})

    server = HTTPServer(("127.0.0.1", 0), MockGitea)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TEST_GITEA_TOKEN", "secret-test-tok")
        cli(
            repo, "init", "--forge", "gitea",
            "--api-base", f"http://127.0.0.1:{port}/api/v1",
            "--repo-slug", "acme/demo", "--token-env", "TEST_GITEA_TOKEN", "--required-ci", "ci",
        )
        detected = cli(repo, "forge", "detect")
        assert detected["forge_type"] == "gitea" and detected["slug"] == "acme/demo"

        # Outbound check blocks private home paths before hitting Gitea.
        cli(repo, "forge", "create-issue", "--title", "Bad", "--body", f"path {Path.home()}/secret", succeeds=False)

        created = cli(repo, "forge", "create-issue", "--title", "Clean issue", "--body", "Fix auth check")
        assert created["issue"]["number"] == 7
        fetched = cli(repo, "forge", "read-issue", "7")
        assert fetched["issue"]["title"] == "Clean issue"

        # Run PR-mode task through Gitea PR create + CI check + SHA-locked merge
        cli(repo, "batch", "create", "release")
        submit(repo, task_id="gitea-pr-1", delivery_mode="pr", allowed_paths=["src/*.py"], batch_id="release")
        wt = Path(cli(repo, "preflight", "gitea-pr-1")["worktree_path"])
        (wt / "src/a.py").write_text("value = 42\n")
        git(wt, "commit", "-am", "Fix value for Gitea PR")
        head = git(wt, "rev-parse", "HEAD")
        state["pr_head"] = head
        (repo / ".babbage/inbox/gitea-pr-1_worker.json").write_text(json.dumps({
            "schema_version": "1.0", "task_id": "gitea-pr-1", "head_sha": head, "summary": "done", "changed_files": ["src/a.py"],
        }))
        cli(repo, "gate-worker", "gitea-pr-1")
        cli(repo, "next", "gitea-pr-1")
        (repo / ".babbage/inbox/gitea-pr-1_verifier.json").write_text(json.dumps({
            "schema_version": "1.0", "task_id": "gitea-pr-1", "reviewed_sha": head, "decision": "APPROVE", "summary": "ok",
        }))
        cli(repo, "gate-verifier", "gitea-pr-1")

        def brake_before_push(*args):
            cli(repo, "batch", "brake", "release")

        def unexpected_push(*args):
            pytest.fail("A braked batch must not push")

        with monkeypatch.context() as patch:
            patch.setattr(ctl.forge, "verify_push_destination", brake_before_push)
            patch.setattr(ctl.git_ops, "push_branch", unexpected_push)
            assert "braked" in cli(repo, "forge", "create-pr", "gitea-pr-1", succeeds=False)["error"]
        cli(repo, "batch", "resume", "release")

        find_publication = ctl.forge.find_publication

        def brake_before_create(*args):
            number = find_publication(*args)
            cli(repo, "batch", "brake", "release")
            return number

        with monkeypatch.context() as patch:
            patch.setattr(ctl.forge, "find_publication", brake_before_create)
            assert "braked" in cli(repo, "forge", "create-pr", "gitea-pr-1", "--no-push", succeeds=False)["error"]
        assert not state["prs"]
        cli(repo, "batch", "resume", "release")

        pr_res = cli(repo, "forge", "create-pr", "gitea-pr-1", "--no-push", "--base", "main")
        assert pr_res["pr"]["number"] == 12

        # Pending CI blocks approve
        ci_blocked = cli(repo, "approve", "gitea-pr-1", "--sha", head, succeeds=False)
        assert "not green" in ci_blocked["error"]

        state["ci_state"] = "success"
        state["count"] = 0
        assert "not green" in cli(repo, "approve", "gitea-pr-1", "--sha", head, succeeds=False)["error"]
        state["count"] = 2
        assert "CI record" in cli(repo, "approve", "gitea-pr-1", "--sha", head, succeeds=False)["error"]
        state["count"] = 1
        assert "recorded task PR" in cli(repo, "approve", "gitea-pr-1", "--sha", head, "--pr-number", "13", succeeds=False)["error"]
        state["prs"][12]["base"]["ref"] = "wrong-target"
        assert "branches" in cli(repo, "approve", "gitea-pr-1", "--sha", head, succeeds=False)["error"]
        assert wt.is_dir()
        state["prs"][12]["base"]["ref"] = "main"
        read_ci = ctl.forge.get_commit_status

        def brake_during_ci(cfg, sha):
            result = read_ci(cfg, sha)
            cli(repo, "batch", "brake", "release")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(ctl.forge, "get_commit_status", brake_during_ci)
            assert "braked" in cli(repo, "approve", "gitea-pr-1", "--sha", head, succeeds=False)["error"]
        assert not state["merged"]
        cli(repo, "batch", "resume", "release")
        merge_pr = ctl.forge.merge_pr

        def brake_during_merge(*args, **kwargs):
            blocked_brake = cli(repo, "batch", "brake", "release", succeeds=False)
            assert "Another command is operating" in blocked_brake["error"]
            return merge_pr(*args, **kwargs)

        monkeypatch.setattr(ctl.forge, "merge_pr", brake_during_merge)
        merged = cli(repo, "approve", "gitea-pr-1", "--sha", head)
        assert merged["state"] == "MERGED" and state["merged"] is True
        assert merged["merged_sha"] == "a" * 40

        retro = cli(repo, "retro")
        assert retro["total_tasks"] == 1
        assert retro["by_state"]["MERGED"] == 1
        assert retro["model_stats"]["mock-a-worker"]["passed"] >= 1
    finally:
        server.shutdown()
        server.server_close()


def test_gitea_token_requires_exact_origin(monkeypatch, tmp_path):
    sys.path.insert(0, str(PROJECT / "scripts"))
    from babbage_gate import forge

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("GITEA_TOKEN", "test-token")
    monkeypatch.setenv("GITEA_URL", "https://git.example.test")
    trusted = forge.ForgeConfig("gitea", "git.example.test", "acme", "demo", "https://git.example.test/api/v1")
    assert forge._gitea_token(trusted) == "test-token"
    unknown = forge.ForgeConfig("gitea", "git.example.test.evil.test", "acme", "demo", "https://git.example.test.evil.test/api/v1")
    with pytest.raises(ValueError, match="No Gitea API token bound"):
        forge._gitea_token(unknown)
    with pytest.raises(ValueError, match="HTTPS"):
        forge._gitea_token(forge.ForgeConfig("gitea", "git.example.test", "acme", "demo", "http://git.example.test/api/v1"))


def test_submit_defaults_to_pr_and_dual_review(repo):
    bad_ticket = repo / ".babbage/inbox/default-contract-bad.json"
    bad_ticket.write_text(json.dumps({
        "task_id": "default-contract-bad",
        "title": "Default contract missing second verifier",
        "description": "No delivery_mode or review_mode specified.",
        "worker_model": "mock-a-w",
        "verifier_model": "mock-b-v",
        "allowed_paths": ["src/*.py"],
    }))
    rejected = cli(repo, "submit", "--ticket", str(bad_ticket), succeeds=False)
    assert "review_mode=dual requires 2 verifier model(s), found 1" in rejected["error"]
    assert cli(repo, "status")["tasks"] == []

    ticket_path = repo / ".babbage/inbox/default-contract.json"
    ticket_path.write_text(json.dumps({
        "task_id": "default-contract-1",
        "title": "Default contract",
        "description": "No delivery_mode or review_mode specified.",
        "worker_model": "mock-a-w",
        "verifier_models": ["mock-b-v", "mock-c-v"],
        "allowed_paths": ["src/*.py"],
    }))
    submitted = cli(repo, "submit", "--ticket", str(ticket_path))
    assert submitted["delivery_mode"] == "pr"
    assert submitted["review_mode"] == "dual"


def test_paths_overlap_normalization_and_dir_glob():
    sys.path.insert(0, str(PROJECT / "scripts"))
    from babbage_gate import git_ops

    for a, b in (
        (["./src/a.py"], ["src/a.py"]),
        (["src/"], ["src/a.py"]),
        (["src/a/"], ["src/a/b.py"]),
        (["a/b/"], ["a/b/*.py"]),
        (["a/b"], ["a/b*/c.py"]),
        (["src/a*"], ["src/ab/c.py"]),
        (["."], ["src/a.py"]),
    ):
        assert git_ops.paths_overlap(a, b) is True, (a, b)
    for a, b in (
        (["src/*"], ["src2/*"]),
        (["src/*.py"], ["docs/*.md"]),
        (["src/a"], ["src/ab"]),
        (["src/foo/*.py"], ["src/bar/a.py"]),
    ):
        assert git_ops.paths_overlap(a, b) is False, (a, b)


def test_github_ci_skipped_and_failure_states(monkeypatch):
    sys.path.insert(0, str(PROJECT / "scripts"))
    from babbage_gate import forge

    sha = "b" * 40
    cfg = forge.ForgeConfig("github", "github.com", "acme", "demo", "https://api.github.com", required_ci=("build",))

    def fake_skipped(method, endpoint, payload=None):
        if "/status?" in endpoint:
            return {"sha": sha, "state": "success", "total_count": 0, "statuses": []}
        return {
            "total_count": 3,
            "check_runs": [
                {"id": 1, "head_sha": sha, "name": "build", "status": "completed", "conclusion": "success"},
                {"id": 2, "head_sha": sha, "name": "docs-only", "status": "completed", "conclusion": "skipped"},
                {"id": 3, "head_sha": sha, "name": "lint-note", "status": "completed", "conclusion": "neutral"},
            ],
        }

    monkeypatch.setattr(forge, "_gh_api", fake_skipped)
    assert forge.get_commit_status(cfg, sha)["state"] == "success"

    def fake_required_skipped(method, endpoint, payload=None):
        if "/status?" in endpoint:
            return {"sha": sha, "state": "success", "total_count": 0, "statuses": []}
        return {
            "total_count": 1,
            "check_runs": [
                {"id": 1, "head_sha": sha, "name": "build", "status": "completed", "conclusion": "skipped"},
            ],
        }

    monkeypatch.setattr(forge, "_gh_api", fake_required_skipped)
    assert forge.get_commit_status(cfg, sha)["state"] == "pending"

    def fake_status_failure(method, endpoint, payload=None):
        if "/check-runs?" in endpoint:
            return {"total_count": 0, "check_runs": []}
        return {
            "sha": sha, "state": "failure", "total_count": 1,
            "statuses": [{"id": 9, "context": "build", "state": "failure"}],
        }

    monkeypatch.setattr(forge, "_gh_api", fake_status_failure)
    failed = forge.get_commit_status(cfg, sha)
    assert failed["state"] == "failure" and failed["statuses"][0]["context"] == "build"


def test_pending_status_does_not_hide_paginated_check_failure(monkeypatch):
    sys.path.insert(0, str(PROJECT / "scripts"))
    from babbage_gate import forge

    sha = "b" * 40
    cfg = forge.ForgeConfig("github", "github.com", "acme", "demo", "https://api.github.com", required_ci=("build",))

    def api(method, endpoint):
        page = int(endpoint.split("page=")[-1])
        if "/status?" in endpoint:
            return {"sha": sha, "state": "pending", "total_count": 2, "statuses": [
                {"id": page, "context": f"legacy-{page}", "state": "pending"},
            ]}
        return {"total_count": 2, "check_runs": [
            {"id": page, "head_sha": sha, "name": f"check-{page}",
             "status": "completed", "conclusion": "success" if page == 1 else "failure"},
        ]}

    monkeypatch.setattr(forge, "_gh_api", api)
    result = forge.get_commit_status(cfg, sha)
    assert result["state"] == "failure"
    assert result["total"] == 4 and result["missing_required"] == ["build"]


def test_gitea_ssh_custom_port_allows_https_api_token(repo, tmp_path, monkeypatch):
    sys.path.insert(0, str(PROJECT / "scripts"))
    from babbage_gate import forge

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("GITEA_TOKEN", "ssh-port-token")
    monkeypatch.setenv("GITEA_URL", "https://gitea.example.test")
    git(repo, "remote", "add", "origin", "ssh://git@gitea.example.test:2222/acme/demo.git")
    cfg = forge.detect_forge(repo)
    assert cfg.remote_scheme == "ssh"
    assert cfg.api_base == "https://gitea.example.test/api/v1"
    assert forge._gitea_token(cfg) == "ssh-port-token"

    wrong_host = forge.ForgeConfig("gitea", "gitea.example.test:2222", "acme", "demo", "https://other.example.test/api/v1", remote_scheme="ssh")
    with pytest.raises(ValueError, match="HTTPS on the configured repository host"):
        forge._gitea_token(wrong_host)


def test_render_commands_respect_install_dir(repo, tmp_path, monkeypatch):
    sys.path.insert(0, str(PROJECT / "scripts"))
    from babbage_gate import render, schemas

    custom = tmp_path / "custom-gen2"
    launcher = custom / "bin/babbage-gen2-ctl"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/usr/bin/env bash\n")
    monkeypatch.setenv("BABBAGE_GEN2_INSTALL_DIR", str(custom))

    ticket = schemas.TicketSpec(
        task_id="render-cmd-1", title="Render", description="Desc",
        worker_model="mock-a-1", verifier_model="mock-b-1", allowed_paths=["src/*.py"],
    )
    task = {
        "task_id": "render-cmd-1", "task_kind": "CODE", "track": "backend",
        "delivery_mode": "local", "review_mode": "single", "state": "AWAITING_HUMAN",
        "worker_model": "mock-a-1", "base_sha": "a" * 40, "head_sha": "b" * 40,
        "retry_count": 0, "max_retries": 2, "escalation_reason": None, "last_feedback": None,
    }
    content = render.render_html_card(repo, task, ticket, {"changed_files": ["src/a.py"]}, None, "").read_text()
    assert str(launcher) in content
    assert "python3 scripts/ctl.py abort" not in content
    assert f"abort {task['task_id']}" in content


def test_explore_completes_and_removes_worktree(repo):
    submit(repo, task_id="explore-1", task_kind="EXPLORE", allowed_paths=[])
    pf = cli(repo, "preflight", "explore-1")
    wt = Path(pf["worktree_path"])
    (repo / ".babbage/inbox/explore-1_worker.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "explore-1", "head_sha": pf["base_sha"],
        "summary": "Read-only findings", "changed_files": [],
    }))
    done = cli(repo, "gate-worker", "explore-1")
    assert done["state"] == "COMPLETED" and done["passed"] is True
    assert not wt.exists()
    assert not git(repo, "branch", "--list", "babbage/explore-1")

    # Older completed rows retained the old path and branch after successful cleanup.
    with sqlite3.connect(repo / ".babbage/state.db") as conn:
        conn.execute(
            "UPDATE tasks SET worktree_path = ?, branch_name = ? WHERE task_id = ?",
            (str(wt), "babbage/explore-1", "explore-1"),
        )
    git(repo, "worktree", "add", "-b", "babbage/explore-1", str(wt), pf["base_sha"])
    assert cli(repo, "next", "explore-1")["action"] == "STOP"
    assert cli(repo, "gate-worker", "explore-1")["passed"]
    assert wt.is_dir()


def test_install_gen2_links_extra_skill_dirs(tmp_path):
    dest = tmp_path / "inst"
    skills = tmp_path / "skills"
    extra = tmp_path / "extra"
    extra.mkdir()
    env = {
        **os.environ,
        "BABBAGE_GEN2_INSTALL_DIR": str(dest),
        "BABBAGE_GEN2_SKILLS_DIR": str(skills),
        "BABBAGE_GEN2_EXTRA_SKILL_DIRS": str(extra),
    }
    subprocess.run([str(PROJECT / "scripts/install-gen2.sh")], env=env, check=True, capture_output=True)
    for name in ("babbage-gen2", "babbage-gen2-lite", "babbage-gen2-setup", "babbage-gen2-tickets", "babbage-gen2-retro", "babbage-gen2-cleanup"):
        assert (dest / name / "SKILL.md").is_file()
        assert (skills / name).is_symlink() and os.readlink(skills / name) == str(dest / name)
        assert (extra / name).is_symlink() and os.readlink(extra / name) == str(skills / name)

    clean_env = {key: value for key, value in env.items() if key != "BABBAGE_GEN2_INSTALL_DIR"}
    from html import unescape

    guide = (extra / "babbage-gen2/guide.html").read_text()
    command_block = guide.split('<pre id="commands">', 1)[1].split('"$CTL" --repo', 1)[0]
    guide_launcher = subprocess.check_output(
        ["bash", "-ec", unescape(command_block) + 'printf "%s" "$CTL"'],
        env=clean_env, text=True,
    )
    launcher = str(dest / "bin/babbage-gen2-ctl")
    assert guide_launcher == launcher

    card_command = subprocess.check_output(
        [sys.executable, "-c",
         'from pathlib import Path; from babbage_gate.render import abort_command; '
         'print(abort_command(Path("/repo"), {"task_id": "test"}))'],
        cwd=dest / "scripts", env=clean_env, text=True,
    )
    assert shlex.split(card_command)[0] == launcher


def test_install_gen2_links_kiro_skill_dir(tmp_path):
    home = tmp_path / "home"
    kiro_skills = home / ".kiro/skills"
    kiro_skills.mkdir(parents=True)
    env = {key: value for key, value in os.environ.items() if not key.startswith("BABBAGE_GEN2_")}
    env["HOME"] = str(home)
    dest = home / ".agents/babbage-gen2"
    hub = home / ".agents/skills"
    for _ in range(2):
        subprocess.run([str(PROJECT / "scripts/install-gen2.sh")], env=env, check=True, capture_output=True)
    for name in ("babbage-gen2", "babbage-gen2-lite", "babbage-gen2-setup", "babbage-gen2-tickets", "babbage-gen2-retro", "babbage-gen2-cleanup"):
        assert (hub / name).is_symlink() and os.readlink(hub / name) == str(dest / name)
        assert (kiro_skills / name).is_symlink() and os.readlink(kiro_skills / name) == str(hub / name)
        assert (kiro_skills / name / "SKILL.md").is_file()


@pytest.mark.parametrize("kind", ["EXPLORE", "RUNNER"])
def test_worker_cleanup_retries_without_discarding_changes(repo, monkeypatch, kind):
    sys.path.insert(0, str(PROJECT / "scripts"))
    import ctl

    submit(repo, task_kind=kind, allowed_paths=[])
    preflight = cli(repo, "preflight", TASK_ID)
    path = Path(preflight["worktree_path"])
    (repo / f".babbage/inbox/{TASK_ID}_worker.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": TASK_ID, "head_sha": preflight["base_sha"],
        "summary": "Completed", "changed_files": [],
    }))
    cleanup = ctl.git_ops.remove_read_only_worktree
    new_file = path / "new.pyc"

    def fail_with_new_file(*args):
        new_file.write_text("Preserve me")
        return cleanup(*args)

    with monkeypatch.context() as patch:
        patch.setattr(ctl.git_ops, "remove_read_only_worktree", fail_with_new_file)
        result = ctl.main(["--repo", str(repo), "gate-worker", TASK_ID])
        assert result == 1
    assert cli(repo, "next", TASK_ID)["action"] == "RETRY_WORKER_CLEANUP"
    assert cli(repo, "next-batch")["actions"][0]["action"] == "RETRY_WORKER_CLEANUP"
    assert "contains changes" in cli(repo, "gate-worker", TASK_ID, succeeds=False)["error"]
    assert new_file.read_text() == "Preserve me"
    new_file.unlink()
    assert cli(repo, "gate-worker", TASK_ID)["report"]["summary"] == "Completed"
    assert cli(repo, "gate-worker", TASK_ID)["passed"]
    assert not path.exists()
    assert cli(repo, "next", TASK_ID)["action"] == "STOP"
    with sqlite3.connect(repo / ".babbage/state.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs WHERE outcome = 'COMPLETED'").fetchone()[0] == 1


@pytest.mark.parametrize("kind", ["EXPLORE", "RUNNER"])
def test_read_only_worker_rejects_ignored_file_from_test_commands(repo, kind):
    submit(
        repo,
        task_id="ro-ignored",
        task_kind=kind,
        allowed_paths=[],
        test_commands=['python3 -c "open(\'tmp.pyc\', \'w\').write(\'x\')"'],
    )
    preflight = cli(repo, "preflight", "ro-ignored")
    (repo / ".babbage/inbox/ro-ignored_worker.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "ro-ignored", "head_sha": preflight["base_sha"],
        "summary": "Ran command", "changed_files": [],
    }))
    failed = cli(repo, "gate-worker", "ro-ignored", succeeds=False)
    assert "Working tree is not clean" in failed["error"]
    assert "tmp.pyc" in failed["error"]
    task = cli(repo, "status", "ro-ignored")["task"]
    assert task["state"] == "DISPATCHED"
    assert task["cleanup_pending"] == 0


def test_cleanup_pending_blocks_dependents_and_collisions(repo, monkeypatch):
    sys.path.insert(0, str(PROJECT / "scripts"))
    import ctl

    submit(repo, task_id="runner-1", task_kind="RUNNER", allowed_paths=[])
    submit(repo, task_id="dep-code", blocked_by=["runner-1"], allowed_paths=["src/a.py"])
    submit(repo, task_id="indep-code", allowed_paths=["src/b.py"])

    preflight = cli(repo, "preflight", "runner-1")
    path = Path(preflight["worktree_path"])
    (repo / ".babbage/inbox/runner-1_worker.json").write_text(json.dumps({
        "schema_version": "1.0", "task_id": "runner-1", "head_sha": preflight["base_sha"],
        "summary": "Done", "changed_files": [],
    }))
    cleanup = ctl.git_ops.remove_read_only_worktree
    extra = path / "temp.pyc"

    def fail_with_extra(*args):
        extra.write_text("hold")
        return cleanup(*args)

    with monkeypatch.context() as patch:
        patch.setattr(ctl.git_ops, "remove_read_only_worktree", fail_with_extra)
        assert ctl.main(["--repo", str(repo), "gate-worker", "runner-1"]) == 1

    batch = cli(repo, "next-batch")
    assert batch["active_count"] == 1
    assert [(a["task_id"], a["action"]) for a in batch["actions"]] == [("runner-1", "RETRY_WORKER_CLEANUP")]
    assert batch["blocked"] == [{"task_id": "dep-code", "blocked_by": ["runner-1"]}]
    assert batch["skipped_collision"] == ["indep-code"]

    dep_err = cli(repo, "preflight", "dep-code", succeeds=False)
    assert "Dependency is incomplete: runner-1" in dep_err["error"]
    indep_err = cli(repo, "preflight", "indep-code", succeeds=False)
    assert "Exclusive execution or paths overlap active task runner-1" in indep_err["error"]

    extra.unlink()
    assert cli(repo, "gate-worker", "runner-1")["passed"]
    batch_after = cli(repo, "next-batch")
    assert batch_after["active_count"] == 0
    assert batch_after["blocked"] == []
    assert batch_after["skipped_collision"] == []
    assert [(a["task_id"], a["action"]) for a in batch_after["actions"]] == [
        ("dep-code", "RUN_PREFLIGHT"),
        ("indep-code", "RUN_PREFLIGHT"),
    ]


LITE_TESTS = ["python3 src/a.py"]


def lite_launch(repo, thread, *, succeeds=True):
    launch = cli(repo, "next", TASK_ID)
    assert launch["action"] == "LAUNCH_WORKER_THREAD"
    payload = launch["payload"]
    cli(repo, "execution", TASK_ID, "--role", "worker", "--request-id", payload["client_request_id"],
        "--thread-id", thread, "--instance-id", "codex", succeeds=succeeds)
    return payload


def tower(repo, sha, decision, *, succeeds=True):
    return cli(repo, "gate-tower", TASK_ID, "--sha", sha, "--decision", decision,
               "--summary", "Check value and tests", succeeds=succeeds)


def test_lite_target_rework_accept_and_local_approval(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / "babbage/routing.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"default_delivery_mode": "pr", "slots": {"Code: Backend": [
        {"instance_id": "other", "model": "mock-a-worker"},
        {"instance_id": "codex", "model": "mock-a-pinned", "effort": "high"},
    ]}}))
    original = config.read_bytes()
    path = repo / ".babbage/inbox/lite.json"
    path.write_text(json.dumps(dict(task_id=TASK_ID, title="Lite", description="Change value",
                                    allowed_paths=["src/*.py"], test_commands=["python3 src/a.py"])))
    args = ("submit", "--ticket", str(path), "--review-mode", "lite")
    cli(repo, *args, "--delivery", "pr", succeeds=False)
    cli(repo, *args, "--worker-target", "wrong/mock-a-pinned", succeeds=False)
    result = cli(repo, *args, "--worker-target", "codex/mock-a-pinned")
    assert result["review_mode"] == "lite" and result["delivery_mode"] == "local"
    assert result["verifier_models"] == [] and original == config.read_bytes()
    wt = Path(cli(repo, "preflight", TASK_ID)["worktree_path"])
    cli(repo, "gate-worker", TASK_ID, succeeds=False)
    first = lite_launch(repo, "worker-one")
    assert first["model_selection"] == {"instanceId": "codex", "model": "mock-a-pinned",
                                        "options": {"reasoningEffort": "high"}}
    sha = worker_commit(repo, wt)
    cli(repo, "gate-worker", TASK_ID)
    action = cli(repo, "next", TASK_ID)
    assert action["action"] == "REVIEW_BY_TOWER" and "+value = 2" in action["payload"]["diff"]
    assert action["payload"]["test_commands"] == ["python3 src/a.py"]
    cli(repo, "gate-verifier", TASK_ID, succeeds=False)
    cli(repo, "approve", TASK_ID, "--sha", sha, succeeds=False)
    tower(repo, sha[:7], "accept", succeeds=False)
    assert tower(repo, sha, "reject")["state"] == "DISPATCHED"
    lite_launch(repo, "worker-one", succeeds=False)
    second = lite_launch(repo, "worker-two")
    assert second["client_request_id"] != first["client_request_id"]
    assert "Check value and tests" in Path(second["prompt_path"]).read_text()
    git(wt, "commit", "--allow-empty", "-m", "No change")
    handoff(repo, "worker", head_sha=git(wt, "rev-parse", "HEAD"), summary="noop", changed_files=["src/a.py"])
    assert "changes files" in cli(repo, "gate-worker", TASK_ID, succeeds=False)["error"]
    second = lite_launch(repo, "worker-three")
    (wt / "src/a.py").write_text("value = 3\n")
    git(wt, "commit", "-am", "Fix value")
    final = git(wt, "rev-parse", "HEAD")
    handoff(repo, "worker", head_sha=final, summary="Fix value", changed_files=["src/a.py"])
    cli(repo, "gate-worker", TASK_ID)
    assert cli(repo, "next", TASK_ID)["action"] == "REVIEW_BY_TOWER"
    tower(repo, sha, "accept", succeeds=False)
    (wt / "dirty").touch()
    tower(repo, final, "accept", succeeds=False)
    (wt / "dirty").unlink()
    assert tower(repo, final, "accept")["state"] == "AWAITING_HUMAN"
    assert cli(repo, "next", TASK_ID)["payload"]["approve_cmd"]
    git(repo, "remote", "add", "origin", "https://github.com/example/lite.git")
    assert "not ready for PR" in cli(repo, "forge", "create-pr", TASK_ID, succeeds=False)["error"]
    with sqlite3.connect(repo / ".babbage/state.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM artifacts WHERE stage='REVIEW_BY_TOWER'").fetchone()[0] == 2
    assert cli(repo, "approve", TASK_ID, "--sha", final)["state"] == "MERGED"
    assert not wt.exists() and (repo / "src/a.py").read_text() == "value = 3\n"


def test_lite_reject_limit_and_worker_guards(repo):
    wt = dispatch(repo, review_mode="lite", verifier_model="", max_retries=1, test_commands=LITE_TESTS)
    lite_launch(repo, "first")
    worker_commit(repo, wt, outside_scope=True)
    assert "Scope Guard" in cli(repo, "gate-worker", TASK_ID, succeeds=False)["error"]
    lite_launch(repo, "second")
    git(wt, "restore", "--source=HEAD~1", "README.md")
    git(wt, "commit", "-am", "Restore scope")
    sha = git(wt, "rev-parse", "HEAD")
    handoff(repo, "worker", head_sha=sha, summary="Fixed scope", changed_files=["src/a.py"])
    cli(repo, "gate-worker", TASK_ID)
    cli(repo, "next", TASK_ID)
    assert tower(repo, sha, "reject")["escalated"]
    assert cli(repo, "next", TASK_ID)["payload"]["approve_cmd"] is None
    cli(repo, "approve", TASK_ID, "--sha", sha, succeeds=False)


def test_dual_cannot_use_tower(repo):
    wt = dispatch(repo, review_mode="dual", verifier_models=["mock-b-v", "mock-c-v"])
    sha = worker_commit(repo, wt)
    cli(repo, "gate-worker", TASK_ID)
    assert len(cli(repo, "next", TASK_ID)["payload"]["verifiers"]) == 2
    tower(repo, sha, "accept", succeeds=False)
    cli(repo, "approve", TASK_ID, "--sha", sha, succeeds=False)


@pytest.mark.parametrize("options,reason", [
    ({"visual_evidence": True}, "Visual task requires"),
    ({"test_commands": ["python3 -c 'exit(1)'"]}, "Test command"),
])
def test_lite_worker_evidence_required(repo, options, reason):
    wt = dispatch(repo, review_mode="lite", verifier_model="", **{"test_commands": LITE_TESTS, **options})
    lite_launch(repo, "first")
    worker_commit(repo, wt)
    assert reason in cli(repo, "gate-worker", TASK_ID, succeeds=False)["error"]


@pytest.mark.parametrize("lite_first", [True, False])
def test_pr_publication_requires_published_base(repo, tmp_path, monkeypatch, lite_first):
    sys.path.insert(0, str(PROJECT / "scripts"))
    import ctl

    url = "https://github.com/example/publish.git"
    bare = tmp_path / "bare.git"
    git(repo, "init", "--bare", str(bare))
    git(repo, "remote", "add", "origin", url)
    git(repo, "config", f"url.{bare}.insteadOf", url)
    git(repo, "push", "origin", "main")
    published = git(repo, "rev-parse", "HEAD")
    if lite_first:
        wt = dispatch(repo, review_mode="lite", verifier_model="", test_commands=LITE_TESTS)
        lite_launch(repo, "lite-worker")
        lite_sha = worker_commit(repo, wt)
        cli(repo, "gate-worker", TASK_ID)
        cli(repo, "next", TASK_ID)
        tower(repo, lite_sha, "accept")
        cli(repo, "approve", TASK_ID, "--sha", lite_sha)

    submit(repo, task_id="next-pr", delivery_mode="pr", review_mode="dual",
           verifier_models=["mock-b-v", "mock-c-v"], allowed_paths=["docs/*"])
    wt = Path(cli(repo, "preflight", "next-pr")["worktree_path"])
    (wt / "docs").mkdir()
    (wt / "docs/x.md").write_text("x\n")
    git(wt, "add", ".")
    git(wt, "commit", "-m", "Normal change")
    head = git(wt, "rev-parse", "HEAD")
    report = {"schema_version": "1.0", "task_id": "next-pr"}
    inbox = repo / ".babbage/inbox"
    (inbox / "next-pr_worker.json").write_text(json.dumps(
        {**report, "head_sha": head, "summary": "s", "changed_files": ["docs/x.md"]}))
    cli(repo, "gate-worker", "next-pr")
    cli(repo, "next", "next-pr")
    for slot in (1, 2):
        (inbox / f"next-pr_verifier_{slot}.json").write_text(json.dumps(
            {**report, "reviewed_sha": head, "decision": "APPROVE", "summary": "ok", "slot": slot}))
        cli(repo, "gate-verifier", "next-pr", "--slot", str(slot))

    cfg = ctl.forge.ForgeConfig("github", "github.com", "example", "publish", "https://api.github.com")
    monkeypatch.setattr(ctl.forge, "detect_forge", lambda *a, **k: cfg)
    monkeypatch.setattr(ctl.forge, "verify_push_destination", lambda *a: None)
    monkeypatch.setattr(ctl.forge, "find_publication", lambda *a: None)

    def stop_after_push(*args, **kwargs):
        raise ValueError("stop after push")

    monkeypatch.setattr(ctl.forge, "create_pr", stop_after_push)
    create = ctl.parse_args(["--repo", str(repo), "forge", "create-pr", "next-pr"])
    with pytest.raises(ValueError, match="did not review" if lite_first else "stop after push"):
        ctl.run(create)
    refs = git(bare, "for-each-ref", "--format=%(refname)").split()
    assert ("refs/heads/babbage/next-pr" in refs) is (not lite_first)
    assert git(bare, "rev-parse", "main") == published


def test_lite_requires_tests_and_names_missing_target(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "babbage").mkdir()
    (tmp_path / "babbage/routing.json").write_text(json.dumps(
        {"slots": {"Code: Backend": [{"instance_id": "codex", "model": "mock-a-pinned"}]}}))
    path = repo / ".babbage/inbox/lite.json"
    ticket = dict(task_id=TASK_ID, title="Lite", description="d", allowed_paths=["src/*.py"])
    args = ("submit", "--ticket", str(path), "--review-mode", "lite")
    path.write_text(json.dumps(ticket))
    assert "test command" in cli(repo, *args, succeeds=False)["error"]
    path.write_text(json.dumps({**ticket, "test_commands": LITE_TESTS}))
    error = cli(repo, *args, "--worker-target", "codex/missing", succeeds=False)["error"]
    assert "codex/missing is not configured" in error


def test_lite_reject_works_on_dirty_tree_and_reaches_retro(repo):
    wt = dispatch(repo, review_mode="lite", verifier_model="", test_commands=LITE_TESTS)
    lite_launch(repo, "first")
    sha = worker_commit(repo, wt)
    cli(repo, "gate-worker", TASK_ID)
    cli(repo, "next", TASK_ID)
    (wt / ".coverage").write_text("artifact")
    tower(repo, sha, "accept", succeeds=False)
    assert tower(repo, sha, "reject")["state"] == "DISPATCHED"
    assert cli(repo, "retro")["model_stats"]["tower"]["rejected"] == 1
