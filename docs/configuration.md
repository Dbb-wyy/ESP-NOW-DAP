# 硬件与无线配置 · Hardware and radio settings

[简体中文](../README.md) · [English](#english)

## 默认引脚

下表为目标侧 GPIO 默认值，适用于从机和有线桥。BOOT/RST 用于兼容目标的串口下载控制，调试 F103 时不接。RST 不提供独立的 SWD nRESET 控制。

| 信号 | S3 | C6 | C3 |
|---|---:|---:|---:|
| UART TX / RX | 5 / 6 | 7 / 6 | 1 / 2 |
| SWCLK / SWDIO | 17 / 18 | 4 / 5 | 4 / 3 |
| BOOT / RST | 4 / 7 | 10 / 9 | 6 / 7 |
| WS2812 | 48 | 8 | 默认关闭 |

不同开发板的 LED 和启动绑带引脚可能不同。接线前查阅板级预设与实际原理图，必要时在 `END-config → Pin configuration` 修改。

## 无线配置与 DAP 包长

| 命令 | 空口版本 | 用途 |
|---|---|---|
| `./tools/espconfig 64` | v4 | 对照或客户端兼容性排查 |
| `./tools/espconfig 128` | v5 | 默认，推荐起点 |
| `./tools/espconfig 192` | v6 | 实验档，5 米测试曾出现读回失败 |

切换后重新编译并烧录两端。主从的包长、信道和配对材料必须一致。其他从机需单独配置。v4/v5/v6 指无线帧格式，USB 仍使用 CMSIS-DAP v2，端点最大包长 64 B。

无线角色预设使用信道 1，从 24 Mbps 起步。每端连续两次单播 MAC 失败降一档，连续 128 次成功升一档，档位为 1、6、12、24 Mbps。省略无线角色预设时，Kconfig 默认是固定 1 Mbps。已有配置会覆盖默认值。自定义速率或信道时，请同步调整构建脚本的校验参数 `EXPECTED_RATE`、`EXPECTED_ADAPTIVE`、`EXPECTED_CHANNEL`。这些参数只检查配置，不修改固件设置。

## 状态灯

主从机分别判断本板状态。会话常亮，数据活动时增亮 80 ms，每秒最多 5 次。空闲呼吸周期默认 1.5 秒，亮度码 2–24，非空闲亮度上限默认 16。

| 灯效 | 含义 |
|---|---|
| 绿灯呼吸 / 白灯呼吸 | 无线已连接空闲 / 有线空闲 |
| 蓝色 / 青色 / 紫色 | SWD 会话 / 串口会话 / 两者同时打开 |
| 黄灯双闪 | 近期通信异常增多，每 2 秒双闪，间隙显示工作色 |
| 橙灯慢闪 | 未连接或断链，优先于黄色告警 |
| 红灯快闪 | 桥启动失败或 USB 主动中止，灯任务仍能运行时在重启前提示 |

SWD 会话跟随 DAP Connect/Disconnect。串口会话跟随 DTR，未拉高 DTR 时电脑下发数据也会触发约 1 秒指示。目标单独打印日志不会打开串口指示。

约 1 秒内，单播 MAC 失败、DAP 重传、串口重传中任一项达到 3 次，或出现 DAP 事务失败、串口帧过期，黄灯提示约 4 秒。两端灯色可能不同。可在 `END-config → Pin configuration → Status LED` 调整参数。

## English

### Default pins

These are the default target-side GPIO assignments for slaves and the wired bridge. BOOT/RST support serial download control on compatible targets. Leave them disconnected when debugging the F103. RST provides no dedicated SWD nRESET control.

| Signal | S3 | C6 | C3 |
|---|---:|---:|---:|
| UART TX / RX | 5 / 6 | 7 / 6 | 1 / 2 |
| SWCLK / SWDIO | 17 / 18 | 4 / 5 | 4 / 3 |
| BOOT / RST | 4 / 7 | 10 / 9 | 6 / 7 |
| WS2812 | 48 | 8 | Disabled by default |

LED pin assignments and boot strapping pins vary by board. Check the board preset and your board's schematic before wiring. Adjust the assignments under `END-config → Pin configuration` as needed.

### Wireless configuration and DAP packet size

| Command | Over-the-air version | Use |
|---|---|---|
| `./tools/espconfig 64` | v4 | Comparison testing or client compatibility troubleshooting |
| `./tools/espconfig 128` | v5 | Default and recommended starting point |
| `./tools/espconfig 192` | v6 | Experimental. One readback failed in a 5 m test |

Rebuild and flash both ends after changing packet size. The host and slave must agree on the packet size, channel, and pairing material. Configure other slave variants separately. v4, v5, and v6 identify the wireless frame format. USB uses CMSIS-DAP v2 with a maximum endpoint packet size of 64 B.

The wireless role presets use channel 1 and start at 24 Mbps. Each end moves down one rate after two consecutive unicast MAC failures and up one after 128 consecutive successes. The available rates are 1, 6, 12, and 24 Mbps. Without the wireless role preset, the Kconfig default is a fixed 1 Mbps. Existing configurations override these defaults. For custom radio settings, also adjust the build checks `EXPECTED_RATE`, `EXPECTED_ADAPTIVE`, and `EXPECTED_CHANNEL`. These variables only validate the configuration. They do not change the firmware settings.

### Status LED

The host and slave each indicate their local status. The LED stays on during a session and brightens for 80 ms on data activity, up to five times per second. The default idle pulse period is 1.5 seconds, with brightness values from 2 to 24. The default non-idle brightness limit is 16.

| LED pattern | Meaning |
|---|---|
| Pulsing green / pulsing white | Wireless link up and idle / wired mode idle |
| Blue / cyan / purple | SWD session / serial session / both sessions open |
| Double yellow flash | Recent communication errors. Flashes twice every 2 seconds and shows the session color between flashes |
| Slow orange flash | Waiting for a connection or link lost. Takes priority over yellow |
| Fast red flash | Bridge startup failure or USB abort. Appears before reboot if the LED task can still run |

The SWD indicator follows DAP Connect/Disconnect. The serial indicator follows DTR. If DTR is low, sending data from the computer still triggers the serial indicator for about 1 second. Logs sent only by the target do not turn on the serial indicator.

The LED signals a warning for about 4 seconds when unicast MAC failures, DAP retransmissions, or serial retransmissions reach three in about 1 second in any one category, or when a DAP transaction fails or a serial frame expires. The two ends may display different colors. Adjust the settings under `END-config → Pin configuration → Status LED`.
