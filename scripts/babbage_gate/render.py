import html
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from .schemas import TicketSpec, VerifierReport, WorkerOutput, get_model_family


def inbox_path(repo_root: Path, task_id: str, role: str) -> Path:
    return repo_root / ".babbage" / "inbox" / f"{task_id}_{role}.json"


def report_path(repo_root: Path, task_id: str) -> Path:
    return repo_root / ".babbage" / "reports" / f"{task_id}.html"


def approve_command(task: dict) -> str:
    sha = task["head_sha"] or "''"
    return f"python3 scripts/ctl.py approve {task['task_id']} --sha {sha}"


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
    return f"""# {ticket.title}

任务 ID：{ticket.task_id}

{ticket.description}

## 允许改动的路径

{_json(ticket.allowed_paths)}
"""


def render_worker_prompt(repo_root: Path, task: dict, ticket: TicketSpec) -> Path:
    path = repo_root / ".babbage" / "prompts" / f"{ticket.task_id}_worker.md"
    content = _ticket(ticket) + f"""
## 测试命令

{_json(ticket.test_commands)}

## 交付要求

在当前 Worktree 完成改动，运行测试并执行 `git commit`。提交后确认工作区洁净。
将符合下列 WorkerOutput Schema 的 JSON 写入 `{inbox_path(repo_root, ticket.task_id, "worker")}`。
使用当前任务 ID、提交 SHA、摘要和实际改动的文件。

{_json(WorkerOutput.model_json_schema())}
"""
    if task["last_feedback"]:
        content += f"\n## 上一轮门禁/审查退回原因\n\n{task['last_feedback']}\n"
    return _write(path, content)


def render_verifier_prompt(
    repo_root: Path, task: dict, ticket: TicketSpec, worker_output: dict, diff_text: str,
) -> Path:
    path = repo_root / ".babbage" / "prompts" / f"{ticket.task_id}_verifier.md"
    content = _ticket(ticket) + f"""
## 交付要求

严禁修改或新增任何仓库文件。门禁会检查工作区洁净度和 HEAD 是否保持原样。
将符合下列 VerifierReport Schema 的 JSON 写入 `{inbox_path(repo_root, ticket.task_id, "verifier")}`。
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


def render_html_card(
    repo_root: Path, task: dict, ticket: TicketSpec, worker_output: dict | None,
    verifier_report: dict | None, diff_text: str,
) -> Path:
    overview = {
        "任务 ID": task["task_id"],
        "状态": task["state"],
        "Worker": f"{ticket.worker_model} ({get_model_family(ticket.worker_model)})",
        "Verifier": f"{ticket.verifier_model} ({get_model_family(ticket.verifier_model)})",
        "Base SHA": task["base_sha"],
        "Head SHA": task["head_sha"],
        "重试次数": f'{task["retry_count"]} / {task["max_retries"]}',
    }
    if task["escalation_reason"]:
        overview["升级原因"] = task["escalation_reason"]
    fields = "".join(f"<dt>{_escape(label)}</dt><dd>{_escape(value)}</dd>" for label, value in overview.items())
    if verifier_report:
        review = (
            f'<p><strong class="decision">{_escape(verifier_report["decision"])}</strong></p>'
            f'<p>{_escape(verifier_report["summary"])}</p>{_list(verifier_report["issues"])}'
        )
        issues_json = json.dumps(verifier_report["issues"], ensure_ascii=False)
        if task["last_feedback"] and task["last_feedback"] != issues_json:
            review += f'<pre>{_escape(task["last_feedback"])}</pre>'
    else:
        review = f'<pre>{_escape(task["last_feedback"])}</pre>'
    files = _list(worker_output["changed_files"] if worker_output else [])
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
<section><h2>Verifier 审查结论</h2>{review}</section>
<section><h2>代码变更</h2>{files}
<details><summary>Git diff</summary><pre>{_escape(diff_text)}</pre></details>
</section>
<section><h2>人工放行命令</h2>
<p>放行合并</p><pre>{_escape(approve_command(task))}</pre>
<p>中止丢弃</p><pre>{_escape(f'python3 scripts/ctl.py abort {task["task_id"]}')}</pre>
</section>
</main>
</html>
"""
    return _write(report_path(repo_root, ticket.task_id), content)
