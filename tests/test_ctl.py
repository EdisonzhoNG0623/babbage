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
