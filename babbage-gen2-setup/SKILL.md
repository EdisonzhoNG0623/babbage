---
name: babbage-gen2-setup
description: Configure Gen2 model routing, cooldown pools and forge settings.
---

# Babbage Gen2 Setup

固定使用 `CTL="$HOME/.agents/babbage-gen2/bin/babbage-gen2-ctl"`。

1. **导入或核对路由表**
   - Gen2 优先读取 `~/.config/babbage/routing.json`。首次使用且没有 JSON 时，可用 `"$CTL" route import-md` 导入原版
     `~/.config/babbage/routing.md`。已有 JSON 时不要直接重新导入，以免覆盖已修正的模型和参数。
   - 运行 `"$CTL" route check` 查看槽位与冷却状态。用 `orchestrator_capabilities` 逐项核对实例、模型、推理参数和可选值。
     找不到时先检查清单是否完整。只更新 Gen2 的 JSON，保留原版路由。用 `"$CTL" route resolve --track backend` 确认开发和两位审查者来自三个不同家族。
   - 账号额度耗尽时用 `"$CTL" route cooldown <instance_id> --model <m> --source <evidence> [--reset-at <ts>]` 记冷却，与原版
     `pool-cooldown.py` 共用同一账本。
2. **配置目标仓 Forge（GitHub / Gitea）**
   - 运行 `"$CTL" --repo <仓> forge detect` 检查远端识别结果。
   - Gitea 仓先初始化：

     ```bash
     "$CTL" --repo <仓> init --forge gitea --api-base <url> --repo-slug <owner/repo> --token-env GITEA_TOKEN
     ```

     仓库配置只保存环境变量名。
3. **核查根文档**：确认目标仓 `AGENTS.md` / `CONTRIBUTING.md` 的测试命令，写回改动前先给用户确认预览。

Gitea 通用环境凭据须同时设置同源 HTTPS 的 `GITEA_URL`，或使用同源的 `tea` 登录。

用 `init --required-ci <精确检查名>` 登记批准 PR 所需的 CI，可重复传入该参数。空结果、缺少登记项和失败均阻止合并。

非标准推理参数可在路由的 `extra_options.effort_key` 指定。选值与键名以 `orchestrator_capabilities` 提供的模型能力为准。
