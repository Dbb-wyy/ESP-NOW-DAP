# ESP-NOW-DAP

[简体中文](README.md) · **English** · [Quick start](#quick-start) · [Wiring](#wiring) · [Test results](docs/results/dap-128-results.md) · [Documentation index](docs/README.md)

> A pricey wireless debugger had serious flaws, so I built this project.

An ESP32-S3 and an ESP32-C6 give your computer wireless access to a target board over **SWD and UART**. Debug an STM32 with OpenOCD and GDB while monitoring data such as motor RPM over a virtual serial port. The computer needs no project-specific background service.

This page covers the V2 firmware baseline `v2-dap128-baseline-20261229` (`c60ba88`). Start with an **S3 host, a C6 slave, and 128 B DAP packets**.

## Features

- The S3 native USB port exposes both CMSIS-DAP v2 Bulk and a CDC serial port. A single-board wired mode is also available.
- ESP-NOW uses broadcast for discovery and encrypted unicast for data, with no router required. The host and slave adjust their transmit rates independently based on send results.
- DAP adjusts its timeout based on round-trip time. Retries within a session reuse the transaction ID, and the slave caches results to avoid executing requests twice.
- UART uses a four-frame transmit window with cumulative acknowledgments. The WS2812 indicates SWD activity, serial activity, concurrent use, and link errors.

## Architecture

```text
Computer                     S3 host                  Wireless slave    Target MCU
GDB ↔ OpenOCD ↔ USB Bulk ─┐                                      ┌─ SWD
                          ├─ ESP32-S3 ↔ ESP-NOW ↔ ESP32-C6 ─────┤
Serial tool   ↔ USB CDC ──┘                                      └─ UART
```

In wireless mode, the slave drives the target pins. In `wired` mode, one S3 connects directly to both the computer and the target.

## Measured performance

Tests used an S3, a C6, an STM32F103, stock OpenOCD 0.12, and 128 B DAP packets. The requested SWD clock was 20 MHz. The actual pin frequency was unmeasured. The table shows median **readback** throughput for 32 KiB of flash across several rounds. Board placement and firmware revisions varied between rounds, so these results do not establish a guaranteed range.

| Conditions | Readback only | 30 Hz waveform capture with concurrent SWD |
|---|---:|---|
| 0.5–1 m | 46.04 KiB/s | 1,810 frames across three rounds, with 60/60 readbacks passing |
| About 5 m | 35.37 KiB/s | All three rounds passed the strict checks |
| 8–10 m, clear line of sight | 31.24 KiB/s | 60/60 readbacks passed, with one round exceeding the 20-second window by about 17 ms |
| 8–10 m, one person blocking the path | 24.73 KiB/s | Concurrent testing was incomplete. 2,947/3,000 consecutive queries succeeded, with a longest failure streak of 16 |

**Partial metal obstruction at 8–10 m.** Median concurrent readback speeds for three rounds were 25.76, 22.88, and 28.57 KiB/s. All 60 readbacks matched, but all three rounds exceeded the 20-second capture window. A follow-up with a 35-second window captured all 20 readbacks. Across the four captures, there were 2,867 frames with no missing or duplicate frames and no CRC errors. This result covers one-way 30 Hz telemetry only. [Bidirectional UART stress tests at 100 Hz](docs/results/uart-reliability.md) showed corrupt frames and sequence gaps.

**Programming time** was measured separately. In an early V2 test with 128 B packets, programming and verifying the full 64 KiB of flash and resetting the target took a median of 3.51 seconds (5/5). [Test conditions, first-attempt anomalies, and full results](docs/results/dap-128-results.md).

## Supported hardware

| Build name | Chip | Role | Verification |
|---|---|---|---|
| `host` | ESP32-S3 | Wireless host connected to the computer | Tested on hardware with a C6 |
| `slave_c6` | ESP32-C6 | Wireless slave connected to the target | Tested on hardware with an S3 |
| `slave_s3` | ESP32-S3 | Wireless slave | Build verified |
| `slave_c3` | ESP32-C3 | Wireless slave | Build verified |
| `wired` | ESP32-S3 | Single-board wired bridge | Build verified |

The S3 host needs a native USB OTG port that can connect to the computer. C6 and C3 slaves can run on independent power and require no USB OTG port. An onboard USB-to-UART adapter can flash the bridge board and display its logs.

**Check flash capacity before flashing.** The [S3 preset](sdkconfig.defaults.esp32s3) selects 16 MB, and the [C6](sdkconfig.defaults.esp32c6) and [C3](sdkconfig.defaults.esp32c3) presets select 4 MB. The [partition table](partitions.csv) uses only the first 4 MiB, with a 4032 KiB application partition. For a 4 MB or 8 MB S3, adjust `Serial flasher config → Flash size` for the relevant role first.

## Quick start

Run these commands from the repository root on Linux with Bash, Python 3, and [ESP-IDF](https://github.com/espressif/esp-idf). The recommended, tested version is **6.0.2**. The build checks for ESP-IDF 5.0 or later, and individual versions have not all been verified. By default, the scripts source `~/.espressif/tools/activate_idf_v6.0.2.sh`. For another installation, set `IDF_ENV` for `espconfig` and `build_flash.sh`. Standalone `tools/flash.py` tries the default path. Activate your environment first and check that `idf.py` and `esptool` are available.

### 1. Configure and build both bridges

```bash
./tools/espconfig 128
bash tools/build_flash.sh --no-flash --keep-build host slave_c6
```

The first invocation initializes the role configurations. To adjust the S3 flash size before building, run `./tools/espconfig` without arguments to open the host menu. The tool syncs only the DAP packet size to the C6. The scripts use `sdkconfig.r_host` and `sdkconfig.r_slave_c6`, with a separate `build_r_*` directory for each role.

Build both ends in the same worktree and keep the generated `.local/wlink_pair.h` from the first build. **Keep pairing material and any firmware, ELF files, or build directories containing keys private.** If you replace the pairing material, rebuild and flash both ends.

### 2. Flash the S3 and C6

Connect the flashing ports on both bridge boards and close any serial monitors. Check the devices under `/dev/serial/by-id/` and verify the chip, MAC address, and role shown by the script before confirming. Probing can reset the bridge boards.

```bash
python3 tools/flash.py --list
bash tools/build_flash.sh --keep-build host slave_c6
```

These commands flash only the bridge boards. `tools/boards.json` contains the mappings for the original test boards. If the script cannot distinguish boards with the same chip, you can flash each board separately after step 1 instead. Set `S3_PORT` and `C6_PORT` to their verified full `/dev/serial/by-id/...` paths. An explicit port overrides the saved mapping, so double-check the MAC address.

```bash
python3 tools/flash.py --variant host --port "${S3_PORT:?}" --capture 10
python3 tools/flash.py --variant slave_c6 --port "${C6_PORT:?}" --capture 10
```

For other roles, separate configurations, and startup checks, see the [tool documentation](tools/README.md), the [bring-up guide](docs/bringup.md) and the [build script](tools/build_flash.sh).

### 3. Connect and use the bridges

Connect the S3 **native USB OTG** port to the computer and power the C6 and target board. The computer should detect CMSIS-DAP and a CDC serial port. Once the wireless link is up, the idle LEDs pulse green. If you see only a USB-to-UART adapter, check which S3 USB port and data cable you are using.

## Wiring

This example uses 3.3 V UART logic levels. Connect the C6 and STM32F103 grounds and power the target separately. For SWD-only debugging, you can omit the two UART wires.

| C6 slave | STM32F103 | Signal |
|---|---|---|
| GPIO4 | PA14 | SWCLK |
| GPIO5 | PA13 | SWDIO |
| GPIO6 (RX) | PA9 (TX) | Target → computer |
| GPIO7 (TX) | PA10 (RX) | Computer → target |
| GND | GND | Common ground |

These are the default target-side GPIO assignments for slaves and the wired bridge. BOOT/RST support serial download control on compatible targets. Leave them disconnected when debugging the F103. RST provides no dedicated SWD nRESET control.

| Signal | S3 | C6 | C3 |
|---|---:|---:|---:|
| UART TX / RX | 5 / 6 | 7 / 6 | 1 / 2 |
| SWCLK / SWDIO | 17 / 18 | 4 / 5 | 4 / 3 |
| BOOT / RST | 4 / 7 | 10 / 9 | 6 / 7 |
| WS2812 | 48 | 8 | Disabled by default |

LED pin assignments and boot strapping pins vary by board. Check the board preset and your board's schematic before wiring. Adjust the assignments under `END-config → Pin configuration` as needed.

## Debugging with OpenOCD and GDB

For an STM32F103, start OpenOCD in the first terminal. If the initial connection is unstable, try lowering the adapter speed from 2000 to 500 kHz.

```bash
openocd -f interface/cmsis-dap.cfg -c "transport select swd" \
  -f target/stm32f1x.cfg -c "adapter speed 2000"
```

In a second terminal, replace `firmware.elf` with the ELF file for your target application. `monitor halt` stops the target, and `continue` resumes it.

```bash
gdb-multiarch firmware.elf -ex 'target extended-remote localhost:3333' \
  -ex 'monitor halt' -ex 'info registers'
```

## Serial bridge

Open the CDC port on the S3 composite USB device (typically `/dev/ttyACM*` on Linux or `COM*` on Windows) using the target baud rate and 8N1. You can use it while OpenOCD is running. The bridge forwards the baud rate and DTR/RTS control signals. Target-side UART framing is fixed at 8N1.

**1200 baud is reserved by default.** Setting that baud rate and clearing DTR puts the USB-side S3 bridge into download mode. If DTR is already clear, setting the baud rate can trigger download mode immediately. To communicate with a target at 1200 baud, set `BRIDGE_DOWNLOAD_MAGIC_BAUD` to 0 and rebuild and flash the USB-side firmware.

## Wireless configuration and DAP packet size

| Command | Over-the-air version | Use |
|---|---|---|
| `./tools/espconfig 64` | v4 | Comparison testing or client compatibility troubleshooting |
| `./tools/espconfig 128` | v5 | Default and recommended starting point |
| `./tools/espconfig 192` | v6 | Experimental. One readback failed in a 5 m test |

Rebuild and flash both ends after changing packet size. The host and slave must agree on the packet size, channel, and pairing material. Configure other slave variants separately. v4, v5, and v6 identify the wireless frame format. USB uses CMSIS-DAP v2 with a maximum endpoint packet size of 64 B.

The wireless role presets use channel 1 and start at 24 Mbps. Each end moves down one rate after two consecutive unicast MAC failures and up one after 128 consecutive successes. The available rates are 1, 6, 12, and 24 Mbps. Without the wireless role preset, the Kconfig default is a fixed 1 Mbps. Existing configurations override these defaults. For custom radio settings, also adjust the build checks `EXPECTED_RATE`, `EXPECTED_ADAPTIVE`, and `EXPECTED_CHANNEL`. These variables only validate the configuration. They do not change the firmware settings.

## Status LED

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

## Known limitations

- Wireless debugging supports CMSIS-DAP v2 Bulk over SWD only. HID and wireless JTAG are unsupported. Wired ESP-USB JTAG is a separate build option.
- DAP allows one outstanding request at a time. If a write times out and its result is unknown, read back the affected data before deciding whether to retry. Rebooting ends the session and removes the guarantee of deduplication across sessions.
- A cumulative serial acknowledgment confirms only that the peer queued the data. Weak signals can cause delays, dropped frames, or a lost link. A green LED confirms the wireless link only.
- Run only one host–slave pair per pairing group. Generate separate pairing material for each pair when using several pairs at once. The channel is configured manually.

## Documentation

- [Bring-up guide](docs/bringup.md) · [Architecture](docs/architecture.md) · [Wireless protocol](docs/protocol.md) · [Roadmap](docs/roadmap.md)
- [Testing procedure](docs/testing.md) · [Performance tools](tools/perf/README.md) · [Shared STM32F103 test firmware](firmware_test/stm32f103/README.md)
- [DAP performance and range](docs/results/dap-128-results.md) · [Serial reliability](docs/results/uart-reliability.md) · [Early V2 4 m baseline](docs/results/v2-4m-results.md) · [V1 archive](docs/archive/v1/firmware-audit.md)

Issues and pull requests are welcome. Before contributing, read the [ESP-IDF contribution guide](https://docs.espressif.com/projects/esp-idf/en/latest/esp32/contribute/index.html). Check all five configurations following the [build guide](.dsh/skills/esp-idf-build/SKILL.md), and verify behavior changes on hardware following the [flashing guide](.dsh/skills/esp-idf-flash/SKILL.md).

## Origins and acknowledgments

This project is derived from Espressif's [ESP USB Bridge](https://github.com/espressif/esp-usb-bridge) and carries over its composite USB, CDC, CMSIS-DAP, and reset control implementations. The project removes the upstream mass-storage and UF2 drag-and-drop flashing path and adds wireless transport and role-based dispatch. Thanks to viric for the approach in [PR #40](https://github.com/espressif/esp-usb-bridge/pull/40) to fixing output disable on the dedicated SWD GPIOs.

## License

[Apache License 2.0](LICENSE). Individual files retain their upstream notices.

- ESP USB Bridge portions © 2020–2026 Espressif Systems (Shanghai) Co Ltd.
- [CMSIS-DAP source code](components/debug_probe/DAP/) © 2013–2022 ARM Limited.
- Wireless layer and other modifications in this repository © 2026 Dbb.
