from __future__ import annotations

import html
import json
import os
import shlex
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from .schemas import TicketSpec, VerifierReport, WorkerOutput, get_model_family


def inbox_path(repo_root: Path, task_id: str, role: str, slot: int | None = None) -> Path:
    suffix = f"{role}_{slot}" if slot is not None else role
    return repo_root / ".babbage" / "inbox" / f"{task_id}_{suffix}.json"


def report_path(repo_root: Path, task_id: str) -> Path:
    return repo_root / ".babbage" / "reports" / f"{task_id}.html"


def _ctl_command(repo: Path, *args: str) -> str:
    ctl_script = Path(__file__).resolve().parents[1] / "ctl.py"
    argv = [sys.executable, "-B", "-X", "utf8", str(ctl_script), "--repo", str(repo), *args]
    if os.name == "nt":
        return "& " + " ".join("'" + a.replace("'", "''") + "'" for a in argv)
    override = os.environ.get("BABBAGE_GEN2_INSTALL_DIR")
    roots = [Path(override).resolve()] if override else []
    for root in [*roots, ctl_script.parents[1]]:
        launcher = root / "bin/babbage-gen2-ctl"
        if launcher.is_file():
            return shlex.join([str(launcher), "--repo", str(repo), *args])
    return shlex.join(argv)


def approve_command(repo: Path, task: dict) -> str | None:
    if not task["head_sha"] or task["escalation_reason"]:
        return None
    return _ctl_command(repo, "approve", task["task_id"], "--sha", task["head_sha"])


def abort_command(repo: Path, task: dict) -> str:
    return _ctl_command(repo, "abort", task["task_id"])


def _write(path: Path, content: str) -> Path:
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", errors="backslashreplace", dir=path.parent, delete=False,
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _ticket(ticket: TicketSpec) -> str:
    extra = ""
    if ticket.exclusions:
        extra += f"\n## 禁止改动的路径（Exclusions）\n\n{_json(ticket.exclusions)}\n"
    return f"""# {ticket.title}

任务 ID：{ticket.task_id}
类型：{ticket.task_kind} · 轨道：{ticket.track} · 交付：{ticket.delivery_mode}

{ticket.description}

## 允许改动的路径

{_json(ticket.allowed_paths)}
{extra}"""


def render_worker_prompt(repo_root: Path, task: dict, ticket: TicketSpec) -> Path:
    path = repo_root / ".babbage" / "prompts" / f"{ticket.task_id}_worker.md"
    rules = []
    if ticket.task_kind == "SWEEPER":
        rules.append("本任务为清扫车（SWEEPER）：严格只删不增（+0 新增行），禁止改文件权限或新增内容。")
    elif ticket.task_kind in {"EXPLORE", "RUNNER"}:
        rules.append(f"本任务为只读/执行模式（{ticket.task_kind}）：严禁修改仓库代码，保持工作区洁净与 HEAD 不变，head_sha 填当前 base_sha。")
        rules.append("执行 Python 测试时设置 `PYTHONDONTWRITEBYTECODE=1`，运行 pytest 时用 `-o cache_dir=<工作区外的临时目录>`，测试结束后清理这次创建的临时目录。")
    else:
        rules.append("在当前 Worktree 完成改动，运行测试并执行 `git commit`。提交后确认工作区洁净。")
    if ticket.visual_evidence:
        rules.append("本任务需要视觉实证：在交接 JSON 中附带 `before_screenshot` 与 `after_screenshot` 本地 PNG 路径。")

    content = _ticket(ticket) + f"""
## 测试命令

{_json(ticket.test_commands)}

## 交付要求

{" ".join(rules)}
将符合下列 WorkerOutput Schema 的 JSON 写入 `{inbox_path(repo_root, ticket.task_id, "worker")}`。
使用当前任务 ID、提交 SHA、摘要和实际改动的文件。

{_json(WorkerOutput.model_json_schema())}
"""
    if task["last_feedback"]:
        content += f"\n## 上一轮门禁/审查退回原因\n\n{task['last_feedback']}\n"
    return _write(path, content)


def render_verifier_prompt(
    repo_root: Path, task: dict, ticket: TicketSpec, worker_output: dict, diff_text: str,
    *, slot: int | None = None,
) -> Path:
    suffix = f"verifier_{slot}" if slot is not None else "verifier"
    path = repo_root / ".babbage" / "prompts" / f"{ticket.task_id}_{suffix}.md"
    slot_note = f"当前为双审槽位 `slot = {slot}`，请在 JSON 中写入 `\"slot\": {slot}`。" if slot is not None else ""
    content = _ticket(ticket) + f"""
## 交付要求

严禁修改或新增任何仓库文件。门禁会检查工作区洁净度、HEAD 与任务分支指针是否保持原样。
{slot_note}
将符合下列 VerifierReport Schema 的 JSON 写入 `{inbox_path(repo_root, ticket.task_id, "verifier", slot=slot)}`。
`reviewed_sha` 必须等于 `{task["head_sha"]}`。选择 `REJECT` 时，`issues` 至少包含一项。

{_json(VerifierReport.model_json_schema())}

## Worker 交接

{_json(worker_output)}

## Git diff

{diff_text}
"""
    return _write(path, content)


def _escape(value) -> str:
    return html.escape(str(value) if value is not None else "—")


def _list(items: list[str]) -> str:
    return "<ul>" + "".join(f"<li>{_escape(item)}</li>" for item in items) + "</ul>"


def _safe_family(model: str, overrides: dict[str, str] | None = None) -> str:
    if not model:
        return "—"
    try:
        return get_model_family(model, overrides)
    except ValueError:
        return "custom"


def render_html_card(
    repo_root: Path, task: dict, ticket: TicketSpec, worker_output: dict | None,
    verifier_report: dict | None, diff_text: str,
    *, reviews: list[dict] | None = None, visual_compare_path: Path | None = None,
    family_overrides: dict[str, str] | None = None,
) -> Path:
    verifiers = ticket.effective_verifiers()
    verifier_label = ", ".join(f"{m} ({_safe_family(m, family_overrides)})" for m in verifiers) if verifiers else "—"
    overview = {
        "任务 ID": task["task_id"],
        "类型 / 轨道": f'{task.get("task_kind", ticket.task_kind)} / {task.get("track", ticket.track)}',
        "交付 / 审查": f'{task.get("delivery_mode", ticket.delivery_mode)} / {task.get("review_mode", ticket.effective_review_mode())}',
        "状态": task["state"],
        "Worker": f"{task['worker_model']} ({_safe_family(task['worker_model'], family_overrides)})",
        "Verifier": verifier_label,
        "Base SHA": task["base_sha"],
        "Head SHA": task["head_sha"],
        "重试次数": f'{task["retry_count"]} / {task["max_retries"]}',
    }
    if task.get("pr_url"):
        overview["PR"] = task["pr_url"]
    if task["escalation_reason"]:
        overview["升级原因"] = task["escalation_reason"]
    fields = "".join(f"<dt>{_escape(label)}</dt><dd>{_escape(value)}</dd>" for label, value in overview.items())

    if reviews and len(reviews) > 1:
        parts = []
        for rev in reviews:
            parts.append(
                f'<div><p><strong class="decision">Slot {rev["slot"]}: {_escape(rev["decision"])}</strong> '
                f'<span>({_escape(rev["verifier_model"])})</span></p>'
                f'<p>{_escape(rev["summary"])}</p>{_list(rev.get("issues", []))}</div>'
            )
        review = "".join(parts)
    elif verifier_report:
        review = (
            f'<p><strong class="decision">{_escape(verifier_report["decision"])}</strong></p>'
            f'<p>{_escape(verifier_report["summary"])}</p>{_list(verifier_report["issues"])}'
        )
        issues_json = json.dumps(verifier_report["issues"], ensure_ascii=False)
        if task["last_feedback"] and task["last_feedback"] != issues_json:
            review += f'<pre>{_escape(task["last_feedback"])}</pre>'
    else:
        review = f'<pre>{_escape(task["last_feedback"])}</pre>'

    visual_section = ""
    if visual_compare_path and visual_compare_path.is_file():
        visual_section = f'<section><h2>视觉前后对比</h2><p>对比图：<code>{_escape(visual_compare_path)}</code></p></section>'

    files = _list(worker_output["changed_files"] if worker_output else [])
    command = approve_command(repo_root, task)
    approve_block = (
        f'<p>放行合并</p><pre>{_escape(command)}</pre>' if command
        else '<p>当前无法签发合并命令，请查看门禁状态。</p>'
    )
    content = f"""<!doctype html>
<html lang="zh">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_escape(ticket.title)}</title>
<style>
body {{ max-width: 62rem; margin: 2rem auto; padding: 0 1rem; color: #17252f; font: 1rem/1.5 system-ui, sans-serif; }}
section {{ border-top: 1px solid #d5dee4; padding: 0.8rem 0; }}
dl {{ display: grid; grid-template-columns: auto 1fr; gap: .3rem 1rem; }}
dd {{ margin: 0; overflow-wrap: anywhere; }}
pre {{ overflow: auto; padding: 1rem; background: #f0f3f5; }}
.decision {{ padding: .2rem .55rem; background: #e4edf3; border-radius: .25rem; }}
</style>
<main>
<h1>{_escape(ticket.title)}</h1>
<section><h2>任务概览</h2><dl>{fields}</dl></section>
<section><h2>{"Tower" if ticket.review_mode == "lite" else "Verifier"} 审查结论</h2>{review}</section>
{visual_section}
<section><h2>代码变更</h2>{files}
<details><summary>Git diff</summary><pre>{_escape(diff_text)}</pre></details>
</section>
<section><h2>人工放行命令</h2>
{approve_block}
<p>中止丢弃</p><pre>{_escape(abort_command(repo_root, task))}</pre>
</section>
</main>
</html>
"""
    return _write(report_path(repo_root, ticket.task_id), content)
