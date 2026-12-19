---
name: babbage-gen2-cleanup
description: Run Gen2 deletion-only Sweeper tickets and clean up worktrees.
---

# Babbage Gen2 Cleanup

固定使用 `CTL="$HOME/.agents/babbage-gen2/bin/babbage-gen2-ctl"`。

1. **只读扫描与复核**
   - 用 `"$CTL" route resolve --kind SWEEPER` 获取 Sweeper 与跨家族 Sweeper Verifier 模型。
   - 派只读探索线程扫描死代码、低价值测试、失效注释与过期文档，避开未合 PR 与在途任务范围。
   - 交跨家族 Verifier 复核候选列表后，向用户展示待删清单与证据，等用户勾选批准子集。
2. **受控清扫执行（+0 新增行硬门禁）**
   - 将批准子集写成 `task_kind: "SWEEPER"`、`allowed_paths`（精确到批准文件）与 `exclusions` 的 `TicketSpec`，执行
     `submit --auto-route --delivery pr`。
   - 按 `/babbage-gen2` 主流程推进：`gate-worker` 会强制执行 `--deletion-only`（任意新增行或改权限即拦截），跨族 Verifier 审查通过后停在
     `AWAITING_HUMAN`，由用户核对 SHA 放行合并。
