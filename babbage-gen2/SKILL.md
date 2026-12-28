---
name: babbage-gen2
description: Dispatch Gen2 with dual review and PR gates by default, or local Lite review by Tower.
---

# Babbage Gen2 Dispatch

你按控制器指令调度，Lite 由你（Tower）审查，**严禁自行决定工作流步骤、严禁绕过 `ctl.py` 直接改代码或合并分支/PR**。
需要 Git worktree 和 Python 3.11+（含 sqlite3）。从本技能目录运行 launch.py。它优先使用
`BABBAGE_GEN2_INSTALL_DIR` 指定的绝对安装根，否则跟随链接查找同仓安装、`_runtime/babbage-gen2`
和用户目录下的 `.local/edz-share/repo/_runtime/babbage-gen2`。显式指定的位置无效时停止。
下文 "$CTL" 表示完整调用前缀，路径作为单个参数，保留 `-B`。

- Linux / macOS：`python3 -B -X utf8 "$skill_dir/launch.py"`，也可用安装根的 `bin/babbage-gen2-ctl`。
- Windows PowerShell：`& py -3 -B -X utf8 "$skill_dir\launch.py"`，无需 Bash。

所有命令均在子命令前加 `--repo <目标仓绝对路径>`。默认交付模式为 PR（支持 GitHub 与 Gitea），默认审查为跨基座族双审。

[使用手册](guide.html)包含操作示例和审批流程。

## 执行协议

1. **初始化与批次准备**
   - 确认目标仓已运行 `"$CTL" --repo <仓> init`（Gitea 仓可附
     `--forge gitea --api-base <url> --repo-slug <owner/repo> --token-env <VAR>`）；若更新了 `.gitignore`，先提交。
   - PR 模式首次配置时，给 `init` 加上每项必跑检查的完整名称，例如 `--required-ci build --required-ci test`。再次配置时请一次列全。
   - 多票推进先建批次：`"$CTL" --repo <仓> batch create <batch_id> --max-concurrency 3`（只允许出 PR 用 `--pr-only`，暂停用
     `batch brake`，恢复用 `batch resume`）。建批次或首次启动 `next-batch` 时，调用 `t3_thread_organize`（`action: "pin"`）置顶当前主对话。
   - 用 `"$CTL" --repo <仓> submit --ticket <path> --auto-route --delivery pr` 入库（无远端实验仓可加 `--delivery local`）。

   - 仅用户明确指定的 CODE 工单可用 `submit --ticket <path> --review-mode lite --auto-route`，只交付本地，不填 verifier。
     单票点名模型可加 `--worker-target INSTANCE/MODEL`，按当前轨道精确匹配，失败即停。
     Lite 工单必须带 `test_commands`。Lite 不检查 Tower 与 Worker 是否同基座族，两者同族时即为同族审查。

2. **按状态机循环推进**
   - 单票跑 `"$CTL" --repo <仓> next <task_id>`；批次跑 `"$CTL" --repo <仓> next-batch <batch_id>`（自动处理 `blocked_by`
     依赖与路径碰撞锁）。
   - **`RUN_PREFLIGHT`**：跑 `preflight <task_id>`，跨家族冲突时立即报告停止。
   - **`LAUNCH_WORKER_THREAD`**：用 `t3_thread_launch` 拉全新独立线程（`workspaceStrategy.type=existing_worktree`，
     `worktreePath` 用 payload 路径，`notifyOnCompletion: true`，将 prompt 文件正文传给 `message`），完成后立即跑
     `gate-worker <task_id>`。**返工或重试时严禁用 `t3_thread_send` 复用旧 worker 线程**（否则收不到完成通知、也会污染 Ralph Loop 上下文并漏记
     `execution`），必须重新走 `next` → `t3_thread_launch` 新线程 → `execution`。
   - **`LAUNCH_VERIFIER_THREAD` / `LAUNCH_VERIFIER_THREADS`**：双审时对 `payload.verifiers` 中每个槽位各拉全新只读线程
     （同样设置 `notifyOnCompletion: true`），完成后分别跑 `gate-verifier <task_id> --slot 1` 与 `--slot 2`；单审跑
     `gate-verifier <task_id>`。
   - **`REVIEW_BY_TOWER`**：Tower 自查完整 diff（截断时用 `git diff <base_sha> <head_sha>`）、交接证据。
     `accept` 会自动复跑工单测试，无需手动复跑；视觉票看 `payload.compare_path`。
     用 `gate-tower <task_id> --sha <完整 head_sha> --decision accept|reject --summary "<检查结果或返工要求>"` 明确决定。
     证据不足就退回，按 next 新派 Worker。禁止启动或代填 verifier。验收后仍须用户授权本地 approve，禁止发布 PR。
   - PR 发布要求工单基线已在远端目标分支上。本地合入过 Lite 等提交后，先让这些提交经正式审查进入远端，
     或从远端分支基线重建工单；`forge create-pr` 会拒绝，禁止手动 push 绕过。
   - **`AWAIT_HUMAN_APPROVAL`**：停止自动推进。若 `payload.approve_cmd` 为空，只报告拦截原因和卡片路径。
     其余 PR 工单在获得发布授权后跑 `forge create-pr <task_id>`，立即按下方「新 PR 自动 Watch」关联 PR，并核查
     CI（`forge commit-status <sha>`）；向用户汇报 HTML 卡片路径、`head_sha`、PR 链接与放行命令。**未经用户明确指令，严禁执行 `approve`。**
   - **`RETRY_WORKER_CLEANUP`**：运行 `gate-worker <task_id>` 重试已完成任务的清理。
     若发现工作区或分支已改动，保留现场并汇报错误。
   - **`STOP`**：汇报最终状态结束。整批任务全部到达终态（无 `PENDING` / 进行中 / `AWAITING_HUMAN`）时，调用
     `t3_thread_organize`（`action: "unpin"`）取消置顶主对话。

## 新 PR 自动 Watch

- 在 T3 中，每次 `forge create-pr` 成功后，由调度主线程立即调用 `link_pull_request`。
  本轮其他调度完成后，对每个新 PR 调用 `watch_pull_request`，随后结束本轮。
  已获自动合并授权时用 `until: "merged"`，其余用 `until: "checks"`。worker 和 verifier 不订阅。
- 两个工具使用同一完整 URL。先读取本机可选的 `~/.config/babbage-gen2/watch-origins.json`（JSON 对象，键和值都是 HTTPS origin）。
  仅对精确命中的来源替换协议和主机端口部分，保留仓库路径与 PR 编号。没有映射就用原 URL。映射只用于 T3，不改 Git remote、Forge API 或工单记录。
- 逐个核对返回的 `watching: true`。关联或订阅失败时报告对应 PR 和错误，保留已有定时检查。
  唤醒后不重复订阅，先通过 ctl 核对工单当前 head、审查和必需 CI，继续遵守审批、暂停和合并限制。Watch 不授予合并权限。

## T3 调度记录

- 将 `payload.model_selection` 和 `payload.client_request_id` 传给 T3 的 `modelSelection` 和 `clientRequestId`。
  双审时每槽用自己的 payload。旧工单没有实例时，调用 `orchestrator_capabilities` 查找与 payload 模型完全匹配的实例。
- 启动后登记实际线程与实例：

  ```bash
  "$CTL" --repo <仓> execution <task_id> --role <worker|verifier-1|verifier-2> \
    --request-id <client_request_id> --thread-id <threadId> --instance-id <instanceId>
  ```
- 交互主控启动线程时设置 `notifyOnCompletion: true`，随后直接结束当前轮次等待完成通知，不要用轮询或定时器盯盘。
  仅在定时 tick 巡检或需要兜底超时时，才短时调用 `t3_thread_wait`（单次最多 45 秒，累计不超过 payload 的
  `timeout_seconds`）。超时先用 `t3_thread_interrupt` 停止线程，再用同一条 `execution` 命令加 `--outcome TIMEOUT`
  升级人工处理，随后对对应 `thread_id` 调用 `t3_thread_organize`（`action: "settle"`）。
- 每次 `gate-worker` 或 `gate-verifier` 返回后（无论通过、打回、报错还是升级），立即对返回 JSON 的 `launched_thread_id`
  （缺失时回退到刚登记的 `thread_id`）调用 `t3_thread_organize`（`action: "settle"`）。`settle` 只收起侧边栏状态，不影响 `t3_thread_read` 回读。
- EXPLORE 和 RUNNER 成功后进入 `COMPLETED`。执行结果由 `gate-worker` 返回，无需审批合并。
