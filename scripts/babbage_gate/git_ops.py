import fnmatch
import subprocess
from pathlib import Path

from .db import private_dir


def git(repo_path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo_path, check=True, capture_output=True,
        text=True, errors="surrogateescape",
    ).stdout


def get_head_sha(repo_path: Path) -> str:
    return git(repo_path, "rev-parse", "HEAD").strip()


def is_working_tree_clean(repo_path: Path) -> tuple[bool, str]:
    output = git(repo_path, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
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


def remove_worktree(repo_root: Path, worktree_path: str | None, branch_name: str | None) -> None:
    if worktree_path:
        try:
            git(repo_root, "worktree", "remove", "--force", worktree_path)
        except subprocess.CalledProcessError:
            entries = git(repo_root, "worktree", "list", "--porcelain", "-z").split("\0")
            if f"worktree {worktree_path}" in entries or Path(worktree_path).exists():
                raise
    if branch_name and branch_head(repo_root, branch_name) is not None:
        git(repo_root, "branch", "-D", branch_name)


def get_changed_files(worktree_path: Path, base_sha: str, head_sha: str) -> list[str]:
    # Report both ends of a rename so a move cannot hide a disallowed deletion.
    output = git(worktree_path, "diff", "--name-only", "--no-renames", "-z", f"{base_sha}..{head_sha}")
    return [path for path in output.split("\0") if path]


def check_scope_guard(changed_files: list[str], allowed_paths: list[str]) -> list[str]:
    violations = []
    for path in changed_files:
        top_level = path.partition("/")[0].lower()
        if (
            path.startswith("/") or ".." in path or top_level in {".git", ".babbage"}
            or not any(fnmatch.fnmatch(path, pattern) for pattern in allowed_paths)
        ):
            violations.append(path)
    return violations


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
