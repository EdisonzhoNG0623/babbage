from __future__ import annotations

import fnmatch
import os
import re
import stat
import subprocess
import time
import sys
from pathlib import Path

from .db import private_dir


def git(repo_path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo_path, check=True, capture_output=True,
        text=True, encoding="utf-8" if os.name == "nt" else None, errors="surrogateescape",
    ).stdout


def get_head_sha(repo_path: Path) -> str:
    return git(repo_path, "rev-parse", "HEAD").strip()


def current_branch(repo_path: Path) -> str:
    return git(repo_path, "symbolic-ref", "--short", "HEAD").strip()


def is_working_tree_clean(repo_path: Path, *, include_ignored: bool = False) -> tuple[bool, str]:
    args = ["status", "--porcelain", "--untracked-files=all"]
    if include_ignored:
        args.append("--ignored")
    args.append("--ignore-submodules=none")
    output = git(repo_path, *args)
    return not output, output


def branch_head(repo_root: Path, branch_name: str) -> str | None:
    try:
        return git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name}").strip()
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return None
        raise


def create_worktree(repo_root: Path, task_id: str, base_sha: str) -> tuple[Path, str]:
    repo_root = repo_root.resolve()
    directory = repo_root / ".babbage" / "worktrees" / task_id
    worktree_path = directory.resolve()
    branch_name = f"babbage/{task_id}"
    if directory != worktree_path or directory.exists():
        raise ValueError(f"Worktree path already exists or is a symlink: {directory}")
    if branch_head(repo_root, branch_name) is not None:
        raise ValueError(f"Worktree branch already exists: {branch_name}")

    private_dir(directory)
    try:
        git(repo_root, "worktree", "add", "-b", branch_name, str(worktree_path), base_sha)
    except subprocess.CalledProcessError:
        if directory.exists() and not any(directory.iterdir()):
            directory.rmdir()
        remove_worktree(repo_root, str(worktree_path), branch_name)
        raise
    directory.chmod(0o700)
    return worktree_path, branch_name


def _worktree_entry(field: str, path: Path, *, windows: bool = os.name == "nt") -> bool:
    if not field.startswith("worktree "):
        return False
    actual, expected = field[len("worktree "):], str(path)
    # Git for Windows emits UTF-8 paths with forward slashes. Never collapse
    # dot segments, resolve aliases, or fold case in case-sensitive directories.
    if windows:
        actual, expected = actual.replace("\\", "/"), expected.replace("\\", "/")
    return actual == expected


def _worktree_fields(repo_root: Path) -> str:
    raw = subprocess.run(
        ["git", "worktree", "list", "--porcelain", "-z"],
        cwd=repo_root, check=True, capture_output=True,
    ).stdout
    return raw.decode("utf-8", "surrogateescape") if os.name == "nt" else os.fsdecode(raw)


def remove_worktree(repo_root: Path, worktree_path: str | None, branch_name: str | None) -> None:
    if worktree_path:
        try:
            git(repo_root, "worktree", "remove", worktree_path)
        except subprocess.CalledProcessError:
            entries = _worktree_fields(repo_root).split("\0")
            if any(_worktree_entry(field, Path(worktree_path)) for field in entries) or Path(worktree_path).exists():
                raise
    if branch_name and branch_head(repo_root, branch_name) is not None:
        git(repo_root, "branch", "-D", branch_name)


_WINDOWS = os.name == "nt"


def _directory_identity(repo: Path, path: Path) -> tuple:
    # lstat every component below the canonical repository root. Reject
    # junctions and other reparse points, even when they resolve in place.
    ids = []
    for directory in (repo, repo / ".babbage", path.parent, path):
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or not info.st_ino
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(f"Unsafe task directory: {directory}")
        ids.append((info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", None)))
    if path.resolve(strict=True) != path:
        raise ValueError(f"Redirected task directory: {path}")
    return tuple(ids)


def _retry_empty_directory(repo: Path, path: Path, branch: str, sha: str, identity: tuple) -> None:
    for delay in (0.1, 0.2, 0.4, 0.8, 1.0):
        time.sleep(delay)
        entries = _worktree_fields(repo)
        fields = entries.split("\0")
        if (not entries.startswith("worktree ") or not entries.endswith("\0\0")
                or any(_worktree_entry(field, path) for field in fields)
                or f"branch refs/heads/{branch}" in fields or branch_head(repo, branch) != sha):
            raise ValueError(f"Unexpected Git state after worktree removal: {path}")
        if (_directory_identity(repo, path) != identity or any(path.iterdir())
                or _directory_identity(repo, path) != identity):
            raise ValueError(f"Changed or nonempty task directory: {path}")
        try:
            path.rmdir()
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32):
                raise
    raise ValueError(f"Task directory still busy after Git exit 255: {path}")


def remove_read_only_worktree(repo_root: Path, path: Path, branch: str, expected_sha: str) -> None:
    if path != repo_root.resolve() / ".babbage" / "worktrees" / path.name or path.resolve() != path or path.is_symlink():
        raise ValueError(f"Invalid task path: {path}")
    if branch != f"babbage/{path.name}":
        raise ValueError(f"Invalid task branch: {branch}")
    entries = _worktree_fields(repo_root)
    records = [record.split("\0") for record in entries.strip("\0").split("\0\0")]
    branch_ref = f"refs/heads/{branch}"
    if branch_head(repo_root, branch) not in {None, expected_sha}:
        raise ValueError(f"Task branch has moved: {branch}")
    for record in records:
        if _worktree_entry(record[0], path):
            if f"branch {branch_ref}" not in record or f"HEAD {expected_sha}" not in record:
                raise ValueError(f"Task worktree has moved: {path}")
            identity = None
            if path.exists():
                if _WINDOWS:
                    identity = _directory_identity(repo_root, path)
                clean, _ = is_working_tree_clean(path, include_ignored=True)
                if not clean:
                    raise ValueError(f"Task worktree contains changes: {path}")
            if identity is not None:
                if (branch_head(repo_root, branch) != expected_sha or get_head_sha(path) != expected_sha
                        or current_branch(path) != branch or _directory_identity(repo_root, path) != identity):
                    raise ValueError(f"Changed task worktree: {path}")
            try:
                git(repo_root, "worktree", "remove", str(path))
            except subprocess.CalledProcessError as exc:
                if identity is None or exc.returncode != 255:
                    raise
                _retry_empty_directory(repo_root, path, branch, expected_sha, identity)
                print(f"Recovered Git exit 255 for empty task directory: {path}", file=sys.stderr)
            break
    else:
        if path.exists():
            raise ValueError(f"Task worktree is no longer registered: {path}")

    if branch_head(repo_root, branch) is not None:
        entries = _worktree_fields(repo_root)
        if f"branch {branch_ref}" in entries.split("\0"):
            raise ValueError(f"Task branch is checked out: {branch}")
        git(repo_root, "update-ref", "--no-deref", "-d", branch_ref, expected_sha)


def get_changed_files(worktree_path: Path, base_sha: str, head_sha: str) -> list[str]:
    # Report both ends of a rename so a move cannot hide a disallowed deletion.
    output = git(worktree_path, "diff", "--name-only", "--no-renames", "-z", f"{base_sha}..{head_sha}")
    return [path for path in output.split("\0") if path]


def _matches_pattern(path: str, pattern: str) -> bool:
    norm = pattern.rstrip("/")
    return fnmatch.fnmatch(path, pattern) or path == norm or path.startswith(norm + "/")


def check_scope_guard(
    changed_files: list[str],
    allowed_paths: list[str],
    exclusions: list[str] | None = None,
) -> list[str]:
    violations = []
    excluded = exclusions or []
    for path in changed_files:
        top_level = path.partition("/")[0].lower()
        if (
            path.startswith("/") or ".." in path or top_level in {".git", ".babbage"}
            or any(_matches_pattern(path, pattern) for pattern in excluded)
            or not any(fnmatch.fnmatch(path, pattern) for pattern in allowed_paths)
        ):
            violations.append(path)
    return violations


def is_deletion_only(worktree_path: Path, base_sha: str, head_sha: str) -> bool:
    common = ("--ignore-submodules=none", "--no-relative", "--no-renames", "--no-ext-diff", "--no-textconv", "-z", base_sha, head_sha, "--")

    def records(fmt: str) -> list[bytes]:
        proc = subprocess.run(
            ["git", "diff", fmt, *common],
            cwd=worktree_path, check=True, capture_output=True,
        )
        return proc.stdout.split(b"\0")[:-1]

    raw, stats = records("--raw"), records("--numstat")
    if not stats or len(raw) != 2 * len(stats):
        return False
    for meta, name, stat in zip(raw[::2], raw[1::2], stats):
        old_mode, new_mode, _, _, status = meta[1:].split()
        added, removed, path = stat.split(b"\t", 2)
        if path != name:
            return False
        if added != b"0" or not removed.isdigit():
            return False
        if status != b"D" and not (status == b"M" and old_mode == new_mode and int(removed) > 0):
            return False
    return True


def _normalize_pattern(pattern: str) -> str:
    cleaned = pattern.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = re.sub(r"/+", "/", cleaned)
    return cleaned.rstrip("/")


def _pattern_prefix(pattern: str) -> str:
    for idx, ch in enumerate(pattern):
        if ch in "*?[":
            return pattern[:idx]
    return pattern


def _dir_matches_glob(directory: str, glob_pattern: str) -> bool:
    dir_parts = directory.split("/")
    glob_parts = glob_pattern.split("/")
    if len(dir_parts) < len(glob_parts):
        return all(fnmatch.fnmatch(ds, gs) for ds, gs in zip(dir_parts, glob_parts))
    return False


def paths_overlap(paths_a: list[str], paths_b: list[str]) -> bool:
    for raw_a in paths_a:
        a = _normalize_pattern(raw_a)
        pa = _pattern_prefix(a)
        a_is_glob = pa != a
        for raw_b in paths_b:
            b = _normalize_pattern(raw_b)
            if not a or a == "." or not b or b == ".":
                return True
            pb = _pattern_prefix(b)
            b_is_glob = pb != b
            if a == b or fnmatch.fnmatch(a, b) or fnmatch.fnmatch(b, a):
                return True
            if a_is_glob and b_is_glob:
                # Two globs may intersect without matching each other's text.
                # Preserve the slash in src/* so it cannot block src2/*.
                if pa.startswith(pb) or pb.startswith(pa):
                    return True
            elif not a_is_glob and b_is_glob:
                if _dir_matches_glob(a, b) or a.startswith(pb + "/"):
                    return True
            elif a_is_glob and not b_is_glob:
                if _dir_matches_glob(b, a) or b.startswith(pa + "/"):
                    return True
            if pa.startswith(pb + "/") or pb.startswith(pa + "/"):
                return True
    return False


def check_pr_budget(repo_root: Path, base_sha: str, head_sha: str) -> tuple[bool, str]:
    script = Path(__file__).resolve().parents[2] / "babbage" / "scripts" / "check-pr-budget.py"
    if not script.is_file():
        return False, "PR budget checker is missing"
    proc = subprocess.run(
        [sys.executable, str(script), "--repo", str(repo_root), "--mode", "enforce", base_sha, head_sha],
        capture_output=True, text=True,
    )
    output = (proc.stdout + "\n" + proc.stderr).strip()
    return proc.returncode == 0, output


def push_branch(repo_root: Path, branch_name: str, sha: str, remote_name: str = "origin") -> None:
    git(repo_root, "push", remote_name, f"{sha}:refs/heads/{branch_name}")


def remote_branch_head(repo_root: Path, branch_name: str, remote_name: str = "origin") -> str | None:
    ref = f"refs/heads/{branch_name}"
    rows = git(repo_root, "ls-remote", "--refs", remote_name, ref).splitlines()
    if len(rows) == 1 and rows[0].endswith(f"\t{ref}"):
        return rows[0].split("\t", 1)[0]
    return None


def require_published_base(repo_root: Path, base_sha: str, base_branch: str, remote_name: str = "origin") -> None:
    """A PR may only add the reviewed base_sha..head range to the remote base branch."""
    tip = remote_branch_head(repo_root, base_branch, remote_name)
    if tip and tip != base_sha:
        try:
            git(repo_root, "cat-file", "-e", f"{tip}^{{commit}}")
        except subprocess.CalledProcessError:
            git(repo_root, "fetch", "--quiet", "--no-tags", remote_name, f"refs/heads/{base_branch}")
    if not tip or not is_ancestor(repo_root, base_sha, tip):
        raise ValueError(
            f"Task base {base_sha} is not on {remote_name}/{base_branch}: publishing would include "
            "local commits (such as Lite) that this PR did not review"
        )


def get_diff_text(worktree_path: Path, base_sha: str, head_sha: str, max_chars: int = 30000) -> str:
    output = git(worktree_path, "diff", "--no-ext-diff", "--no-textconv", f"{base_sha}..{head_sha}")
    if len(output) > max_chars:
        return output[:max_chars] + "\n...[DIFF TRUNCATED]"
    return output


def is_ancestor(repo_path: Path, ancestor: str, descendant: str) -> bool:
    try:
        git(repo_path, "merge-base", "--is-ancestor", ancestor, descendant)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return False
        raise
    return True


def merge_branch(repo_root: Path, branch_name: str) -> str:
    git(repo_root, "symbolic-ref", "--quiet", "HEAD")
    if merge_in_progress(repo_root):
        raise ValueError("Finish the existing merge before approving a task")
    try:
        git(repo_root, "merge", "--ff-only", branch_name)
    except subprocess.CalledProcessError:
        try:
            git(repo_root, "merge", "--no-edit", branch_name)
        except subprocess.CalledProcessError:
            if merge_in_progress(repo_root):
                git(repo_root, "merge", "--abort")
            raise
    return get_head_sha(repo_root)


def merge_in_progress(repo_root: Path) -> bool:
    try:
        git(repo_root, "rev-parse", "--verify", "--quiet", "MERGE_HEAD")
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return False
        raise
    return True
