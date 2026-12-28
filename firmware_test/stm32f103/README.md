# STM32F103 统一测试固件

一份镜像，复位后静默。用标准 OpenOCD 通过 SWD 写 RAM 选择模式，无需重刷，也不占用串口传控制指令。仅在测量时使用 Python，正常调试仍使用 CMSIS-DAP 和 OpenOCD。

## 构建与接线

从仓库根目录运行 `make -C firmware_test/stm32f103`。需要 CMake 3.16+、GNU Make、Arm GNU Toolchain 和 newlib-nano。产物为本目录的 `build/demo.elf`、`build/demo.bin`。

[主程序](Core/Src/main.c) 使用 CMSIS，系统时钟为 HSI / 2 × 16，标称 64 MHz。启动文件、链接脚本和 CMSIS 子集源自 p01，构建无需外部 p01 工程。许可见 [Arm](Drivers/CMSIS/LICENSE.txt) 和 [ST](Drivers/CMSIS/Device/ST/STM32F1xx/LICENSE.txt) 及各文件头。

| F103 | C6 |
|---|---|
| PA13 SWDIO | GPIO5 |
| PA14 SWCLK | GPIO4 |
| PA9 USART1 TX | GPIO6 RX |
| PA10 USART1 RX | GPIO7 TX |
| GND | GND |

使用 3.3 V 逻辑，目标单独供电，电脑接 S3 原生 USB。测量脚本使用 pyserial、arm-none-eabi-nm 和 /usr/bin/openocd。关闭占用探针或 CDC 的其他程序。

## 一次烧录，按需切换

以下 Bash 示例用于本次 64 KiB F103。烧录会覆盖目标程序，先确认容量与探针，保存原 Flash。每次新建目录，保留备份直至恢复核对完成。

```bash
set -e
mkdir -p perf_out/backups
D=$(mktemp -d -p perf_out/backups f103-backup.XXXXXXXX)
P=ECDA3B94B2F0
ocd() {
  openocd -f interface/cmsis-dap.cfg -c "adapter serial $P" -c "transport select swd" \
    -f target/stm32f1x.cfg -c "adapter speed 2000" -c init "$@" -c shutdown
}
ocd -c "dump_image $D/original.bin 0x08000000 65536" -c "dump_image $D/copy.bin 0x08000000 65536"
test "$(wc -c < "$D/original.bin")" -eq 65536
cmp "$D/original.bin" "$D/copy.bin"
ocd -c "program firmware_test/stm32f103/build/demo.bin verify reset 0x08000000"
ocd -c "dump_image $D/reference.bin 0x08000000 32768"
```

| 模式 | RAM 值 | 负载 |
|---|---:|---|
| idle | 0 | 静默，检查模式确认与计数 |
| uart | 1 | 100 Hz 下行、逐帧回显、100 Hz 主动上行 |
| swd | 2 | 静默，连续读 Flash |
| mixed | 3 | 双向串口压力与 Flash 读回 |
| wave | 4 | 30 Hz 模拟转速，600 至 3000 rpm，4 秒三角波 |
| mixed-wave | 5 | 波形与 Flash 读回 |

运行以下命令前将 M 改成所需模式。输出目录必须尚未存在。脚本每次先读 Flash 与本机 bin 比对，再按配套 ELF 中的 demo_mode 地址写入模式，等待 demo_active 确认。切换会清零 stress_stats。结束时尝试切回静默，若断线可复位目标。

```bash
M=mixed-wave
PORT=/dev/serial/by-id/usb-Espressif_Systems_Co._Ltd._CMSIS-DAP_${P}-if00
extra=()
case "$M" in idle|swd) PORT=- ;; esac
case "$M" in swd|mixed|mixed-wave)
  extra=(--reads 6 --expect-sha256 "$(sha256sum "$D/reference.bin" | cut -d' ' -f1)") ;;
esac
python3 tools/perf/uart_stress.py "$PORT" "perf_out/results/$(basename "$D")/$M" \
  --probe "$P" --mode "$M" --seconds 10 --strict "${extra[@]}"
```

读回每块 32 KiB。串口 115200 8N1，每帧 32 字节，小端。波形帧依次为 A5 5A 04、序号 u32、目标毫秒 u32、转速 u16、17 个 0x21、CRC16（初值 0xffff，多项式 0x1021）。加 --keep-raw 可保留完整串口捕获、Flash 读回、日志和 wave.csv。wave.csv 记录有效样本，频率按目标时间戳计算，不能据此判断 PC 显示延迟。串口接收可能包含切换确认期间的数据，双向模式另有 500 ms 尾窗。

默认保留统计、每次 Flash 读回的 SHA-256 以及异常取证文件。查看 result.json 的 integrity_issues 和目标计数。严格模式下即使测量完成，发现坏帧、漏发或 SWD 超出窗口等也会返回 2。旧镜像使用 --stats，不能与 --mode 混用。

测试结束后在保留 D 和 ocd 函数的终端恢复原程序。

```bash
ocd -c "program $D/original.bin verify reset 0x08000000"
ocd -c "dump_image $D/restored.bin 0x08000000 65536"
cmp "$D/original.bin" "$D/restored.bin"
```
