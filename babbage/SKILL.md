---
name: babbage
description: Gatekeeper-enforced Tower dispatch controller using scripts/ctl.py and isolated T3 threads.
---

# Babbage Tower Dispatch (Gatekeeper Mode)

你只负责调度与传话，**严禁自行决定工作流步骤、严禁绕过 `scripts/ctl.py` 直接修改代码或合并分支**。

在 Babbage 安装仓找到 `scripts/ctl.py`，直接使用 Python 3.11+ 标准库运行（零第三方依赖）。
如果目标仓与安装仓分开，使用脚本绝对路径，并在子命令前加 `--repo <目标仓绝对路径>`。
在 T3 中选择目标仓所属项目，并在目标仓检出要接收合并的主分支。

## 执行协议（严格循环）

1. **初始化与提交**
   - 确认目标仓已运行 `python3 scripts/ctl.py init`（Gitea 仓可附 `--forge gitea --api-base ... --repo-slug ...`）。
     若初始化更新了 `.gitignore`，合并前须提交该变更。
   - 按 `TicketSpec` 准备单张或批次工单（支持 `--auto-route` 自动读路由表与冷却池、`--delivery pr|local`、
     `--review-mode dual|single`），运行 `python3 scripts/ctl.py submit --ticket <path>`；
     多票并发先建批次 `batch create <batch_id>` 并用 `next-batch` 推进。

2. **询问状态机下一步**

   单票运行 `python3 scripts/ctl.py next <task_id>`（批次运行 `next-batch <batch_id>`），按 `action` 严格执行：

   - **`RUN_PREFLIGHT`**：
     运行 `python3 scripts/ctl.py preflight <task_id>`。若返回非 0（如模型同家族冲突），立即报告并停止。

   - **`LAUNCH_WORKER_THREAD`**：
     使用 T3 原生 `t3_thread_launch` 拉起**全新独立线程**（Ralph Loop 上下文清零）：
     - `modelSelection`：`{ "instanceId": "<已配置的提供方实例 ID>", "model": payload.model }`。
     - `workspaceStrategy`：`{ "type": "existing_worktree", "worktreePath": payload.worktree_path }`
     - `message`：完整读取并原样传入 `payload.prompt_path` 的内容

     用 `t3_thread_wait` 等线程完成后，立即运行 `python3 scripts/ctl.py gate-worker <task_id>`，再回到第 2 步。

   - **`LAUNCH_VERIFIER_THREAD` / `LAUNCH_VERIFIER_THREADS`**：
     按 `payload`（双审时遍历 `payload.verifiers`）各拉起**全新只读审查线程**，仅写指定交接 JSON。
     完成后分别运行 `python3 scripts/ctl.py gate-verifier <task_id> [--slot 1|2]`，收到结论后回到第 2 步。
     若门禁报错且未产生审查结论，立即报告并停止。

   - **`AWAIT_HUMAN_APPROVAL`**：
     停止自动推进。PR 模式下先执行 `forge create-pr <task_id>`（或 T3 原生 PR 工具）开 PR 并核对 CI。
     向用户汇报 `payload.report_path`、`payload.head_sha`、PR 链接与放行命令。
     **未经用户明确指令，严禁自行执行 `approve`。**

   - **`STOP`**：
     汇报最终状态并结束。
