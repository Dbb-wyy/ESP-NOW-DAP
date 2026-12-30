# ESP-NOW-DAP

[简体中文](README.md) · **English** · [Quick start](#quick-start) · [Performance](#performance) · [Documentation](docs/README.md)

ESP-NOW-DAP turns two ESP32 boards into a wireless SWD probe. The host enumerates over USB as a **CMSIS-DAP v2 probe and a CDC serial port**. Flash firmware with OpenOCD, set breakpoints and inspect registers with GDB, and capture logs or telemetry through your usual serial tools.

```text
PC ── USB ── ESP32-S3  ··· ESP-NOW ···  ESP32-C6 ── SWD  ── MCU
                                                 └─ UART ──┘
```

The boards communicate directly over ESP-NOW and use encrypted unicast for application data. No router or custom PC service is required.

## Performance

The recommended setup pairs an **ESP32-S3 host with an ESP32-C6 target adapter and 128-byte DAP packets**. These measurements come from separate STM32F103 sessions using OpenOCD 0.12.

| Operation | Result | Conditions |
|---|---|---|
| Program, verify and reset | 3.51 s median, 5/5 passed | Full 64 KiB image, early V2 benchmark |
| Read one 32-bit word | 2.68 ms median, 5.23 ms P99 | Diagnostics build, short range, 200 reads, requested SWD clock of 2 MHz |
| Read flash | 35.37 KiB/s median, 10/10 verified | About 5 m, 32 KiB per read |
| Capture 30 Hz telemetry while reading flash | 60/60 blocks verified, no sequence gaps or CRC errors during capture | About 5 m, three 20 s runs on earlier 128-byte firmware |

**Concurrent serial operation in the diagnostics build needs a retest.** In the latest short-range run, the target started 306 frames and the PC received zero bytes. SWD passed while polling USB diagnostics. Range, obstructions and interference affect latency. Bidirectional stress tests have shown corrupt and missing frames. Use end-to-end integrity checks for loss-sensitive transfers.

[Diagnostics validation results](docs/results/v2-diagnostics.md) · [Flash and range benchmarks](docs/results/dap-128-results.md) · [Serial reliability](docs/results/uart-reliability.md)

## Quick start

Use an ESP32-S3 board with **native USB OTG**, an ESP32-C6 and an STM32F103 target. The steps below use Linux, Bash, Python 3, pySerial, [ESP-IDF](https://github.com/espressif/esp-idf) 6.0.2, OpenOCD and `gdb-multiarch`.

### 1. Flash both bridge boards

Connect both programming ports and close any serial monitors. Run the commands from the repository root. The scripts load `~/.espressif/tools/activate_idf_v6.0.2.sh` by default. For another installation, set `IDF_ENV` to the path of its activation script.

```bash
./tools/espconfig 128
```

The presets assume 16 MB of flash on the S3 and 4 MB on the C6. For a smaller S3, run `./tools/espconfig` and select its capacity under `Serial flasher config → Flash size`. Then run the following command and confirm the chip, MAC address and role at each prompt.

```bash
bash tools/build_flash.sh --keep-build host slave_c6
```

Build both boards from the same checkout so they share the generated `.local/wlink_pair.h`. Keep this file and any firmware containing its keys private. After rotating the keys, rebuild and flash both boards. [Build and port selection](tools/README.md)

### 2. Wiring

Power the target separately and use 3.3 V logic. SWD alone needs just the first three connections. Leave the F103 BOOT and reset pins disconnected.

| C6 slave | STM32F103 | Signal |
|---|---|---|
| GPIO4 | PA14 | SWCLK |
| GPIO5 | PA13 | SWDIO |
| GND | GND | Common ground |
| GPIO6 (RX) | PA9 (TX) | Target → computer |
| GPIO7 (TX) | PA10 (RX) | Computer → target |

Connect the S3’s **native USB OTG port** to the PC and power the C6. The PC should detect both CMSIS-DAP and a CDC serial port. A breathing green LED on each board indicates an idle wireless connection.

### 3. Start OpenOCD and GDB

```bash
openocd -f interface/cmsis-dap.cfg -c "transport select swd" \
  -f target/stm32f1x.cfg -c "adapter speed 2000"
```

Once OpenOCD identifies the Cortex-M3 and listens on port `3333`, open another terminal. Replace `firmware.elf` with the ELF file matching the program on the target.

```bash
gdb-multiarch firmware.elf -ex 'target extended-remote localhost:3333' \
  -ex 'monitor halt' -ex 'info registers'
```

This halts the target and displays its registers. Enter `continue` in GDB to resume execution. If detection fails, check ground, SWCLK and SWDIO, then retry with `adapter speed 500`.

### Serial bridge

Open the CDC port on the S3 composite device at the target baud rate using **8N1**. Keep the target running when collecting CPU-generated telemetry. The default configuration reserves 1200 baud. Selecting it with DTR low puts the S3 into download mode.

### Status LED

Breathing green indicates an idle wireless link. Blue indicates SWD, cyan indicates serial, and purple indicates both sessions are open. A yellow double flash signals recent link errors. Slow orange flashes indicate a disconnected link. [LED patterns and pin assignments](docs/configuration.md#english)

## Compatibility and limits

- Wireless debugging supports CMSIS-DAP v2 Bulk over SWD. HID and wireless JTAG are unsupported.
- The S3 and C3 target adapters and the single-board wired S3 build have passed compilation. Hardware results here cover the S3 host and C6 adapter.
- If a wireless write times out, read back the target state before retrying. A reboot clears the previous session’s duplicate detection state.
- Use one host and one target adapter per pairing group. Generate separate keys for additional pairs.

[Configuration](docs/configuration.md#english) · [Bring-up and troubleshooting](docs/bringup.md) · [Architecture](docs/architecture.md) · [Protocol](docs/protocol.md) · [Testing](docs/testing.md)

## License and acknowledgments

Based on Espressif’s [ESP USB Bridge](https://github.com/espressif/esp-usb-bridge), with Arm’s [CMSIS-DAP](components/debug_probe/DAP/) implementation. Distributed under the [Apache License 2.0](LICENSE). Individual files retain their upstream notices. Thanks to viric for the SWD GPIO fix described in [PR #40](https://github.com/espressif/esp-usb-bridge/pull/40).
