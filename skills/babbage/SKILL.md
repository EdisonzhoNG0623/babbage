---
name: babbage
description: Gatekeeper-enforced Tower dispatch controller using scripts/ctl.py and isolated T3 threads.
---

# Babbage Tower Dispatch (Gatekeeper Mode)

你只负责调度与传话，**严禁自行决定工作流步骤、严禁绕过 `scripts/ctl.py` 直接修改代码或合并分支**。

在 Babbage 安装仓找到 `scripts/ctl.py`，使用装有 Pydantic 2 的 Python 3.11+。
如果目标仓与安装仓分开，使用脚本绝对路径，并在子命令前加 `--repo <目标仓绝对路径>`。
在 T3 中选择目标仓所属项目，并在目标仓检出要接收合并的主分支。

## 执行协议（严格循环）

1. **初始化与提交**
   - 确认仓库已运行 `python3 scripts/ctl.py init`。若初始化更新了 `.gitignore`，合并前须提交该变更。
   - 将当前任务整理为 `TicketSpec` JSON，存入目标仓的 `.babbage/inbox/`。
     运行 `python3 scripts/ctl.py submit --ticket <path>`。字段见安装仓的 `scripts/babbage_gate/schemas.py`。

2. **询问状态机下一步**

   运行 `python3 scripts/ctl.py next <task_id>`，解析返回的 `action` 字段并严格执行：

   - **`RUN_PREFLIGHT`**：
     运行 `python3 scripts/ctl.py preflight <task_id>`。若返回非 0（如模型同家族冲突），立即向用户报告原因并停止。

   - **`LAUNCH_WORKER_THREAD`**：
     使用 T3 原生 `t3_thread_launch` 拉起**全新独立线程**（实现 Ralph Loop 上下文清零）：
     - `modelSelection`：使用 `{ "instanceId": "<已配置的提供方实例 ID>", "model": payload.model }`。模型不可用时报告并停止。
     - `workspaceStrategy`：`{ "type": "existing_worktree", "worktreePath": payload.worktree_path }`
     - `message`：完整读取并原样传入 `payload.prompt_path` 的内容

     调用 `t3_thread_wait` 等到该线程运行完成，立即运行 `python3 scripts/ctl.py gate-worker <task_id>`。门禁扣减重试额度或通过后，回到第 2 步。

   - **`LAUNCH_VERIFIER_THREAD`**：
     使用 T3 原生 `t3_thread_launch` 拉起**全新只读审查线程**。
     沿用 Worker 的参数映射，使用本次返回的 `payload`。审查线程仅写入指定的交接 JSON。
     调用 `t3_thread_wait` 等到该线程运行完成，立即运行 `python3 scripts/ctl.py gate-verifier <task_id>`。
     收到 `APPROVE` 或 `REJECT` 后回到第 2 步。门禁返回错误且未产生审查结论时，报告错误并停止。

   - **`AWAIT_HUMAN_APPROVAL`**：
     停止自动化循环。向用户汇报 `payload.report_path`（HTML 审查卡片路径）与 `payload.head_sha`。
     展示 `payload.approve_cmd`。**未经用户明确指令，严禁自行执行 `approve`。**

   - **`STOP`**：
     汇报最终状态并结束。
