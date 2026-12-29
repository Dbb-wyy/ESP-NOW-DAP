> 历史快照，保留当时的结论、路径及版本假设。当前操作参见[联调手册](../../bringup.md)，实现参见[协议规范](../../protocol.md)。

# ESP-NOW-DAP 距离、速度与稳定性排查

2026-12-27 至 28 日 · 基线为 `main@7f9ff3c` 加工作区已有的主机、从机、SWD 和 USB 改动。两端使用 ESP-IDF 6.0.2 的无线角色配置。本轮保留固件行为，以实机对照和离线检查定位问题。

## 先看结论

| 现象 | 最有解释力的证据 | 先验证或处理什么 |
| --- | --- | --- |
| 能配对，稍远就烧不动 | 约 4 米处出现连续 38 次探针查询失败。灯只要求最近收到对端数据，低速信标就能满足，双向单播却固定在 24 Mbps | 分方向记录业务帧 RSSI、单播发送结果、超时与重传。固定位置对比 24、6、1 Mbps |
| 连续读写慢 | 无线每次只等一笔，历史 F407 一次 4 KiB 读有 88 次 DAP 往返。本次 F103 32 KiB 读从名义 5 到 6 MHz 只快约 1% | 先减少往返，再校准真实 SWCLK。把同一条命令的等待、执行和回传分开计时 |
| 失败后重连异常 | 实机 OpenOCD 报告 Disconnect 收到 Connect 应答。离线还发现配对不隔离业务、缓存没有会话标识、USB 的多请求共用一个截止时间 | 先修请求归属、取消和 USB 恢复，再增加并发。串口负载要和 SWD 隔离 |

**同一供电下从 4 米移回近处，间隔查询从 5/50 恢复为 50/50，连续查询 3,000/3,000，F103 读回恢复且内容相同。** 物理摆位和无线环境值得优先对照。固件中可复现的错误恢复问题又会放大一次通信失败的影响。缺少同环境、同目标、同负载的市售设备数据，不能据此分摊 PCB 和固件各占多少，也不能换算出极限距离。

## 本次上板记录

| 项目 | S3 主机 | C6 从机 |
| --- | --- | --- |
| 变体、构建目录 | `host` · `build_r_host` | `slave_c6` · `build_r_slave_c6` |
| 串口标识、当时端口 | `54E2053871` · ttyACM0 | `5C84367346` · ttyACM1 |
| 芯片、基准 MAC | ESP32-S3 v0.2 · `ec:da:3b:94:b2:f0` | ESP32-C6 v0.2 · `ac:eb:e6:da:7a:f4` |
| 镜像生成时间（上海时间） | 22:53:40 | 22:53:59 |
| `idf.py size` 总镜像 / 实际 bin 字节 | 832,339 / 832,464 | 979,528 / 979,888 |
| DIRAM 已用 / 总量（字节） | 129,369 / 341,760 | 150,404 / 452,112 |
| Flash 段（字节） | Code 596,994，Data 123,892 | Code 852,296，含只读数据 |
| 编译告警 / 写入哈希校验 | 2 条 / 3 段通过 | 0 条 / 3 段通过 |
| 启动日志 ELF 摘要前缀 | `39913d3d5` | `d296d1035` |
| 启动后空闲堆（字节） | 215,456 | 295,116 |

使用项目既有构建目录串行增量构建、重链并生成镜像，均检查目标、角色、全部产物和镜像时间。两份 ELF 摘要与构建前相同，启动信息里沿用了 11 月的编译时间。两端用串口分别烧写引导程序、原分区表和应用，均正常重启并识别到对方 MAC，信道 1、24 Mbps，关闭节能。12 秒启动采集中未见异常重启或栈错误。每端的 `build_skill.log`、`size_skill.log`、`flash_skill.log`、`boot_skill.log` 在对应构建目录中，后续构建可能覆盖。

主机首条告警为 `CMake Deprecation Warning at CMakeLists.txt:3 (cmake_minimum_required):`，另一条涉及 TinyUSB 对 FreeRTOS 头文件的依赖声明。C6 启动提示物理 Flash 为 16 MB，沿用镜像头声明的 4 MB。两块板的应用均放得下，未改分区。未对 STM32 写入程序。

### 版本和配置容易混淆的地方

- [Kconfig](../../../main/Kconfig.projbuild) 的默认值为 1 Mbps，根目录现有 `sdkconfig` 和 `build/config/sdkconfig.h` 也是 1 Mbps。[主机](../../../sdkconfig.defaults.wireless_host)及[从机](../../../sdkconfig.defaults.wireless_slave)预设均为 24 Mbps。两块实物这次的速率以各自的启动日志为准。
- [构建包装脚本](../../../tools/build_flash.sh)固定检查 24 Mbps，会拒绝有意构建的低速档。信道检查未锚定行尾，`CHANNEL=11` 也能匹配 `CHANNEL=1`。做速率和信道对照时应按每份配置的期望值精确匹配，并检查两端启动日志。
- 对照了 S3 有线、S3 主机、S3/C6/C3 从机五份生成配置。本次仅重建并烧写指定的 S3 主机和 C6 从机。旧 S3、C3 从机 ELF 仍含 `s_swd_seq_fifo`，当前 C6 ELF 已使用 `s_swd_pending` 和单个 SWD 任务。直接更换旧镜像会同时改变芯片和处理逻辑。
- [旧审阅](static-review.md)对独立序号 FIFO、主机重复交付同一应答的两项结论适用于旧版本。当前[主机接收](../../../components/bridge/bridge_host.c)和[从机处理](../../../components/bridge/bridge_slave.c)已处理了正常重传的去重，USB 空闲后的计时也已改为绝对截止时间。下面讨论剩余问题。

## 实机证据一 · 为什么会亮着连接灯却用不了

测试链路为 PC → S3 原生 USB OTG（`303a:1002`，`ECDA3B94B2F0`，CMSIS-DAPv2 接口 2）→ ESP-NOW 信道 1 → C6 → GPIO4/SWCLK、GPIO5/SWDIO、共地 → STM32F103。先测最简的往返。每次先向 S3 读取 USB 设备描述符作本地对照，再交替查询 DAP 包长和包数，核对 64 和 8 两种应答。这两条命令需要远端 C6 回答，完全不依赖 F103。计时从发送 USB OUT 到收到 IN，包含 USB 和两端处理，剔除描述符读取时间。

| 位置和负载，按先后顺序 | 正确 / 尝试 | 成功耗时中位数 | 成功最慢 | 最长连续失败 |
| --- | ---: | ---: | ---: | ---: |
| 初始近端，连续 | 3,000 / 3,000 | 0.725 ms | 6.002 ms | 0 |
| 约 4 m，有杂物和铁皮柜，连续 | 2,999 / 3,000 | 0.726 ms | 492.298 ms | 1 |
| 同位置，间隔查询 | 32 / 50 | 0.998 ms | 249.827 ms | 12 |
| 约 4 m，移开铁皮柜，间隔查询 | 46 / 50 | 0.923 ms | 249.671 ms | 4 |
| 移开铁皮柜，连续 | 3,000 / 3,000 | 0.725 ms | 4.922 ms | 0 |
| 移开铁皮柜，OpenOCD 失败后再做间隔查询 | 5 / 50 | 4.129 ms | 497.860 ms | 38 |
| 保持通电移近，间隔查询 | 50 / 50 | 0.869 ms | 1.509 ms | 0 |
| 保持通电移近，连续 | 3,000 / 3,000 | 0.709 ms | 4.798 ms | 0 |

每个字符代表一次间隔查询，按时间先后排列，每十次一组。`.` 为正常应答，`+` 为等了至少 200 ms 才成功，`x` 为 IN 失败。

```text
4 米有柜      .......... .......... ......xxxx xxxxxxxx.. x+...xxxxx
4 米移开①    xxxx+..... .......... .......... .......... ..........
4 米移开②    xxxxxxxxxx xxxxxxxxxx xxxxxxxxxx xxxxxxxx.. .+.xxxxxxx
通电移回近处  .......... .......... .......... .......... ..........
```

连续测试没有额外的成功后等待。间隔测试成功后等待 400 ms。两者在 IN 返回 `LIBUSB_ERROR_PIPE` 时都记录失败，清除端点停滞并等待 200 ms 后继续。初始近端的程序遇错即停，实际没有遇错。50 次是固定次数而非固定时长，连续样本也有相关性。各轮记录单独保留。移远刚开始的四次独立探测和随后十次短测的前六次也全部失败，现场确认 C6 有电、两端灯显示已连接。

- 有柜时的 50 次间隔查询中，读取 S3 本地描述符最慢 0.500 ms，提交 OUT 最慢 0.136 ms。18 次 IN 失败的总耗时中位数为 749.265 ms。连续测试里也有 256.216、492.298 ms 才成功，以及 745.554 ms 失败的请求。和[主机的三次尝试、每次等 250 ms](../../../components/bridge/bridge_host.c)及[超时后停滞 IN](../../../components/usb_device/eub_vendord.c)吻合。这里的失败率是**应用命令失败率**，不能作为空口丢包率。
- 有柜时 OpenOCD 在 `Error: CMSIS-DAP command CMD_INFO failed.` 处退出。移开后已识别 F103、完成 60 次单字读，第一份 8 KiB 读回未能完成。恢复时出现 `Error: error reading data: Pipe error` 和 **`Error: CMSIS-DAP command mismatch. Sent 0x3 received 0x2`**，即 Disconnect 收到 Connect 的命令号。再开一次 OpenOCD 仍在 CMD_INFO 失败。未把失败轮计入吞吐。一次运行里多行 Pipe error 可能来自同一端点，不能按行计数。
- 这组结果把至少一类故障缩小到 S3 提交之后、C6 回答返回之前的桥接路径。单独调低 SWCLK 无法排除这种故障。两次移开柜子的结果差异很大，无法把改善幅度归因于铁皮柜，也不能由几秒的连续测试推断长期可靠性。实机有应答错配的直接证据，发生在 USB、无线缓存还是上位机恢复环节，需要同步记录事务号才能定案。

## 实机证据二 · 速度由什么决定

使用系统 OpenOCD 0.12.0 和 `interface/cmsis-dap.cfg`、`target/stm32f1x.cfg`，按 USB 序列号限定探针，禁用 GDB、Tcl 和 Telnet 监听及目标脚本的 examine-end 钩子。初始 100 kHz，SWD DPIDR `0x1ba01477`，Cortex-M3 r1p1，设备 ID `0x00006410`，容量寄存器报告 64 KiB，向量表起始两字 `20005000 080020a5`。首次连接从运行态短暂停核，PC 为 `0x08001e60`，MSP 为 `0x20004fb0`，随即恢复运行。后续测量都在运行态请求，只读 Flash，无断点、无擦写、无目标复位。

**两次近端合计 1,520 次单字读通过组内比对。48 次从 `0x08000000` 起读回共 960 KiB，同长度的内容完全一致，长读的前 8 KiB 也相同。** 临时文件核对后自动清除。8 KiB 和 32 KiB 的 SHA-256 依次为 `9d8b704f873e4a14bcc0feaefdc0a69f4288b5a97ad43ddb02e6b40c84fccf8d`、`5eebbb7599c764611e8314ad45b1ac7f91724dffe9d206c87ff7fd65e143c9a7`。

| 请求 SWCLK | C6 延时计数 | 8 KiB 中位 KiB/s | 32 KiB 中位 KiB/s（最小至最大） | 长测单字读中位 / P99（ms） |
| --- | ---: | ---: | ---: | ---: |
| 0.5 MHz | 53 | 14.43 | 未测 | 3.096 / 5.704（短测） |
| 2 MHz | 13 | 27.78 | 24.55（23.83–25.89） | 1.985 / 5.870 |
| 4 MHz | 7 | 32.32 | 30.14（27.56–30.61） | 1.853 / 5.279 |
| 5 MHz | 5 | 未测 | 32.28（30.02–34.62） | 1.805 / 6.145 |
| 6 MHz | 5 | 未测 | 32.62（30.12–33.48） | 1.799 / 6.251 |

短测按 0.5→2→4→4→2→0.5 MHz 执行，每档 120 次单字、4 次 8 KiB。长测按 2→4→5→6→6→5→4→2 MHz 执行，每档 200 次单字、6 次 32 KiB。单字计时使用 OpenOCD 内部的 `time` 包裹 `capture mdw`，整块使用 `dump_image`，包含主机和文件开销。没有测 STM32 擦除、写入和校验总时间。

上表为移远之前的数据。保持供电移近后原样重复短测，三档 8 KiB 中位数依次为 15.08、29.34、33.75 KiB/s，另 360 次单字及 12 份读回已计入上面的合计。最后一次 OpenOCD 进入与退出均为 `running`。未启动 GDB，结束后确认无调试进程、3333/4444/6666 均无监听。S3 和 C6 保留信道 1、24 Mbps。

每轮都出现 `Warn : Using CMSIS-DAPv2 interface 2 with wrong class 255 subclass 255 or protocol 1`，可追到[接口描述符](../../../components/usb_device/usb_device.c)和[子类、协议](../../../components/usb_device/eub_vendord.h)。同样的描述符在近处可完成全部读回。SWD 变体可单独对齐常用 CMSIS-DAPv2 描述符，再回归 WinUSB 和共享此接口的 JTAG 变体。

### 三个能区分瓶颈的对照

1. **单笔固定等待。** 直接用 libusb 查询 DAP 信息的近端中位数为 725 µs，USB OUT 本身中位数仅 51 µs。另用 OpenOCD 交替执行 Info、一次 DP 读、一包 15 次 DP 读，各检查了 620 个返回前缀。在 4 MHz 下三者中位数为 1.619、1.643、2.260 ms。把同包 DP 读从 1 次增到 15 次，耗时中位数差仅 0.618 ms。批量放进同一笔命令有价值。两种上位机接口开销不同，差值不能直接当空口时间。
2. **USB 排队收益有上限。** 轮流查询包长、包数、能力和版本，批深度按 1、2、4、8、8、4、2、1 排列，每轮 512 个应答，共 4,096 个通过逐项核验。深度 1 和 8 的平均单包耗时分别约 945、784 µs，后者每秒完成量高约 21%。[主机中继](../../../components/bridge/bridge_host.c)仍然在得到当前应答或超时后才发下一笔，USB 宣告的 8 个包不代表无线并行 8 笔。
3. **时钟有量化。** [换算](../../../components/debug_probe/DAP/Source/DAP.c)按[CPU 频率和一次写脚开销](../../../components/debug_probe/DAP/Config/DAP_config.h)、[每次延时循环 3 周期](../../../components/debug_probe/DAP/Include/DAP.h)估计。用生成配置和真实 DAP 代码在 PC 上算得上表的延时计数。160 MHz 的 C6 上，5、6 MHz 都走慢速分支且计数为 5，32 KiB 中位数只差 1.1%。[方向切换](../../../components/debug_probe/debug_gpio.h)还会改 GPIO 复用和方向。编译后循环有访存，Wi-Fi 也能抢占。实际高低电平宽度及抖动需逻辑分析仪确认。建议近端先以名义 4 MHz 作对照，再试 5 MHz，不能据此保证写 Flash 也稳定。

### 独立的历史交叉检查

- 旧 F407 的 `perf_out/bottleneck-tjs6cd/headers-sync.log` 中，一次 4 KiB 读有 88 个 DAP_Transfer，其中 84 个带 12 次传输，平均每次往返搬 46.5 字节。[OpenOCD 0.12.0 队列计算](https://github.com/openocd-org/openocd/blob/v0.12.0/src/jtag/drivers/cmsis_dap.c#L1122-L1158)与该包长下的分组一致。当前 F103 数据没有逐包抓取，不沿用这个精确包数。
- 重算 `perf_out/firmware-opt/profile-{host,slave}.log` 的 128 对同序号、同命令记录。取其中 111 对 DAP_Transfer，主机发出到收回中位数 1,275 µs、P95 为 3,429 µs，从机执行中位数 425 µs。逐笔减去从机排队、执行和答复准备的时间，剩余部分中位数 804 µs、P95 为 3,020 µs，约占该段总时长的 73%。剩余部分包括两端驱动、等待与调度。
- [以前的速率对照](perf.md)中，F407、2 MHz、55,152 字节的 24 Mbps 写入通过 5/5，54 Mbps 通过 0/5，读速仅从 27.939 到 28.090 KiB/s。另一轮 8,552 字节的任务合并前后烧写中位数均为 2.071 s，调整后的 32 KiB 读中位数 24.74 KiB/s，重测 21.60 KiB/s。小幅单轮收益不足以定案。

## 距离 · 连接灯、速率和天线需要分别判断

[速率设置](../../../components/wireless_link/wireless_link.c)仅对已知的单播对端生效，信标使用默认广播速率。两端每秒广播一次。只要最近 3 秒听到对端任一帧就能[判为在线](../../../components/wireless_link/wireless_link.c)。即使一侧只能听见低速信标，单播命令或反向应答已不可靠，灯仍可能正常。主从双方的 `WIFI_PS_NONE` 设置和启动记录一致。两份生成配置的 `CONFIG_ESP_PHY_MAX_WIFI_TX_POWER` 均为 20，此值是配置上限，不能作为实测辐射功率。

按 [S3 数据手册表 6-4](https://documentation.espressif.com/esp32-s3_datasheet_en.pdf#page=71) 和 [C6 数据手册表 6-4](https://documentation.espressif.com/esp32-c6_datasheet_en.pdf#page=71)，芯片典型接收灵敏度如下，单位为 dBm。数值越负表示在相应测试条件下能接收更弱的信号。

| 接收端 | 1 Mbps 11b | 11 Mbps 11b | 6 Mbps 11g | 12 Mbps 11g | 24 Mbps 11g | 54 Mbps 11g |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| S3 | −98.4 | −88.6 | −93.2 | −91.2 | −86.0 | −76.5 |
| C6 | −99.2 | −90.0 | −94.0 | −92.6 | −86.8 | −77.6 |

同为 11g，24 降到 6 Mbps 对两颗芯片各有约 7.2 dB 的典型接收灵敏度差，两个方向不能相加。不同调制的测试条件有差别。实际链路还受发射功率、板载天线、摆位、多径、同频干扰和供电影响。当前 [Kconfig](../../../main/Kconfig.projbuild) 只有 1、11、24、54 Mbps。1 Mbps 可用于验证低速余量，6 和 12 Mbps 值得作为后续试验档。**本轮只测过当前 24 Mbps 单播，尚无降速后的实机结论。**

[无线层](../../../components/wireless_link/wireless_link.c)只注册接收回调，未采集对端 RSSI，未注册发送完成回调。调用返回成功只代表提交成功，发送回调的 MAC 结果仍不能保证 DAP 已处理。应区分未提交、MAC 发送失败、从机未入队、执行超时、回包失败、USB 未提交或未完成。参考 [ESP-NOW 收发与电源管理说明](https://docs.espressif.com/projects/esp-idf/en/stable/esp32s3/api-reference/network/esp_now.html)。

硬件对照应固定两端供电、天线高度和朝向、线束、SWD 线长及目标负载。先让天线端远离铁皮、电脑机壳和 USB 线，再只改一个变量。若使用带 PCB 天线的模组，核对载板净空和安装方式，参考 [乐鑫 S3 PCB 布局指南](https://docs.espressif.com/projects/esp-hardware-design-guidelines/en/latest/esp32s3/pcb-layout-design.html)。需要分辨天线与供电时，可测两端发射期间模组旁 3.3 V 的最低值，再与同摆位的另一套板交叉互换主机、从机。当前没有实测电压、RSSI、频谱或市售板原理图，尚不能判定某块开发板射频有缺陷。

## 稳定性 · 按影响排序的固件问题

### 1. 多套设备同时工作可能操作错目标，优先隔离业务

**源码确认，离线复现。** [协议头](../../../components/wireless_link/wireless_link_priv.h)只有类型、角色、8 位序号和子类型。[接收函数](../../../components/wireless_link/wireless_link.c)在检查消息类型之前学习首个符合宽松角色条件的 MAC。配对后只在刷新在线时间时比较 MAC，继续向业务回调派发其他来源的帧。[发送端](../../../components/wireless_link/wireless_link.c)未配对仍会广播，且[主机](../../../components/bridge/bridge_host.c)等候配对超时后仍执行发送。对端配置没有启用加密。

离线让从机先认识 A，再送入来自另一主机 B 的正常查询，B 的请求仍进入 SWD 队列，答复却仍按已学到的对端发出。未在现场使用其他设备。存在多套桥时，建议先限制为每个测试环境只启用一对。修复应只允许发现消息广播，校验协议标识、版本、角色和长度，业务双向绑定已确认的对端及会话。未配对、会话丢失或身份不符立即拒绝，必要时用有密钥的认证单播。MAC 筛选只能防误配。

### 2. 超时、USB 复位及迟到应答可能破坏请求顺序

**实机观察到错配，离线复现三种可导致错配或超时丢失的时序。** [DAP 宣告可缓存 8 包](../../../components/debug_probe/DAP/Config/DAP_config.h)，[主机队列也能收 8 包](../../../components/bridge/bridge_host.c)，但 [USB OUT](../../../components/usb_device/eub_vendord.c) 和 [IN 工作任务](../../../components/usb_device/eub_vendord.c)只共享一份截止时间和一个中止标记。

| 离线事件顺序 | 当前结果 | 正确性要求 |
| --- | --- | --- |
| 主机已接收 A、B，A 成功后 B 超时 | A 的正常答复清掉 B 的截止时间，B 失败无法触发 STALL | 每个已接收的请求都必须有结果，或明确取消整个后续队列 |
| A 失败，B 的结果在 IN 任务下一次轮询前就绪 | 先取到数据会清掉 A 的中止标记，B 可能顶替 A | 先处理排在前面的失败，禁止跨越失败交付 |
| USB 复位后，旧无线答复到达 | [复位](../../../components/usb_device/eub_vendord.c)把端点清成 0，后台仍向模拟的 0 号端点提交 | USB 重置时让旧请求、应答及提交失效，新连接不能继承旧结果 |

还有三处容易放大故障。

- 首次配对等待上限 2 s，再加三次各 250 ms，合计可达约 2.75 s，尚未包括队列等待。USB 兜底在 OUT 后 2 s 就到期。约 50 ms 一次的超时轮询并不会取消中继任务，PC 已经看到失败时后端仍可能发起操作。立即提交失败时，三次尝试还可能紧挨着耗尽。
- OUT 零长度直接退出且未重新挂接，传输结果参数也被忽略。队列满或忙等 100 ms 后失败可进入 [eub_abort](../../../components/usb_device/eub_abort.c)。应区分取消、暂时没空间、断开和真正的不可恢复错误。
- IN 提交后立刻归还环形缓冲，完成回调不管理数据。核对本地 TinyUSB 的 `src/portable/synopsys/dwc2/dcd_dwc2.c` 第 384、585、883 行，驱动保留传入地址供 DMA 或后续填 FIFO 使用。[项目已打开 DMA 配置](../../../components/usb_device/tusb_config.h)。缓冲过早复用有条件风险，本次未证明数据已被覆盖。

建议先让 USB 层按连接代次和请求次序逐笔收尾。短期可以只宣告 1 个包，同时在忙时暂停接收下一笔 OUT，完成后再挂接。IN 数据持有到完成或明确取消。超时、复位、掉线时同步作废未开始的请求，明确报告已发送但结果未知的写操作。单独增加重试次数会延长最坏等待。

### 3. 已能处理紧邻重试，仍缺少跨重启和迟到保护

**源码确认，离线复现。** [从机](../../../components/bridge/bridge_slave.c)维护待处理序号表，只保留最近完成的一次应答。[主机](../../../components/bridge/bridge_host.c)按当前序号和等待状态接收，对过长应答做截断，没有核对会话、命令或应答结构。普通顺序 255→0、立即重发、错误序号拒收、同笔重复应答都通过测试。

- 先完成 0、再完成 1，此时迟到的 0 会再次执行。实际发生概率取决于无线延迟和发送顺序。
- 若从机缓存的最后序号为 0，主机单独重启从 0 重新计数，即使换了命令也可能得到旧答复。反过来，从机重启会丢掉去重状态。只扩大序号不能处理单侧重启。

建议双方协商新的会话标识，使用较长的单调事务号，保存最近已执行请求的内容及答复。内容不符、旧会话或超出缓存范围时明确报错。会话失效后先重建目标状态，对结果不明的写操作要求核对，防止盲目重放。

### 4. DAP 长度、能力声明与复位行为

- **静态确认。** [探针入口](../../../components/debug_probe/swd.c)没有传入实际请求长度和应答容量。[从机](../../../components/bridge/bridge_slave.c)在执行后才判断结果是否超过数组。[SWD Sequence](../../../components/debug_probe/DAP/Source/DAP.c)、[Transfer](../../../components/debug_probe/DAP/Source/DAP.c) 和 [TransferBlock](../../../components/debug_probe/DAP/Source/DAP.c)按报文内的计数处理。应在产生引脚动作前完整校验输入与最大输出，拒绝截断或超容量命令，并让有线和无线走同一受检入口。本次未向板上发送异常长度请求。
- **实机能力位及离线执行确认。** OpenOCD 看到 `Atomic commands supported`，[代码固定置位](../../../components/debug_probe/DAP/Source/DAP.c)，实际走 `DAP_ProcessCommand`，跳过[组合命令入口](../../../components/debug_probe/DAP/Source/DAP.c)。四种本地探针配置执行包裹 Info 的组合命令都返回无效命令 `0xff`。先清除未实现的能力声明，完整支持时再恢复。参照 Arm 的 [DAP_Info](https://arm-software.github.io/CMSIS-DAP/latest/group__DAP__Info.html) 和 [Atomic Commands](https://arm-software.github.io/CMSIS-DAP/latest/group__DAP__atomic__gr.html)。
- **静态确认。** [Delay](../../../components/debug_probe/DAP/Source/DAP.c)的零值进入 [无符号先减循环](../../../components/debug_probe/DAP/Include/DAP.h)会下溢并长时间占用执行任务。当前任务链也没有能打断正在执行的 Transfer 的独立取消路径。应为空延时快速返回，给长操作设置可检查的取消条件。
- [nRESET 输出为空且输入固定为 0](../../../components/debug_probe/DAP/Config/DAP_config.h)，自定义 ResetTarget 未实现。时间戳时钟为 0 时，[SWJ_Pins](../../../components/debug_probe/DAP/Source/DAP.c)的非零等待退化为 1。串口 DTR/RTS 控制是另一条路径。不能假设调试器的硬件复位和复位下连接可用。参照 [Arm SWJ_Pins](https://arm-software.github.io/CMSIS-DAP/latest/group__DAP__SWJ__Pins.html)。

### 5. C6 引脚和连接生命周期

[SWD 初始化](../../../components/debug_probe/debug_gpio.c)按 [掩码](../../../components/debug_probe/debug_gpio.h)分配两个输出槽，只填写了 SWCLK，剩余槽被零初始化为 GPIO0。ESP-IDF 6.0.2 的 `esp_driver_gpio/src/dedic_gpio.c` 第 279–285 行会逐项路由，删除时还会逐项关闭输出。引脚分配的返回值未检查。

[断开](../../../components/debug_probe/debug_gpio.c)无条件重置 TDI、TDO，引脚配置中 C6 的 TDO 和 [UART 目标 RST](../../../sdkconfig.defaults.esp32c6) 都是 GPIO9。[UART 初始化](../../../components/target_uart/target_uart.c)设置开漏，之后的[控制函数](../../../components/target_uart/target_uart.c)只写电平。连续 Disconnect 还会再次向驱动传入已释放的两个句柄。四种配置的离线驱动桩都看到 GPIO0 和两次失效句柄删除，C6 还看到对 RST 的重置调用。当前实物只要求接 SWCLK、SWDIO 和地，未测 GPIO9 波形，也未在实机故意重复断开。

应仅申请使用中的引脚，检查每次分配，按所有权清理一次并置空句柄。重复 Connect/Disconnect、USB 重枚举和目标 UART 复位都要回归。当前[无线从机](../../../components/bridge/bridge_slave.c)已保证专用 GPIO 的初始化和执行在同核，后续移核也应一起移。[有线模式的再次挂载](../../../components/usb_device/usb_device.c)仍可能[重复创建缓冲和任务](../../../components/debug_probe/swd.c)，无线主机有单独的启动保护。

### 6. Wi-Fi 回调和串口会相互拖延

本次未施加并发串口负载，以下为源码确认的阻塞点和数据丢失风险。它们不能直接解释这轮空闲串口的 4 米失败。

- [Wi-Fi 接收回调](../../../components/wireless_link/wireless_link.c)直接调用[串口处理](../../../components/bridge/bridge.c)。主机的 [CDC 环形缓冲](../../../components/usb_device/serial_bridge.c)满时可等 10 ms，再延迟 10 ms。从机的 [UART](../../../components/target_uart/target_uart.c)没有 TX 缓冲，直接写入可能等待 FIFO 空间。应答缓存命中还会在回调里[重新发送](../../../components/bridge/bridge_slave.c)，与其他发送者共用无限等待的互斥锁。
- [UART 事件任务](../../../components/target_uart/target_uart.c)每个事件后休眠 10 ms，一次最多 2,048 字节，[无线发送](../../../components/wireless_link/wireless_link.c)在锁内最多连交 9 个分片。串口数据和控制没有逐片确认或可靠重组。主机 CDC 发送任务空闲等待 100 ms 后[又休眠 100 ms](../../../components/usb_device/serial_bridge.c)，也会拖慢突发数据。
- [从机先发布串口控制回调](../../../components/bridge/bridge_slave.c)，随后才初始化[控制定时器](../../../components/bridge/bridge.c)。过早到达的线状态命令有机会触发错误检查。1200 波特率结合 DTR 的[特殊下载模式](../../../components/usb_device/serial_bridge.c)重启的是 USB 侧 S3。UART、CDC 及 TinyUSB 部分任务创建未检查返回值。
- 建议回调只校验、复制和非阻塞入队。由专门任务公平调度调试、串口及控制消息，限制连续串口分片数，给关键线状态提供确认，记录队列峰值和丢弃次数。初始化资源后再发布回调。

### 7. 连接灯和性能脚本会漏报问题

- [在线时间戳](../../../components/wireless_link/wireless_link.c)使用 `now | 1` 来避开 0。偶数毫秒内立刻检查时，时间戳在未来 1 ms，无符号差值下溢，离线可复现短暂误判。[活动灯时间戳](../../../components/status_led/status_led.c)也有同类逻辑。建议独立设置有效标志。蓝色灯由[命令到达](../../../components/bridge/bridge.c)更新，未核对连接结果。应把最近见过信标和最近双向业务成功分开显示。
- 用模拟 OpenOCD 输出检验 [bench.py](../../../tools/perf/bench.py)，要求 100 次、只得到 1 次后进程超时，仍得到 `status=ok` 且失败列表为空。[缺失基线](../../../tools/perf/bench.py)也可能显示门槛通过。本轮另行检查退出码、样本数、状态和读回内容。建议区分完整、部分、失败和无基线，分别报告首试与恢复后成功率。连续样本很多时，额外报告固定间隔探测和最长连续失败。
- [批量烧录](../../../tools/flash.py)和[包装脚本](../../../tools/build_flash.sh)需要单独核对设备集合、角色、芯片和确认参数。此次按两块指定开发板的 USB 串口标识、实际芯片和 MAC 逐块匹配，未使用批量选板。

## 修复顺序与验收方法

| 顺序 | 改动 | 验收证据 |
| --- | --- | --- |
| 1. 保证目标和应答正确 | 绑定对端与会话，去掉业务广播，保护 DAP 输入输出长度，修复 USB 顺序及取消，修复重复释放 | 两套桥互不串扰，迟到、重放、复位和队列满时不会交错应答，失败后可重新枚举连接。用计数桩确认同一写事务最多执行一次，跨重启结果不明时明确报错 |
| 2. 区分无线与执行问题 | 两端分方向记录每类帧 RSSI、MAC 成败、提交错误、队列深度、尝试次数、执行时间，USB 按事务记录接收、提交、完成和取消 | 空闲后汇总，避免逐包打印干扰时序。一次超时能在两端日志对应起来，区分请求没到、从机执行慢、答复没回和 USB 未完成 |
| 3. 找出可用距离 | 同一对板、同一位置先交替测 24 和 1 Mbps，再测 6、12 Mbps。分别固定速率对照信道 1、6、11。保留原始摆位和供电记录 | 每档至少交替三轮，覆盖近处和 4 米，连续 3,000 次、间隔 50 次和一致性读回都要做。看成功率、最长中断、P99、恢复时间和包括失败在内的有效吞吐 |
| 4. 提速 | 先校准 SWCLK 和方向切换。评估 128 字节逻辑 DAP 包，USB 全速物理端点仍为 64 字节 | [端点](../../../components/usb_device/eub_vendord.h)、[桥层](../../../components/bridge/bridge_priv.h)、[探针](../../../components/debug_probe/include/debug_probe.h)分开管理长度。验证多包拼接、恰好 64 字节时的传输结束、必要的零长度包、短包、取消及新协议头后仍可装进单个无线帧。实测往返数与整次烧写校验用时 |
| 5. 压测 | 加入串口满载、主从单独重启、USB 拔插、空闲后重新连接 | 记录每次失败、数据一致性、丢弃和堆余量。仅在专用可覆盖的测试目标上另做实际写入、校验及恢复运行测试 |

建议将“成功校验的字节数 ÷ 含失败和恢复的总用时”作为跨距离的主要速度指标。单看成功样本的平均延时或 PHY 标称速率，很容易错过本次观察到的长时间中断。

## 复核入口与证据范围

- [离线回放脚本](../../../tools/perf/replay.py)和[场景](../../../tools/perf/replay.c)从当前文件提取相关 C 函数，使用模拟时钟、无线提交、队列和 USB 端点，验证指定事件顺序，无硬件 I/O。运行 `python3 tools/perf/replay.py` 查看结果，`--strict` 在发现问题时返回 1。源码结构改变后，需同步更新提取边界。回放无法推断现场发生频率。
- 本次重复运行结果一致。**14 项中 5 项通过，9 项未满足预期，严格模式退出 1。** 通过项为立即重试复用缓存、顺序回绕、主机拒绝错误序号、重复应答只交一次、单独一笔超时可停滞 IN。未通过项为未配对广播、时间戳误判、其他主机的请求入队、迟到请求再次执行、单侧重启错用缓存，以及 USB 两种交叠超时、复位后迟到答复、空 OUT 未重挂。每项标记表达的是预期行为。不能按九个独立实机故障计数。
- 既有本地回归 `perf_out/firmware-opt/check_slave.py` 和 `perf_out/dap-recovery/check_state.py` 通过。四种本地探针配置另用 DAP C 源码和 GPIO 驱动桩核查，由 `probe_check.py` 记录。未做高风险错误报文的实机测试。
- 本机证据目录为 `perf_out/audit-20261227/`，延用第一天的日期。目录受 Git 忽略，换一份仓库将没有这些原始数据。上文已给出核对所需的关键数值。没有保留 F103 的原始程序转储。

| 要核对的内容 | 本机证据目录中的文件 |
| --- | --- |
| 近端及重新移近的 USB 对照 | `info-near.csv`、`burst.csv`、`interval-back-near.csv`、`survey-back-near.csv` |
| 4 米有柜，再移开柜子 | `survey-4m-long.csv`、`interval-4m.csv`、`interval-4m-clear.csv`、`survey-4m-clear.csv`、`interval-4m-clear-repeat.csv` |
| 目标识别、读回、超时与命令号错配 | `attach.log`、`probe.log`、`first.txt`、`extended.txt`、`read-second.log`、`read-clear-4m.log`、`read-clear-4m-retry.log`、`back-near.txt` |
| 测量方法与离线输出 | `latency.c`、`survey.c`、`interval.c`、`burst.c`、`summarize.py`、`measure.py`、`read_window.tcl`、`extended.py`、`clock_scan.tcl`、`probe-check.log`、`replay.log` |
