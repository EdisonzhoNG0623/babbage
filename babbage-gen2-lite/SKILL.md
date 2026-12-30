---
name: babbage-gen2-lite
description: Run one Gen2 CODE ticket in Lite mode, with one Worker and review by Tower, delivered locally.
disable-model-invocation: true
---

# Babbage Gen2 Lite

调用本技能即表示用户为本次的单张 CODE 工单明确选择 Lite。

读取并遵循 [Gen2 入口](../babbage-gen2/SKILL.md)，本技能只固定以下选项，其余规程以该入口为准。读不到该文件时停止。

- 入库使用 `submit --ticket <path> --review-mode lite --auto-route`，不加 `--delivery pr`。
- 工单只交付本地，不填 verifier，`test_commands` 必填；缺测试命令时先向用户确认。
- 用户点名模型时加 `--worker-target INSTANCE/MODEL`。
- 需要发 PR、清扫、只读探索或多票批次时，改用 `babbage-gen2` 默认流程，并先告知用户。
