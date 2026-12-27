from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any


HTTPS_REMOTE_RE = re.compile(r"^https?://(?:[^/@]+@)?([^/]+)/(.+?)(?:\.git)?/?$")
SSH_URL_RE = re.compile(r"^ssh://(?:[^/@]+@)?([^/]+)/(.+?)(?:\.git)?/?$")
SCP_REMOTE_RE = re.compile(r"^(?:[^/@]+@)?([^:]+):(.+?)(?:\.git)?/?$")


@dataclass(frozen=True)
class ForgeConfig:
    forge_type: str  # "github" | "gitea"
    host: str
    owner: str
    repo: str
    api_base: str
    token_env: str = "GITEA_TOKEN"
    required_ci: tuple[str, ...] = ()
    remote_scheme: str = "https"

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"


def _outbound_script() -> Path | None:
    root = Path(__file__).resolve().parents[2]
    candidate = root / "babbage" / "scripts" / "check-outbound.py"
    return candidate if candidate.is_file() else None


def check_outbound_text(text: str, *, label: str = "outbound") -> None:
    script = _outbound_script()
    if script is None:
        raise ValueError("Outbound checker is missing")
    if not text:
        return
    with NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".txt", delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(text)
            handle.close()
            proc = subprocess.run([sys.executable, str(script), str(tmp)], capture_output=True, text=True)
        finally:
            tmp.unlink(missing_ok=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise ValueError(f"Outbound check blocked {label}: {detail}")


def check_outbound_diff(repo_root: Path, base_sha: str, head_sha: str) -> None:
    script = _outbound_script()
    if script is None:
        raise ValueError("Outbound checker is missing")
    proc = subprocess.run(
        [sys.executable, str(script), "--repo", str(repo_root), "--diff", base_sha, head_sha],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise ValueError(f"Outbound diff check failed: {detail}")


def parse_remote_url(url: str) -> tuple[str, str, str, str]:
    raw = url.strip()
    for scheme, pattern in (("https", HTTPS_REMOTE_RE), ("ssh", SSH_URL_RE), ("ssh", SCP_REMOTE_RE)):
        match = pattern.match(raw)
        if match:
            actual_scheme = "http" if raw.startswith("http://") else scheme
            host = match.group(1).strip()
            path = match.group(2).strip().strip("/")
            parts = path.split("/")
            if len(parts) < 2:
                raise ValueError(f"Cannot parse owner/repo from remote URL: {url}")
            return actual_scheme, host, parts[-2], parts[-1]
    raise ValueError(f"Unsupported git remote URL format: {url}")


def _hostname(host: str) -> str:
    parsed = urllib.parse.urlsplit(f"//{host}")
    if not parsed.hostname:
        raise ValueError(f"Invalid forge host: {host}")
    return parsed.hostname.lower()


def _normalize_netloc(scheme: str, host: str) -> str:
    parsed = urllib.parse.urlsplit(f"{scheme}://{host}")
    if not parsed.hostname:
        raise ValueError(f"Invalid forge host: {host}")
    hostname = parsed.hostname.lower()
    if ":" in hostname:
        hostname = f"[{hostname}]"
    port = parsed.port
    default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    if port is None or port == default_port:
        return hostname
    return f"{hostname}:{port}"


def _load_repo_forge_config(repo_root: Path) -> dict[str, Any]:
    cfg_path = repo_root / ".babbage" / "config.json"
    if cfg_path.is_file() and not cfg_path.is_symlink():
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    return {}


def detect_forge(repo_root: Path, *, explicit_forge: str | None = None, remote_name: str = "origin") -> ForgeConfig:
    repo_cfg = _load_repo_forge_config(repo_root)
    proc = subprocess.run(
        ["git", "remote", "get-url", remote_name],
        cwd=repo_root, capture_output=True, text=True,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        scheme, host, owner, repo = parse_remote_url(proc.stdout.strip())
    elif repo_cfg.get("repo_slug") and repo_cfg.get("api_base"):
        parsed = urllib.parse.urlparse(str(repo_cfg["api_base"]))
        scheme = parsed.scheme or "https"
        host = parsed.netloc
        owner, repo = str(repo_cfg["repo_slug"]).split("/", 1)
    else:
        raise ValueError(f"Cannot detect forge: git remote {remote_name!r} is missing and .babbage/config.json has no api_base/repo_slug")

    forge_type = (explicit_forge or repo_cfg.get("forge") or "").strip().lower()
    if not forge_type:
        forge_type = "github" if host.lower() in {"github.com", "www.github.com"} else "gitea"
    if forge_type not in {"github", "gitea"}:
        raise ValueError(f"Unsupported forge type: {forge_type}")

    if repo_cfg.get("repo_slug"):
        owner, repo = str(repo_cfg["repo_slug"]).split("/", 1)
    if repo_cfg.get("api_base"):
        api_base = str(repo_cfg["api_base"]).rstrip("/")
    elif forge_type == "github":
        api_base = "https://api.github.com"
    else:
        api_scheme = "https" if scheme == "ssh" else scheme
        api_host = _hostname(host) if scheme == "ssh" else host
        env_url = os.environ.get("GITEA_URL", "").strip().rstrip("/")
        if env_url:
            env_scheme, env_netloc = _origin(env_url)
            env_matches = (_hostname(env_netloc) == _hostname(host)) if scheme == "ssh" else (env_netloc == _normalize_netloc(api_scheme, host))
            if env_matches:
                api_base = env_url if env_url.endswith("/api/v1") else f"{env_url}/api/v1"
            else:
                api_base = f"{api_scheme}://{api_host}/api/v1"
        else:
            api_base = f"{api_scheme}://{api_host}/api/v1"

    token_env = str(repo_cfg.get("token_env") or "GITEA_TOKEN").strip()
    if any(not re.fullmatch(r"[a-zA-Z0-9_.-]+", part) or part in {".", ".."} for part in (owner, repo)):
        raise ValueError("Invalid forge repository slug")
    if forge_type == "github" and (host.lower() != "github.com" or api_base != "https://api.github.com"):
        raise ValueError("The GitHub CLI adapter requires github.com")
    required = repo_cfg.get("required_ci", [])
    if not isinstance(required, list) or not all(isinstance(item, str) and item.strip() for item in required):
        raise ValueError("required_ci must be a list of non-empty CI contexts")
    return ForgeConfig(forge_type, host, owner, repo, api_base, token_env, tuple(dict.fromkeys(required)), scheme)


def verify_push_destination(cfg: ForgeConfig, repo_root: Path) -> None:
    proc = subprocess.run(
        ["git", "remote", "get-url", "--push", "--all", "origin"],
        cwd=repo_root, check=True, capture_output=True, text=True,
    )
    urls = proc.stdout.splitlines()
    if len(urls) != 1:
        raise ValueError("PR publication requires one origin push URL")
    _, host, owner, repo = parse_remote_url(urls[0])
    if host.lower() != cfg.host.lower() or (owner, repo) != (cfg.owner, cfg.repo):
        raise ValueError("Origin push destination differs from the configured forge repository")


def _read_tea_token(api_origin: tuple[str, str]) -> str | None:
    base = os.environ.get("XDG_CONFIG_HOME")
    tea_cfg = (Path(base) if base else Path.home() / ".config") / "tea" / "config.yml"
    if not tea_cfg.is_file() or tea_cfg.is_symlink():
        return None
    text = tea_cfg.read_text(encoding="utf-8", errors="ignore")
    # Minimal stdlib YAML-block scan for tea's logins list without external PyYAML.
    blocks = re.split(r"(?m)^\s*-\s+name:", text)[1:]
    for block in blocks:
        url_m = re.search(r"(?m)^\s*url:\s*['\"]?([^'\"\s]+)['\"]?", block)
        tok_m = re.search(r"(?m)^\s*token:\s*['\"]?([^'\"\s]+)['\"]?", block)
        if url_m and tok_m and _origin(url_m.group(1)) == api_origin:
            return tok_m.group(1).strip()
    return None


def _origin(url: str) -> tuple[str, str]:
    parsed = urllib.parse.urlsplit(url)
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Invalid forge API origin")
    scheme = parsed.scheme.lower()
    return scheme, _normalize_netloc(scheme, parsed.netloc)


def _gitea_token(cfg: ForgeConfig) -> str:
    origin = _origin(cfg.api_base)
    host_ok = (
        _hostname(origin[1]) == _hostname(cfg.host)
        if cfg.remote_scheme == "ssh"
        else origin[1] == _normalize_netloc("https", cfg.host)
    )
    if origin[0] != "https" or not host_ok:
        raise ValueError("Gitea API must use HTTPS on the configured repository host")
    bound_url = os.environ.get("GITEA_URL", "").strip()
    token = os.environ.get(cfg.token_env) if bound_url and _origin(bound_url) == origin else None
    token = token or _read_tea_token(origin)
    if not token:
        raise ValueError(f"No Gitea API token bound to {cfg.host}; configure GITEA_URL or tea")
    return token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _gitea_request(cfg: ForgeConfig, method: str, endpoint: str, payload: dict[str, Any] | None = None) -> Any:
    url = f"{cfg.api_base}/{endpoint.lstrip('/')}"
    token = _gitea_token(cfg)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise ValueError(f"Gitea API {method} {endpoint} failed ({exc.code}): {body}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"Gitea API network error on {endpoint}: {exc.reason}") from exc


def _gh_api(method: str, endpoint: str, payload: dict[str, Any] | None = None) -> Any:
    cmd = ["gh", "api", "--hostname", "github.com", endpoint, "-X", method]
    stdin_text = None
    if payload is not None:
        cmd.extend(["--input", "-"])
        stdin_text = json.dumps(payload, ensure_ascii=False)
    proc = subprocess.run(cmd, input=stdin_text, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ValueError((proc.stderr or proc.stdout).strip() or f"gh api {method} {endpoint} failed")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def read_issue(cfg: ForgeConfig, number: int) -> dict[str, Any]:
    ep = f"repos/{cfg.slug}/issues/{number}"
    data = _gitea_request(cfg, "GET", ep) if cfg.forge_type == "gitea" else _gh_api("GET", ep)
    return {
        "number": data.get("number", number),
        "title": data.get("title", ""),
        "body": data.get("body", ""),
        "state": data.get("state", ""),
        "url": data.get("html_url", ""),
        "labels": [lbl.get("name", "") for lbl in data.get("labels", []) if isinstance(lbl, dict)],
    }


def create_issue(cfg: ForgeConfig, title: str, body: str, *, labels: list[str] | None = None) -> dict[str, Any]:
    check_outbound_text(f"{title}\n\n{body}", label="issue")
    ep = f"repos/{cfg.slug}/issues"
    payload: dict[str, Any] = {"title": title, "body": body}
    if labels and cfg.forge_type == "github":
        payload["labels"] = labels
    data = _gitea_request(cfg, "POST", ep, payload) if cfg.forge_type == "gitea" else _gh_api("POST", ep, payload)
    return {"number": data.get("number"), "url": data.get("html_url", ""), "title": data.get("title", title)}


def comment_issue(cfg: ForgeConfig, number: int, body: str) -> dict[str, Any]:
    check_outbound_text(body, label="comment")
    ep = f"repos/{cfg.slug}/issues/{number}/comments"
    payload = {"body": body}
    data = _gitea_request(cfg, "POST", ep, payload) if cfg.forge_type == "gitea" else _gh_api("POST", ep, payload)
    return {"id": data.get("id"), "url": data.get("html_url", "")}


def create_pr(cfg: ForgeConfig, *, title: str, body: str, head: str, base: str) -> dict[str, Any]:
    check_outbound_text(f"{title}\n\n{body}", label="pull_request")
    ep = f"repos/{cfg.slug}/pulls"
    payload = {"title": title, "body": body, "head": head, "base": base}
    data = _gitea_request(cfg, "POST", ep, payload) if cfg.forge_type == "gitea" else _gh_api("POST", ep, payload)
    return {
        "number": data.get("number"),
        "url": data.get("html_url", ""),
        "head_sha": (data.get("head") or {}).get("sha", ""),
        "state": data.get("state", ""),
    }


def get_pr(cfg: ForgeConfig, number: int) -> dict[str, Any]:
    ep = f"repos/{cfg.slug}/pulls/{number}"
    data = _gitea_request(cfg, "GET", ep) if cfg.forge_type == "gitea" else _gh_api("GET", ep)
    return {
        "number": data.get("number"),
        "url": data.get("html_url", ""),
        "state": data.get("state", ""),
        "merged": data.get("merged") is True,
        "merge_sha": data.get("merge_commit_sha"),
        "head_ref": (data.get("head") or {}).get("ref"),
        "head_repo": ((data.get("head") or {}).get("repo") or {}).get("full_name"),
        "base_repo": ((data.get("base") or {}).get("repo") or {}).get("full_name"),
        "mergeable": data.get("mergeable"),
        "body": data.get("body") or "",
        "head_sha": (data.get("head") or {}).get("sha", ""),
        "base_ref": (data.get("base") or {}).get("ref", ""),
    }


def find_publication(cfg: ForgeConfig, marker: str) -> int | None:
    gitea = cfg.forge_type == "gitea"
    matches = set()
    for page in range(1, 101):
        page_size = "limit" if gitea else "per_page"
        endpoint = f"repos/{cfg.slug}/pulls?state=all&{page_size}=100&page={page}"
        rows = _gitea_request(cfg, "GET", endpoint) if gitea else _gh_api("GET", endpoint)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("Invalid pull request list response")
        for row in rows:
            if marker in (row.get("body") or "").splitlines():
                number = row.get("number")
                if type(number) is not int or number < 1:
                    raise ValueError("Invalid number for matching pull request")
                matches.add(number)
        if not rows:
            break
    else:
        raise ValueError("Pull request search exceeded its page limit")
    if len(matches) > 1:
        raise ValueError("Multiple PRs match this publication")
    return next(iter(matches), None)


def get_commit_status(cfg: ForgeConfig, sha: str) -> dict[str, Any]:
    if not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", sha):
        raise ValueError("CI requires a full commit SHA")
    ep = f"repos/{cfg.slug}/commits/{sha}"
    gitea = cfg.forge_type == "gitea"
    request = (lambda endpoint: _gitea_request(cfg, "GET", endpoint)) if gitea else (lambda endpoint: _gh_api("GET", endpoint))
    statuses = []
    combined_states = set()

    for resource, key, size in (("status", "statuses", "total_count"), ("check-runs", "check_runs", "total_count")):
        if gitea and resource == "check-runs":
            continue
        endpoint = f"{ep}/{resource}"
        collected = []
        expected = None
        seen = set()
        for page in range(1, 101):
            page_size = "limit" if gitea else "per_page"
            data = request(f"{endpoint}?{page_size}=100&page={page}")
            rows = data.get(key)
            total = data.get(size)
            if type(total) is not int or total < 0 or not isinstance(rows, list) or (expected is not None and total != expected):
                raise ValueError("Incomplete CI API response")
            expected = total
            if resource == "status":
                if data.get("sha") != sha:
                    raise ValueError("CI status SHA mismatch")
                if total:
                    combined_state = data.get("state")
                    combined_states.add(combined_state if isinstance(combined_state, str) else "pending")
            for row in rows:
                if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] in seen:
                    raise ValueError("Invalid or repeated CI record")
                seen.add(row["id"])
                if resource == "status":
                    context = row.get("context")
                    state = row.get("status", row.get("state"))
                else:
                    if row.get("head_sha") != sha:
                        raise ValueError("CI check run SHA mismatch")
                    context = row.get("name")
                    state = row.get("conclusion") if row.get("status") == "completed" else "pending"
                if not isinstance(context, str) or not context:
                    raise ValueError("CI record has no context")
                collected.append({"context": context, "state": state})
            if len(collected) == expected:
                break
            if not rows or len(collected) > expected:
                raise ValueError("Incomplete CI result set")
        else:
            raise ValueError("CI pagination exceeded limit")
        statuses.extend(collected)

    fail_states = {"failure", "error", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
    missing = sorted(set(cfg.required_ci) - {status["context"] for status in statuses})
    if combined_states & fail_states or any(status["state"] in fail_states for status in statuses):
        overall = "failure"
    elif (
        cfg.required_ci
        and combined_states <= {"success"}
        and not missing
        and all(
            status["state"] == "success"
            if status["context"] in cfg.required_ci
            else status["state"] in {"success", "neutral", "skipped"}
            for status in statuses
        )
    ):
        overall = "success"
    else:
        overall = "pending"
    return {
        "state": overall,
        "total": len(statuses),
        "statuses": statuses,
        "missing_required": missing,
        "registered": bool(cfg.required_ci),
    }


def verify_pr(cfg: ForgeConfig, pr: dict, number: int, *, expected_sha: str, head: str, base: str) -> None:
    if (
        pr["number"] != number or pr["head_sha"] != expected_sha or pr["head_ref"] != head
        or pr["base_ref"] != base or pr["head_repo"] != cfg.slug or pr["base_repo"] != cfg.slug
    ):
        raise ValueError(f"PR #{number} does not match the recorded repository, branches and SHA")


def merge_pr(cfg: ForgeConfig, number: int, *, expected_sha: str, head: str, base: str, method: str = "merge") -> dict[str, Any]:
    def read_verified():
        pr = get_pr(cfg, number)
        verify_pr(cfg, pr, number, expected_sha=expected_sha, head=head, base=base)
        return pr

    pr = read_verified()
    if not pr["merged"]:
        if pr["state"] != "open":
            raise ValueError(f"PR #{number} is not open")
        ep = f"repos/{cfg.slug}/pulls/{number}/merge"
        try:
            if cfg.forge_type == "gitea":
                _gitea_request(cfg, "POST", ep, {"Do": method, "head_commit_id": expected_sha})
            else:
                _gh_api("PUT", ep, {"sha": expected_sha, "merge_method": method})
        except (ValueError, OSError):
            pr = read_verified()
            if not pr["merged"]:
                raise
        else:
            pr = read_verified()
    merge_sha = pr["merge_sha"]
    if not pr["merged"] or not isinstance(merge_sha, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", merge_sha):
        raise ValueError(f"PR #{number} has no verified merge commit")
    return pr
