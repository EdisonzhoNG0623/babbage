---
name: babbage-gen2-tickets
description: Create dependency-aware Gen2 tickets and publish to GitHub or Gitea.
---

# Babbage Gen2 Tickets

固定使用 `CTL="$HOME/.agents/babbage-gen2/bin/babbage-gen2-ctl"`。

1. **切片与起草**
   - 每张工单只交付一个明确结果（目标 ≤350 手写行），标明 `track`（`backend`/`frontend`/`visual` 或自定义轨）、`allowed_paths`、`exclusions`、
     `test_commands` 与 `blocked_by` 依赖。
   - 默认 `delivery_mode: "pr"` 与 `review_mode: "auto"`（跟随 `routing.json` 的 `standard-dual` 跨族双审）；无远端仓时改为 `"local"`。
2. **人工确认草案**
   - 用用户语言展示所有工单草案、依赖 DAG 与范围白名单，获得明确确认后再落盘或发远端。
3. **发布与入库**
   - 发布 GitHub / Gitea Issue：调用 `"$CTL" --repo <仓> forge create-issue --title ... --body ...`（自动强制过
     `check-outbound.py` 脱敏检查，含私网/本机路径/Token 时阻断）。
   - 写入 `.babbage/inbox/<task_id>.json` 并运行
     `"$CTL" --repo <仓> submit --ticket <path> --auto-route --delivery pr [--batch <batch_id>]`（自动环检测与路由分配）。
