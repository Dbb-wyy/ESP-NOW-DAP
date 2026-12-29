# ESP-NOW-DAP

**简体中文** · [English](README_EN.md) · [快速开始](#快速开始) · [接线](#接线说明) · [实测报告](docs/results/dap-128-results.md) · [文档索引](docs/README.md)

> 高价入手的无线调试器有严重缺陷，于是有了这个项目。

用一块 ESP32-S3 和一块 ESP32-C6，把电脑上的 **SWD 调试和串口** 延伸到无线目标板。可以一边用 OpenOCD 和 GDB 调试 STM32，一边通过虚拟串口观察电机转速等数据。电脑无需安装项目专用的常驻服务。

本页以 V2 固件基线 `v2-dap128-baseline-20261229`（`c60ba88`）为准。推荐从 **S3 主机 + C6 从机 + 128 B DAP** 开始。

## 核心特性

- S3 原生 USB 同时提供 CMSIS-DAP v2 Bulk 和 CDC 串口。单板有线模式也可用。
- ESP-NOW 广播发现，加密单播传输业务，无需路由器。主从机分别根据发送反馈调速。
- DAP 根据往返时间调整超时。同一会话内重试沿用事务 ID，从机缓存结果，避免重复执行。
- 串口使用四帧发送窗口和累计确认。WS2812 显示调试、串口、并发及链路异常状态。

## 系统架构

```text
电脑                         S3 主机                 无线从机          目标 MCU
GDB ↔ OpenOCD ↔ USB Bulk ─┐                                     ┌─ SWD
                          ├─ ESP32-S3 ↔ ESP-NOW ↔ ESP32-C6 ────┤
串口工具      ↔ USB CDC ──┘                                     └─ UART
```

无线模式下由从机驱动目标引脚。选择 `wired` 时，一块 S3 同时连接电脑和目标，省去无线链路。

## 实测性能

S3 + C6 + STM32F103，原版 OpenOCD 0.12，128 B DAP，SWD 请求时钟 20 MHz，未测引脚实际频率。下表汇总不同轮次的 32 KiB Flash **读回**中位数。各轮摆位和固件修订有差异，不能据此保证通信距离。

| 条件 | 独立读回 | 30 Hz 波形与 SWD 并发 |
|---|---:|---|
| 0.5–1 米 | 46.04 KiB/s | 三轮共 1810 帧，60/60 次读回通过 |
| 约 5 米 | 35.37 KiB/s | 三轮严格检查均通过 |
| 8–10 米，无遮挡 | 31.24 KiB/s | 60/60 次读回通过，一轮超出 20 秒窗口约 17 ms |
| 8–10 米，一人遮挡 | 24.73 KiB/s | 未完成并发测试。连续查询 2947/3000 成功，最长连续失败 16 次 |

**部分金属遮挡，8–10 米**。三轮并发读速中位数分别为 25.76、22.88、28.57 KiB/s。60 次读回校验全部匹配，但三轮都超出 20 秒采集窗口。延长至 35 秒后，补测完整覆盖 20 次读回。四轮采集共 2867 帧，未见缺帧、重复或 CRC 错误。该结果仅覆盖 30 Hz 单向波形。[100 Hz 双向串口压力测试](docs/results/uart-reliability.md)曾出现坏帧和序号缺口。

**烧录耗时**另计。早期 V2 的 128 B 对照中，64 KiB 整片编程、校验和复位的中位耗时为 3.51 秒（5/5）。[查看测试条件、首试异常和完整结果](docs/results/dap-128-results.md)。

## 硬件支持与选型

| 构建名 | 芯片 | 用途 | 验证范围 |
|---|---|---|---|
| `host` | ESP32-S3 | 无线主机，接电脑 | 与 C6 成对实测 |
| `slave_c6` | ESP32-C6 | 无线从机，接目标 | 与 S3 成对实测 |
| `slave_s3` | ESP32-S3 | 无线从机 | 构建通过 |
| `slave_c3` | ESP32-C3 | 无线从机 | 构建通过 |
| `wired` | ESP32-S3 | 单板有线桥 | 构建通过 |

S3 主机需要能接到电脑的原生 USB OTG 口。C6/C3 作为从机不需要 USB OTG，运行时可独立供电。板载 USB 转串口可用于烧录桥板和查看日志。

**烧录前核对 Flash 容量。** [S3 预设](sdkconfig.defaults.esp32s3)为 16 MB，[C6](sdkconfig.defaults.esp32c6) 和 [C3](sdkconfig.defaults.esp32c3) 为 4 MB。[分区表](partitions.csv)只使用前 4 MiB，应用分区为 4032 KiB。使用 4 MB 或 8 MB S3 时，先在相应角色的 `Serial flasher config → Flash size` 中调整容量。

## 快速开始

以下命令在仓库根目录执行，使用 Linux、Bash、Python 3 和 [ESP-IDF](https://github.com/espressif/esp-idf)。推荐实测版本 **6.0.2**。构建系统的最低版本检查为 5.0，未逐版验证。脚本默认加载 `~/.espressif/tools/activate_idf_v6.0.2.sh`，其他安装路径可为 `espconfig` 和 `build_flash.sh` 设置 `IDF_ENV`。单独执行 `tools/flash.py` 时，它会尝试加载默认路径，请先在当前终端激活所需环境并确认 `idf.py` 和 `esptool` 可用。

### 1. 配置并编译两块桥板

```bash
./tools/espconfig 128
bash tools/build_flash.sh --no-flash --keep-build host slave_c6
```

首次使用会初始化角色配置。需要调整 S3 Flash 容量时，在编译前运行不带参数的 `./tools/espconfig` 打开主机菜单。只有 DAP 包长会同步到 C6。脚本分别使用 `sdkconfig.r_host`、`sdkconfig.r_slave_c6` 和各自的 `build_r_*` 目录。

在同一工作树中构建两端，保留首次生成的 `.local/wlink_pair.h`。**不要发布配对材料或包含密钥的固件、ELF 和构建目录。** 更换配对材料后重新构建并烧录两端。

### 2. 烧录 S3 和 C6

先连接两块桥板的烧录串口，关闭串口监视器。检查 `/dev/serial/by-id/` 下的设备，核对脚本提示的芯片、MAC 和角色后再确认。探测可能使桥板复位。

```bash
python3 tools/flash.py --list
bash tools/build_flash.sh --keep-build host slave_c6
```

以上命令写入桥板，不会给 STM32 烧录应用程序。`tools/boards.json` 包含原测试板的映射。若同型号板卡无法区分，可在第 1 步编译后改为逐块烧录。将 `S3_PORT`、`C6_PORT` 分别设为已核对的 `/dev/serial/by-id/...` 完整路径。显式指定端口会覆盖历史映射，请再次检查 MAC。

```bash
python3 tools/flash.py --variant host --port "${S3_PORT:?}" --capture 10
python3 tools/flash.py --variant slave_c6 --port "${C6_PORT:?}" --capture 10
```

其他角色、独立配置与启动检查见[工具说明](tools/README.md)、[联调手册](docs/bringup.md)和[构建脚本](tools/build_flash.sh)。

### 3. 连接使用

把 S3 的 **原生 USB OTG 口** 接到电脑，给 C6 和目标板供电。电脑应识别 CMSIS-DAP 和 CDC 串口，两板配对后空闲时绿灯呼吸。若只能看到 USB 转串口，请检查所接的 S3 USB 口与数据线。

## 接线说明

示例使用 3.3 V UART 电平。C6 与 STM32F103 共地，目标板单独供电。仅调试 SWD 时可以省去 UART 两根线。

| C6 从机 | STM32F103 | 信号 |
|---|---|---|
| GPIO4 | PA14 | SWCLK |
| GPIO5 | PA13 | SWDIO |
| GPIO6 (RX) | PA9 (TX) | 目标 → 电脑 |
| GPIO7 (TX) | PA10 (RX) | 电脑 → 目标 |
| GND | GND | 共地 |

下表为目标侧 GPIO 默认值，适用于从机和有线桥。BOOT/RST 用于兼容目标的串口下载控制，调试 F103 时不接。RST 不提供独立的 SWD nRESET 控制。

| 信号 | S3 | C6 | C3 |
|---|---:|---:|---:|
| UART TX / RX | 5 / 6 | 7 / 6 | 1 / 2 |
| SWCLK / SWDIO | 17 / 18 | 4 / 5 | 4 / 3 |
| BOOT / RST | 4 / 7 | 10 / 9 | 6 / 7 |
| WS2812 | 48 | 8 | 默认关闭 |

不同开发板的 LED 和启动绑带引脚可能不同。接线前查阅板级预设与实际原理图，必要时在 `END-config → Pin configuration` 修改。

## OpenOCD 与 GDB 调试

以 STM32F103 为例，在第一个终端启动 OpenOCD。首次接线不稳定时可将速度从 2000 降至 500 kHz。

```bash
openocd -f interface/cmsis-dap.cfg -c "transport select swd" \
  -f target/stm32f1x.cfg -c "adapter speed 2000"
```

另开终端，用目标程序的 ELF 替换 `firmware.elf`。`monitor halt` 会暂停目标，执行 `continue` 恢复运行。

```bash
gdb-multiarch firmware.elf -ex 'target extended-remote localhost:3333' \
  -ex 'monitor halt' -ex 'info registers'
```

## 串口桥

打开 S3 复合设备的 CDC 串口（Linux 通常为 `/dev/ttyACM*`，Windows 为 `COM*`），按目标波特率使用 8N1。可与 OpenOCD 同时运行。桥转发波特率和 DTR/RTS 控制信号，目标侧 UART 数据位、校验和停止位固定为 8N1。

**默认保留 1200 波特率。** 设置该速率并清除 DTR 会让 USB 侧的 S3 桥板进入下载模式。若 DTR 已清除，设置时即可触发。需要用 1200 波特率与目标通信时，将 `BRIDGE_DOWNLOAD_MAGIC_BAUD` 设为 0 后重新构建并烧录 USB 侧固件。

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

## 已知限制

- 无线调试只支持 CMSIS-DAP v2 Bulk SWD，不支持 HID 或无线 JTAG。有线 ESP-USB JTAG 是独立编译选项。
- DAP 同时只有一笔在途请求。若写操作超时且结果未知，先读回确认，再决定是否重试。设备重启后不保证跨会话去重。
- 串口累计确认只代表对端已入队。弱信号下可能延迟、丢帧或断链。绿灯不能证明目标可访问。
- 同一配对组只开启一对主从。多对并用应分别生成配对材料。当前没有自动切换信道的功能。

## 详细文档

- [联调手册](docs/bringup.md) · [架构](docs/architecture.md) · [无线协议](docs/protocol.md) · [路线图](docs/roadmap.md)
- [测试规范](docs/testing.md) · [性能工具](tools/perf/README.md) · [STM32F103 统一测试固件](firmware_test/stm32f103/README.md)
- [DAP 与距离实测](docs/results/dap-128-results.md) · [串口可靠性](docs/results/uart-reliability.md) · [早期 V2 4 米基线](docs/results/v2-4m-results.md) · [V1 归档](docs/archive/v1/firmware-audit.md)

欢迎提交 Issue 和 Pull Request。贡献前请参考 [ESP-IDF 贡献指南](https://docs.espressif.com/projects/esp-idf/en/latest/esp32/contribute/index.html)，按[构建指南](.dsh/skills/esp-idf-build/SKILL.md)检查五种组合，涉及行为变化时按[烧录指南](.dsh/skills/esp-idf-flash/SKILL.md)实板验证。

## 来源与致谢

本项目派生自 Espressif 的 [ESP USB Bridge](https://github.com/espressif/esp-usb-bridge)，沿用了 USB 复合设备、CDC、CMSIS-DAP 和复位控制相关实现。项目移除了上游的大容量存储与 UF2 拖拽烧录链路，加入无线传输和角色分发。感谢 viric 在 [PR #40](https://github.com/espressif/esp-usb-bridge/pull/40) 中提供解决 SWD 专用 GPIO 输出关闭问题的思路。

## 许可证

[Apache License 2.0](LICENSE)。各文件保留相应上游声明。

- ESP USB Bridge 部分 © 2020–2026 Espressif Systems (Shanghai) Co Ltd.
- [CMSIS-DAP 源码](components/debug_probe/DAP/) © 2013–2022 ARM Limited.
- 无线层及本仓库的其他修改 © 2026 Dbb.
