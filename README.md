# ESP-NOW-DAP

**简体中文** · [English](README_EN.md) · [快速开始](#快速开始) · [性能与适用范围](#性能与适用范围) · [文档](docs/README.md)

ESP-NOW-DAP 用两块 ESP32 开发板搭建无线 SWD 调试器。电脑通过 USB 识别出 **CMSIS-DAP v2 调试探针和 CDC 串口**。你可以用 OpenOCD 烧录固件、用 GDB 设置断点和查看寄存器，同时从串口接收目标板的日志或波形。

```text
PC ── USB ── ESP32-S3  ··· ESP-NOW ···  ESP32-C6 ── SWD  ── MCU
                                                 └─ UART ──┘
```

两端通过 ESP-NOW 直接通信，业务数据使用加密单播。现场无需路由器，电脑端可直接使用标准调试和串口工具。

## 性能与适用范围

推荐组合为 **ESP32-S3 主机 + ESP32-C6 从机 + 128 B DAP**。下表来自 STM32F103 和 OpenOCD 0.12 的不同轮次，适合估算一次开发操作需要多久。

| 操作 | 实测结果 | 测试条件 |
|---|---|---|
| 烧录、校验并复位 | 中位 3.51 秒，5/5 成功 | 64 KiB 整片，早期 V2 对照 |
| 读取单个 32 位字 | 中位 2.68 ms，P99 5.23 ms | 诊断版，近距离，200 次，请求 2 MHz SWD |
| 读取 Flash | 中位 35.37 KiB/s，10/10 校验通过 | 约 5 米，每次 32 KiB |
| 同时采集 30 Hz 波形和读取 Flash | 60/60 块校验通过，采集期间无缺帧或 CRC 错误 | 约 5 米，三轮各 20 秒，历史 128 B 固件 |

**诊断版的串口并发仍待复测。** 最近一次近距离测试中，目标启动了 306 帧，电脑收到 0 字节。SWD 与 USB 诊断并行测试已通过。距离、遮挡和无线干扰会影响时延，双向高负载串口曾出现坏帧和缺口。需要无损传输时，请在应用层校验数据。

[诊断版验收记录](docs/results/v2-diagnostics.md) · [烧录速度与距离实测](docs/results/dap-128-results.md) · [串口可靠性](docs/results/uart-reliability.md)

## 快速开始

准备一块带**原生 USB OTG** 的 ESP32-S3、一块 ESP32-C6 和一块 STM32F103。以下步骤使用 Linux、Bash、Python 3、pySerial 和 [ESP-IDF](https://github.com/espressif/esp-idf) 6.0.2。调试端使用 OpenOCD 和 `gdb-multiarch`。

### 1. 烧录两块桥板

在仓库根目录执行。连接两块开发板的烧录串口，关闭串口监视器。脚本默认加载 `~/.espressif/tools/activate_idf_v6.0.2.sh`，其他安装路径请先将 `IDF_ENV` 设为对应的环境激活脚本。

```bash
./tools/espconfig 128
```

默认 Flash 配置为 S3 16 MB、C6 4 MB。若 S3 容量较小，运行 `./tools/espconfig`，在 `Serial flasher config → Flash size` 中选择实际容量。随后执行下面的命令，按提示核对芯片型号、MAC 地址和角色后确认写入。

```bash
bash tools/build_flash.sh --keep-build host slave_c6
```

两端应在同一份源码目录中构建，共用自动生成的 `.local/wlink_pair.h`。请妥善保管该文件和含密钥的固件。更换密钥后需重新烧录两端。[构建与端口选择](tools/README.md)

### 2. 接线说明

给目标板独立供电，使用 3.3 V 逻辑电平。仅使用 SWD 时接前三根线即可。F103 的 BOOT 和复位脚留空。

| C6 从机 | STM32F103 | 信号 |
|---|---|---|
| GPIO4 | PA14 | SWCLK |
| GPIO5 | PA13 | SWDIO |
| GND | GND | 共地 |
| GPIO6 (RX) | PA9 (TX) | 目标 → 电脑 |
| GPIO7 (TX) | PA10 (RX) | 电脑 → 目标 |

将 S3 的**原生 USB OTG 口**接到电脑，给 C6 供电。电脑应同时识别 CMSIS-DAP 和 CDC 串口。两端空闲时绿灯呼吸表示无线连接已建立。

### 3. 启动 OpenOCD 和 GDB

```bash
openocd -f interface/cmsis-dap.cfg -c "transport select swd" \
  -f target/stm32f1x.cfg -c "adapter speed 2000"
```

看到 OpenOCD 识别出 Cortex-M3 并在端口 `3333` 监听后，另开终端。将 `firmware.elf` 换成与目标程序匹配的 ELF 文件。

```bash
gdb-multiarch firmware.elf -ex 'target extended-remote localhost:3333' \
  -ex 'monitor halt' -ex 'info registers'
```

这条命令会暂停目标并读取寄存器。在 GDB 中执行 `continue` 恢复运行。若目标识别失败，先检查共地、SWCLK 和 SWDIO，再把 `adapter speed` 降至 `500` 重试。

### 串口桥

打开 S3 复合设备的 CDC 串口，按目标波特率选择 **8N1**。采集依赖目标 CPU 的波形时，请保持目标运行。默认配置保留 1200 波特率，使用该速率且 DTR 为低时会触发 S3 进入下载模式。

### 状态灯

绿灯呼吸表示无线空闲，蓝色表示 SWD，青色表示串口，紫色表示并发。黄灯双闪提示近期通信异常增多，橙灯慢闪表示正在等待连接或已断链。[完整灯效与引脚表](docs/configuration.md)

## 兼容性与限制

- 无线调试支持 CMSIS-DAP v2 Bulk SWD。需要 HID 或无线 JTAG 的客户端暂不适用。
- S3、C3 从机和 S3 单板有线模式已通过编译，本文实板数据来自 S3 主机与 C6 从机。
- 无线写入超时后，先读回确认目标状态。设备重启会使上一会话的去重记录失效。
- 同一配对组使用一对主从机。多套设备同时工作时，请分别生成配对密钥。

[配置参考](docs/configuration.md) · [联调与故障排查](docs/bringup.md) · [系统架构](docs/architecture.md) · [协议](docs/protocol.md) · [测试规范](docs/testing.md)

## 许可证与致谢

项目基于 Espressif 的 [ESP USB Bridge](https://github.com/espressif/esp-usb-bridge)，包含 Arm 的 [CMSIS-DAP](components/debug_probe/DAP/) 实现，采用 [Apache License 2.0](LICENSE)。各文件保留上游版权声明。感谢 viric 在 [PR #40](https://github.com/espressif/esp-usb-bridge/pull/40) 中提供的 SWD GPIO 修复思路。
