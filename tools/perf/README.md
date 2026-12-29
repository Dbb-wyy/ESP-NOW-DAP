# 性能测量工具

在仓库根目录用 Python 3 运行。需要能访问 CMSIS-DAP USB 节点的 Linux 用户账户，并关闭占用探针或串口的进程。实测条件和验收口径见[测试规范](../../docs/testing.md)。

- `bench.py` 使用标准库，优先在 `PATH` 中找 OpenOCD，找不到时尝试 `/usr/bin/openocd`。推荐已验证的 0.12.0。安装 `lsusb` 可供环境检查枚举 USB 设备。仅 `--recover` 需要 pyserial 和支持 RTS 复位的主机控制台，显式用 `--host-console` 指定实际 by-id 路径。
- `uart_stress.py` 使用 pyserial、`/usr/bin/openocd` 和 `PATH` 中的 `arm-none-eabi-nm`。用实际 CMSIS-DAP 序列号指定 `--probe`，串口优先用 by-id 路径。固件构建、接线和命令示例见 [STM32F103 统一测试固件说明](../../firmware_test/stm32f103/README.md)。

## SWD 基准

```bash
# 仅检查环境与 USB 枚举，不发 SWD 请求
python3 tools/perf/bench.py --check

# 预览 OpenOCD 命令，不访问设备
python3 tools/perf/bench.py flash-program --target f1x \
  --elf firmware_test/stm32f103/build/demo.elf --dry-run
```

以下实测命令需要连接 F103。先将 `DAP_SERIAL` 设为实际探针序列号。默认目标是 `f4x`，F103 要显式指定 `--target f1x`。读测会暂停目标，结束后按测试要求恢复运行状态。准备同一目标 Flash 起始 32 KiB 的独立参考文件，优先用经核验的有线读回，校验文件大小后计算散列。

```bash
# REFERENCE_BIN 指向已核验的 32 KiB 参考文件
test "$(wc -c < "$REFERENCE_BIN")" -eq 32768 &&
  REFERENCE_SHA256=$(sha256sum "$REFERENCE_BIN" | cut -d' ' -f1) &&
  python3 tools/perf/bench.py bulk-read --target f1x --adapter-serial "$DAP_SERIAL" \
    --swd-khz 2000 --len 32768 --reps 5 --expect-sha256 "$REFERENCE_SHA256"

python3 tools/perf/bench.py rtt --target f1x --adapter-serial "$DAP_SERIAL" \
  --swd-khz 2000 --reps 30
```

| 用例 | 计量方式 |
|---|---|
| `rtt` | OpenOCD 对一次单字 `mdw` 计时，单位为 μs。初始化、暂停及样本间隔在该计时之外 |
| `bulk-read` | 记录 OpenOCD 的 `dump_image` 速率，单位为 KiB/s，核对大小及内容 |
| `bulk-write-ram` | 写入目标 RAM 并验证字节数，记录 OpenOCD 的 `load_image` 速率，单位为 KiB/s |
| `flash-program` | 每个样本单独运行一次 OpenOCD。秒数为进程墙钟时间，包含启动、目标编程、校验、复位和退出 |

批量读写另报 `effective_kibs`，用验证通过的字节数除以整轮耗时，包含初始化、校验、重试和恢复。未给 `--expect-sha256` 时，多次读回只比较本轮摘要是否一致，单次读回则用 OpenOCD 的 `verify_image`。正式对照使用独立参考摘要。RAM 写测需明确可覆盖的地址与长度，可通过 `--addr` 和 `--len` 指定，同时预留验证过程可能使用的目标工作区。

**烧录会覆盖目标程序。** 先确认目标可写，备份并核验原 Flash，再构建并使用对应的 ELF。为避免结果未知时继续写入，初次写测使用单样本及 `--retries 0`，失败后先读回或检查目标状态，再决定是否继续。测试完按要求恢复原片并比对。

```bash
python3 tools/perf/bench.py flash-program --target f1x --adapter-serial "$DAP_SERIAL" \
  --elf firmware_test/stm32f103/build/demo.elf --reps 1 --retries 0 --timeout 45
```

`--timeout` 默认 120 秒，每个 OpenOCD 进程单独计时。到期先请求终止，5 秒后仍未退出才强制结束。默认 `--retries 1`，RTT 和批量测试会重跑整个会话，烧录按样本重试。`--recover` 在有后续尝试、命中超时或探针访问失败分类时可向主机控制台发送 RTS 脉冲，引发复位。

JSON 和 Markdown 默认写入 `perf_out/`，包含参数、样本统计、首试和最终成功率、失败记录，以及最长连续失败次数。分类依据是进程退出状态和日志特征，用于指导排查。

| 分类 | 触发特征 |
|---|---|
| `hang_during_program` | 超时且有 `Programming Started`，未见 `Programming Finished` |
| `hang_after_target` / `hang_before_target` | 超时，按有无 `TARGET_OK` 区分。烧录流程本身不打印此标记 |
| `dap_dead` / `pipe_error` | 探针找不到、打不开、`CMD_INFO` 失败，或日志含管道错误 |
| `target_error_erase` / `target_error_write` / `algorithm_timeout` | 日志含对应的擦除、写入或算法超时信息 |
| `swd_margin_error` | 日志匹配设置目标寄存器失败 |
| `verify_failed` / `missing_verification` | 内容校验不一致，或缺少预期的成功校验记录 |

## 串口、波形和并发

`uart_stress.py` 读取并核对目标 Flash 中的镜像，再写 RAM 切换测试模式。使用配套的 demo ELF 和 BIN，测试应使用新输出目录。并发读回用 `--expect-sha256` 提供独立参考，配合 `--strict` 检查串口完整性和负载是否完成。模式切换或写入的结果未知时先核对状态。

每轮默认保存 `result.json`，含每次读回的大小和 SHA-256。异常数据和日志按检查结果保留。`--keep-raw` 留下完整读回、日志、串口捕获及波形 CSV。波形频率按目标时间戳计算。原片备份放入 `perf_out/backups/`，对照放入 `perf_out/baselines/`，结果放入 `perf_out/results/`。同一组对照保持目标镜像、请求时钟、负载和摆位一致。

## S3 本地诊断（开发分支）

无线主机编入[诊断 v1](../../docs/protocol.md)后，使用安装了 PyUSB 和 libusb 的 Python 运行 `python3 -B tools/perf/diag.py`。只接收一台 `303a:1002`，成功向标准输出写一份 JSON。使用设备级控制请求，不设置 USB 配置、不占用 DAP 接口。旧固件、超时、权限不足、存在多个匹配设备或版本不符时返回非零。无线断开但 USB 仍在线时，查看 `link_up`。实板并发与开销验收待完成。
