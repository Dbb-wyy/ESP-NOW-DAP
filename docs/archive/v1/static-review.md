> 历史快照，保留当时的结论、路径及版本假设。当前操作参见[联调手册](../../bringup.md)，实现参见[协议规范](../../protocol.md)。

# ESP-NOW-DAP 静态审阅报告

基线为 `main@7f9ff3c`。以下结论来自源码、版本化配置与文档。优先级按数据正确性、实际写入范围和正常使用受影响的程度排序。

## 问题清单

| 优先级 | 问题 | 触发条件、证据与建议 |
| --- | --- | --- |
| P1 | 无线从机拒绝新请求时可能丢掉旧请求序号 | 从机可在前一条请求尚未产生应答时接收新请求，例如主机已放弃等待前一条应答。新请求被 DAP 接收环拒绝后，RX 任务直接弹出 FIFO 队首，即使弹出的序号与失败请求不同也只记日志。TX 任务同样从队首取序号，旧应答因而可能被标成新请求的应答。应让序号和应答在同一条记录中传递，或确保失败只取消对应条目。同样地，应答入环失败目前只记日志，留在 FIFO 的序号会让后续应答错位。[拒绝请求](../../../components/bridge/bridge_slave.c) · [应答取序号](../../../components/bridge/bridge_slave.c) · [应答入环](../../../components/debug_probe/swd.c) |
| P1 | 主机重复接收同一序号的应答 | Wi-Fi 回调只判断最新发送序号和放弃标记。响应第一次入环后没有关闭本次接收资格，后续同序号响应仍可写入 USB 应答环并给二值信号量。若两个响应都入环，USB 发送任务可取到多余应答。若第二次给信号量发生在第一次消费之后，它还可能提前结束下一笔的等待。应将活动请求、应答提交和完成状态作为一次同步更新。[主机接收](../../../components/bridge/bridge_host.c) · [等待应答](../../../components/bridge/bridge_host.c) · [USB 取应答](../../../components/usb_device/eub_vendord.c) |
| P1 | C6 的 SWD 断开路径重置目标 RST 引脚 | C6 将 GPIO9 配为目标 RST 并初始化为开漏输出，默认 TDO 也使用 GPIO9。DAP Disconnect 经 PORT_OFF 调用清理函数并重置 TDO。随后的串口控制只调用 gpio_set_level，没有重新设定开漏输出。静态可确认另一组件重置了 RST 引脚且后续路径缺少恢复。目标板上电平和复位表现仍取决于 GPIO 驱动与接线。清理函数应仅释放当前探针实际拥有的引脚。[C6 配置](../../../sdkconfig.defaults.esp32c6) · [TDO 默认配置](../../../main/Kconfig.projbuild) · [DAP 断开](../../../components/debug_probe/DAP/Source/DAP.c) · [引脚清理](../../../components/debug_probe/debug_gpio.c) · [串口复位写入](../../../components/target_uart/target_uart.c) |
| P1 | 烧录工具扩大实际写入范围 | 包装脚本解析 `--yes`，实际调用固定传入该选项。批量 `--pair` 只检查存在 host 和至少一个 slave，仍向所有映射到的板提交任务。批量路径直接按 MAC 取变体，跳过单板路径的板卡芯片匹配。镜像自检只覆盖构建目录，不能代替板卡匹配。应共用设备校验，收紧 `--pair` 的集合并按调用参数传递确认选项。[包装调用](../../../tools/build_flash.sh) · [芯片匹配](../../../tools/flash.py) · [批量选择与提交](../../../tools/flash.py) · [工具手册](../../../tools/README.md) |
| P2 | 同一次供电内再次挂载 USB 会重复初始化有线 SWD 探针 | 每次挂载都会调用 probe_init。有线角色直接调用本地探针，SWD 初始化覆盖全局环形缓冲句柄并创建新任务。挂载路径没有先停止旧任务或释放旧环。若发生再次挂载，重复分配和任务创建由代码直接决定，旧任务具体阻塞或竞争情况取决于运行时序。[挂载入口](../../../components/usb_device/usb_device.c) · [有线回调](../../../components/bridge/bridge.c) · [SWD 初始化](../../../components/debug_probe/swd.c) |
| P2 | 从机可在本地复位定时器初始化前处理串口控制 | 初始化先注册无线串口控制回调，再调用本地目标启动。期间收到线状态命令会调用 bridge_apply_line_state，其延迟分支将定时器错误交给 ESP_ERROR_CHECK。应在资源就绪之后发布对应回调。实际窗口和重启表现取决于回调调度与 ESP-IDF 行为。[注册顺序](../../../components/bridge/bridge_slave.c) · [延迟与复位逻辑](../../../components/bridge/bridge.c) |
| P2 | 三处基础任务创建失败仍会报告启动成功 | UART、CDC 发送和 TinyUSB 主任务创建均未检查返回值。任务分配失败时调用者无法据此处理初始化失败。应与现有 LED 和 SWD 任务创建路径一样检查返回值，并处理此前取得的资源。[UART](../../../components/target_uart/target_uart.c) · [CDC](../../../components/usb_device/serial_bridge.c) · [TinyUSB](../../../components/usb_device/usb_device.c) |
| P2 | 构建包装器中的目标芯片只用于事后判定 | 脚本根据变体计算芯片，调用 build 时只传构建目录、SDKCONFIG 和 defaults，首次选芯片的步骤由 README 与手册单独提供。静态可确认包装脚本没有将芯片选择传给构建，干净检出的实际结果仍取决于 ESP-IDF 的配置来源。应显式处理首次选目标，并在构建之前核对复用配置。[构建与检查](../../../tools/build_flash.sh) · [首次构建手册](../../../.dsh/skills/esp-idf-build/SKILL.md) |
| P2 | 性能工具可能把只完成部分样本的会话报为成功 | 会话输出 TARGET_OK 后，至少解析出一个样本就记录状态 ok 并结束重试，忽略该次 classify 结果。常规退出码只看有无样本。中途超时的会话因此可留下部分数据并返回 0。应依据请求样本量、进程状态和重试过程分别判定，门槛比较前也应明确基线是否存在。[会话判定](../../../tools/perf/bench.py) · [门槛](../../../tools/perf/bench.py) · [退出判定](../../../tools/perf/bench.py) |
| P2 | README 对 1200 波特率复位对象的描述与实现冲突 | 中英文串口说明写的是目标 MCU 进入下载模式。代码截获该波特率并在 DTR 条件满足时重启 USB 侧桥芯片，普通线状态才通过回调转交目标侧。无线说明中“由 OpenOCD 等待超时”的表述也早于当前 USB 端点中止逻辑，应按当前源码修订并避免承诺 PC 工具的恢复时间。[串口说明](../../../README.md#串口桥) · [下载模式实现](../../../components/usb_device/serial_bridge.c) · [无线说明](wireless.md) · [主机中止请求](../../../components/bridge/bridge_host.c) |

## 覆盖表

下表是配置文件和条件编译所声明的默认组合。引脚依次列出 UART TX/RX、BOOT/RST、SWCLK/SWDIO 和 LED。

| 组合 | 调试与数据路径 | 板级默认引脚 |
| --- | --- | --- |
| S3 有线 | CDC 到本地 UART，vendor bulk 到本地 SWD。可选 ESP-USB JTAG | 5/6，4/7，17/18，48 |
| S3 无线主机 | CDC、波特率与 DTR/RTS、DAP 都经 ESP-NOW。角色路径不驱动目标 UART 或 SWD | LED 48 |
| S3 无线从机 | ESP-NOW 到本地 UART 和 SWD，角色路径不启动 USB | 5/6，4/7，17/18，48 |
| C6 无线从机 | ESP-NOW 到本地 UART 和 SWD | 7/6，10/9，4/5，8 |
| C3 无线从机 | ESP-NOW 到本地 UART 和 SWD | 1/2，6/7，4/3，LED 未配引脚 |

无线角色的共同 presets 声明信道 1、24 Mbps。无线与 JTAG 的组合由 bridge.c 的编译期检查拒绝。Kconfig 以 SoC USB OTG 能力开放角色，USB 组件注册则只列 S2/S3。README 的五个组合应作为发布覆盖范围，其他芯片需要分别核对配置是否可达及实现是否存在。[角色配置](../../../main/Kconfig.projbuild) · [USB 源文件选择](../../../components/usb_device/CMakeLists.txt) · [编译期检查](../../../components/bridge/bridge.c) · [S3 默认值](../../../sdkconfig.defaults.esp32s3) · [C6 默认值](../../../sdkconfig.defaults.esp32c6) · [C3 默认值](../../../sdkconfig.defaults.esp32c3)

| 位置 | 已追踪的行为 |
| --- | --- |
| main / bridge | 启动错误、角色分发、DTR/RTS 定时器、主从队列和响应配对 |
| wireless_link | 对端发现、活跃时间与业务派发分别使用的判断、发送锁和回调上下文 |
| usb_device | PHY/枚举与 mount、CDC 发送与复位、vendor 端点等待及恢复 |
| debug_probe | SWD/JTAG 分发、CMSIS-DAP 容量、环形缓冲、CPU 绑核和引脚释放 |
| target_uart | 接收任务、串口写入、初始化及 BOOT/RST 的开漏配置 |
| status_led | 禁用路径、引脚冲突、RMT 初始化、任务失败清理、会话状态更新 |
| tools / 文档 | 构建参数和裁剪、烧录选板与确认、统计口径、公开行为声明 |

## 证据不足的边界

- USB IN 端点提交后立即归还应答环的借用项。生命周期是否超出借用期取决于所解析 TinyUSB 版本、芯片驱动和 DMA 路径的所有权契约。当前静态证据能定位提前归还的位置。[USB 提交和归还](../../../components/usb_device/eub_vendord.c)
- 无线接收代码将已知对端 MAC 用于刷新在线时间，业务回调派发有独立条件。当前代码足以说明“LED 显示的对端”与“业务数据的允许来源”并非同一个判断。多板同时运行时实际出现的误连频率需要环境证据。[无线接收](../../../components/wireless_link/wireless_link.c)
- 串口数据可在 Wi-Fi 回调内进入 USB 入环等待或 UART 写入，CDC 与 SWD 的确共享无线发送资源。实际等待时间、Wi-Fi 丢包率、恢复时间和吞吐要绑定具体固件与硬件条件。README 的 IDF 最低版本同样需结合实际依赖求解结果判断。[共享发送锁](../../../components/wireless_link/wireless_link.c) · [USB 串口入环](../../../components/usb_device/serial_bridge.c) · [UART 写入](../../../components/target_uart/target_uart.c)
