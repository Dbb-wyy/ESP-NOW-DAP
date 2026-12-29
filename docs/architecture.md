# ESP-NOW_DAP 当前架构

电脑通过 S3 原生 USB 同时使用 CMSIS-DAP v2 和 CDC。OpenOCD 在电脑端提供 GDB Server。从机负责目标侧时序，PC 只需标准调试与串口工具。

```text
GDB → OpenOCD → USB bulk → S3 主机 → ESP-NOW → 从机 → SWD → 目标
串口程序       ↔ USB CDC  ↔ S3 主机 ↔ ESP-NOW ↔ 从机 ↔ UART ↔ 目标
```

## 角色与入口

[应用入口](../main/main.c)按构建角色启动组件。使用[构建脚本](../tools/build_flash.sh)分别生成各角色配置和镜像。

| 角色 | 责任 |
|---|---|
| wired | 本地 USB 与目标接口，绕过无线链路 |
| host | S3 原生 USB 复合设备，接收请求、管理事务并交付答复 |
| slave_c6、slave_s3、slave_c3 | 无线接收、目标 SWD 执行及 UART 转发。当前 128 B 实板证据来自 C6 |

## 一笔调试请求

1. [USB 端点状态机](../components/usb_device/eub_dap_host.inc)组装逻辑请求。USB 全速端点最大包长 64 B，默认 DAP 逻辑包长 128 B。
2. [主机桥](../components/bridge/bridge_host.c)为请求分配 ID 和会话代次，等待匹配的答复。无线重试复用同一笔请求。
3. [无线层](../components/wireless_link/wireless_link.c)管理发现、配对、加密单播、发送槽和速率反馈。双方使用同一工作树的配对材料和相同空口版本。
4. [从机桥](../components/bridge/bridge_slave.c)检查会话与重复请求，由单一执行者调用 [debug_probe](../components/debug_probe/) 操作目标。重复请求可复用最近一次结果。
5. 主机校验答复后交回 USB 任务。DAP 同时只允许一笔在途，USB 重挂或对端重启会使旧工作失效。写入后丢失答复时须先核对目标状态。

## 串口与调试并发

[目标 UART](../components/target_uart/) 与 USB CDC 之间使用独立的串口队列、每方向四槽窗口和累计确认。串口和 DAP 共享无线发送槽。已发送的串口帧会占用空口，SWD 停核也会暂停依赖 CPU 的目标波形。因此并发测试采用运行态 Flash 读回。

[指示灯](../README.md#状态灯)分别显示各板近期的链路状态和会话。串口指示由 DTR 或电脑下行数据触发，目标自行输出日志不改变会话状态。定位问题时依次核对本地 USB 枚举、远端 DAP_Info、目标识别和 UART 有效帧。两板各自通过控制台输出统计。开发分支还支持通过 S3 USB 读取主机本地快照，从机远程读取仍待实现。具体边界见[协议规范](protocol.md)，接线见[联调手册](bringup.md)。
