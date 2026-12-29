# S3 主机 + C6 从机 + STM32F103 联调

适用于 [V2 单笔协议](protocol.md)。[首轮 4 米实测](results/v2-4m-results.md)使用 64 B。当前默认 128 B，见[包长和距离对照](results/dap-128-results.md)。先做近端、单目标、单探针验证，后做距离、速率和板卡对照。新 S3 到手时，先考虑用原始镜像做新旧板对照，避免同时改变硬件和协议。

## 切换无线 DAP 包长

在仓库根目录运行 `./tools/espconfig`，进入 **END-config → Wireless link → Wireless DAP packet size**，选择 64、128 或 192 B，保存退出。脚本打开 host 菜单，仅将包长同步给 slave_c6。首次使用会初始化缺失的角色配置。旧版 64 B 和双开关 192 B 配置请先通过该入口迁移。直接使用 ESP-IDF 菜单时，须分别修改两端的角色配置。

也可以直接运行 `./tools/espconfig 192`，数字可换为 64 或 128。配置保存在 sdkconfig.r_host 与 sdkconfig.r_slave_c6。接好两块烧录串口，运行 `bash tools/build_flash.sh --keep-build host slave_c6` 成对编译烧录。保留构建目录可加快后续切换。第 2 节介绍如何核对实际包长。

## 1. 两块桥板

已烧好冻结版时直接从第 2 节开始。首次构建先加载 ESP-IDF 6.0.2 环境，在仓库根目录运行 `bash tools/build_flash.sh --no-flash --keep-build host slave_c6`。核对两端 sdkconfig 的包长和信道，确认共用本地配对文件。若已按上一节完成成对烧录，直接进入第 2 节。单独执行 `tools/flash.py` 时会尝试加载默认的 ESP-IDF 6.0.2 激活脚本，未读取 `IDF_ENV`。下方两条 flash 命令会写入桥板。

- 以下路径和设备标识来自原测试环境，其他电脑请换成本机检出目录与实读标识。原版对照工作树为 `/home/dbb/Workspace/ESP32/ESP-NOW_DAP`。标签 `baseline-s3-c6-24m-20261228`，原包位于该树 `perf_out/baselines/baseline-s3-c6-24m-20261228/`。回退时成对恢复。硬件对照不要重编原版代替原包。
- V2 工作树 `/home/dbb/Workspace/ESP32/ESP-NOW_DAP-v2`。主从都烧 V2，保留 `.local/wlink_pair.h`。当前构建的 S3 主机为 16 MB Flash，灯 GPIO48，C6 从机为 4 MB Flash，灯 GPIO8。新板若实际 Flash 更小，需先更改该板配置并重新构建。灯不亮时以串口日志和探针往返判断。
- 先只插 S3 与 C6 的烧录串口。`--list` 仅枚举，探测阶段可能复位开发板。上次主机串口标识 `54E2053871`，芯片 `ec:da:3b:94:b2:f0`。从机串口标识 `5C84367346`，芯片 `ac:eb:e6:da:7a:f4`。当次核对芯片、MAC、Flash、USB by-id 及角色。`tools/boards.json` 的 `...:f5:54` 在两个工作区定义不同，不做批量烧录。新板以本次实读为准。

```bash
# 在当前 V2 仓库根目录执行，下文的设备标识仅为原测试板示例
git status -sb
python3 tools/flash.py --list
# 先将 S3_PORT、C6_PORT 设成本次识别的 /dev/serial/by-id/... 完整路径
python3 tools/flash.py --variant host --port "${S3_PORT:?}" --capture 10
python3 tools/flash.py --variant slave_c6 --port "${C6_PORT:?}" --capture 10
```

显式 `--port` 可覆盖历史角色映射，必须看清提示中的真实 MAC。脚本使用 IDF 的 flash 目标，可能按当前源码增量重编。做逐字节对照前核对实际镜像哈希。不要把主机 USB OTG 口当成烧录串口。不要把相同组的其他从机同时上电。

## 2. 先隔离无线和目标

在 V2 仓库根目录执行，需安装 C 编译器、libusb 开发包和 OpenOCD。

1. 先不接 F103，主从相隔 0.5–1 米无遮挡，观察两端 `Peer discovered`、`gen`、`up`、速率以及 `mac_fail`。主从的代次数值不要求相等。启动日志里的 `Link up as` 只表示本机初始化完成。仅有广播 RSSI 且长期没有单播，优先排查版本、组、信道、首选对端和单播速率。
2. 接 S3 原生 USB OTG。使用本次 DAP 的 USB 序列号，本次基线主机为 `ECDA3B94B2F0`。退出 OpenOCD 等占用接口 2 的程序。以下工具仅作测量，不是调试必需软件。它交替读取 DAP 包长和包数，独立计时本地 USB 描述符请求。选择 192 B 实验档后，下面两条查询命令改用 `v2-192`，预期 192/1。默认 `v2-128` 预期 128/1，64 B 对照用 `v2` 预期 64/1，旧原包用 `v1` 预期 64/8。

```bash
mkdir -p perf_out/tmp perf_out/results
cc -std=c11 -O2 -Wall -Wextra -Werror tools/perf/interval.c -lusb-1.0 -o perf_out/tmp/interval
DAP=ECDA3B94B2F0   # 新主机改用实读序列号
run=$(mktemp -d perf_out/results/radio-XXXXXX)
perf_out/tmp/interval "$DAP" 50 v2-128 > "$run/interval.csv"
perf_out/tmp/interval "$DAP" 3000 v2-128 --continuous > "$run/continuous.csv"
```

间隔模式在成功后等 400 ms、NO_INFO 后等 200 ms、PIPE 后清 IN HALT 再等 200 ms。连续模式不加延迟。任一失败都返回非零。描述符或 OUT 出错、IN 非 PIPE 错误、长度或内容不符时停止并保留已测数据。PIPE 行是本次失败，清除 HALT 只服务于下一笔。若刚发生超时，先记录现场再恢复。

## 3. 原版 OpenOCD 与 GDB Server

C6 GPIO6 接 F103 PA9（TX），GPIO7 接 PA10（RX），串口使用 3.3 V 电平。C6 的 GPIO4 接 SWCLK、GPIO5 接 SWDIO，双方共地，F103 正常供电。只接 SWD 时不连接 BOOT/RST。先用 500 kHz 读身份和容量，保留 F103 原有 Flash。上次设备的 DPIDR 为 `0x1ba01477`，设备 ID 为 `0x00006410`，容量 64 KiB。换目标时数值可能不同。

```bash
openocd -f interface/cmsis-dap.cfg -c "adapter serial $DAP" -c "transport select swd" \
  -f target/stm32f1x.cfg -c "adapter speed 500" \
  -c 'stm32f1x.cpu configure -event examine-end {}' \
  -c 'tcl_port disabled' -c 'telnet_port disabled' -c 'gdb_port disabled' \
  -c 'init; poll; mdw 0xe0042000 1; mdh 0x1ffff7e0 1; shutdown'
```

再验证标准 GDB Server。第二个终端可以用本机已有的 ARM GDB 或 gdb-multiarch。单步、停核会改变运行状态，先确认当前测试允许。检查连接、寄存器、单步、继续、重新连接，长时间空闲后重试。退出 GDB 和 OpenOCD 后再执行独占式测试。

```bash
openocd -f interface/cmsis-dap.cfg -c "adapter serial $DAP" -c "transport select swd" \
  -f target/stm32f1x.cfg -c "adapter speed 2000"
# 另一个终端
gdb-multiarch -ex 'target extended-remote localhost:3333' -ex 'monitor halt' -ex 'info registers'
```

## 4. 距离、速度、恢复

以下 `bench.py` 用例会执行 `halt` 并可能保持停核，首轮先记录目标原状态，结束后对原本运行的目标用 OpenOCD `resume` 恢复。不要同时开启 GDB。连续读与原始运行态读应分列。从当前目标的可信备份计算前 32 KiB 的 SHA-256，将十六进制摘要赋给 REF_SHA256。

```bash
python3 tools/perf/bench.py rtt --target f1x --adapter-serial "$DAP" --swd-khz 2000 --reps 200 --retries 0
python3 tools/perf/bench.py bulk-read --target f1x --adapter-serial "$DAP" --swd-khz 2000 \
  --len 32768 --reps 6 --retries 0 \
  --expect-sha256 "${REF_SHA256:?请设置当前目标前32KiB的参考摘要}"
```

- 每档同位置、同朝向、同供电、同信道，近处、4 米无遮挡、4 米有柜、回到近处，每点至少三轮。记录两端日志与测试时间。先跑 V2 自适应，再对比 V2 固定 24、固定 1，必要时加 6、12。对照 V1 时记录协议与加密开销一起变化。只验证二手板时使用同一份原始 V1 固件，旧→新→旧交替。
- 观察 `beacon_dbm` 与 `unicast_dbm`、两个方向的 `mac_fail`、`retry`、`dap_fail` 和 `rate`。该字段是本板成功设置的单播速率，不能证明每个物理帧的实际速率。若 MAC 成功高而业务失败，继续看从机执行、主机收包和 USB。若仅连续读快而间隔查询差，记录空闲后首笔、P99 与最长中断。不要靠灯色归因。
- 固定档通过各角色对应的 `idf.py ... menuconfig` 选择。固定 24 关闭 `WLINK_ADAPTIVE`，固定 1 选择 `WLINK_TX_RATE_1M`。`EXPECTED_RATE=1 EXPECTED_ADAPTIVE=n bash tools/build_flash.sh --keep-build --no-flash host slave_c6` 只校验所选配置并编译，不修改速率选项。恢复 24 起步并开启自适应后用默认构建命令。
- 失败演练先用 DAP_Info。主从分别重启、USB 重插、上位机退出、从机断电后恢复，并测一轮 CDC 并发。若 IN 停滞，先保留日志，终止调试进程，测试重新连接。若仍停滞，恢复原生 USB 总线连接并重新核对身份。丢失写应答属于结果未知，重新连接后先读回，不直接整笔重发。
- 先完成身份、只读校验、重连和恢复，再安排可覆盖目标的实际擦写和验证。吞吐以成功校验的字节数除以含失败、恢复和重试的总时间。记录首试结果、最长失败、P50/P95/P99、两端最低堆和栈余量。详细门槛见[测试规范](testing.md)。
