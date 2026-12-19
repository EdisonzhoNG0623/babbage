---
name: babbage-gen2-retro
description: Review Gen2 execution metrics and prioritize process improvements.
---

# Babbage Gen2 Retro

固定使用 `CTL="$HOME/.agents/babbage-gen2/bin/babbage-gen2-ctl"`。全程只读，直到用户明确批准行动。

1. **导出确定性指标**
   - 运行 `"$CTL" --repo <仓> retro [--since <ISO-UTC>]`，直接从 `.babbage/state.db` 汇总任务状态分布、各模型通过/失败/驳回统计与高频门禁拦截原因。
   - 必要时派只读探索线程抽查 `.babbage/reports/` 或失败 `artifacts` 核实根因。
2. **两阶段审批**
   - **阶段 1（定方向）**：向用户呈现带数据依据的模型短板、路由调优建议和流程卡点，不直接起草工单，等待用户拍板方向。
   - **阶段 2（落地）**：经用户批准后，再按 `/babbage-gen2-setup` 更新路由或按 `/babbage-gen2-tickets` 起草改进工单并再次确认发布。

`executions` 带实际线程 ID、实例 ID、登记时间和超时记录。
