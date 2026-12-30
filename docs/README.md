# ESP-NOW_DAP 文档

[中文首页](../README.md) · [English](../README_EN.md)

当前固件基线为 `v2-dap128-baseline-20261229`（`c60ba88`）。S3 主机与 C6 从机已实测，默认无线帧 v5，128 B DAP，窗口 1。其他板型需分别验证。

| 要解决的问题 | 入口 |
|---|---|
| 默认引脚、无线参数、包长与灯效 | [配置参考](configuration.md) |
| 如何接线、构建和运行 OpenOCD / GDB | [联调手册](bringup.md) |
| 调试和串口如何共享无线链路 | [当前架构](architecture.md) |
| USB 分包、帧字段、重试和失败语义 | [协议规范](protocol.md) |
| 如何测量吞吐、波形和恢复 | [测试规范](testing.md) |
| 当前阶段、待验收项和回退条件 | [八阶段路线图](roadmap.md) |

## 实测与研究

- [V2 迁移、独立评审与诊断验收](results/v2-diagnostics.md)区分开发分支回归和原板只读结果。

- [64、128、192 B 对照及 4–10 米实测](results/dap-128-results.md)记录当前 DAP 成绩和适用范围。
- [串口可靠性](results/uart-reliability.md)记录各代串口与统一测试固件的表现。
- [首版 V2 的 4 米基线](results/v2-4m-results.md)对应历史提交 b7eea2d。
- [SWD 性能研究](research/swd-performance-study.md)说明对标方式、候选优化和验收假设。

## 历史资料

[初始设计](archive/design/firmware-v2-plan.md)保留提案与取舍。第一代资料包括[架构](archive/v1/architecture.md)、[无线协议](archive/v1/wireless.md)、[故障排查](archive/v1/firmware-audit.md)、[审阅计划](archive/v1/review-plan.md)、[静态审阅](archive/v1/static-review.md)、[性能基线](archive/v1/perf.md)和[瓶颈分析](archive/v1/perf-bottleneck-analysis.md)。
