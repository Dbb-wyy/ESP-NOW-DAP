# 构建与烧录工具

以下命令从仓库根目录运行。配置和烧录在 Linux 上使用 Bash、Python 3 和 ESP-IDF，推荐已验证的 6.0.2。常用流程见[联调手册](../docs/bringup.md)，测量见[性能工具说明](perf/README.md)。

## `espconfig` 配置 DAP 包长

```bash
./tools/espconfig 128
bash tools/build_flash.sh --no-flash --keep-build host slave_c6
```

包长可选 64、128、192 B。不带参数时打开 S3 主机的 ESP-IDF 配置菜单。首次使用会初始化缺失的 `sdkconfig.r_host` 和 `sdkconfig.r_slave_c6`。工具仅将所选 DAP 包长同步至 C6，从机其余选项和其他变体各自配置。包长切换后重新构建并烧录两端。

## `build_flash.sh` 按角色构建和烧录

| 命令 | 行为 |
|---|---|
| `bash tools/build_flash.sh host slave_c6` | 先依次构建，再依次烧录，每块板分别确认。不指定角色时也使用这两项 |
| `bash tools/build_flash.sh --no-flash --keep-build host slave_c6` | 只构建，保留完整目录供增量编译 |
| `bash tools/build_flash.sh --no-build --keep-build host slave_c6` | 跳过脚本的显式构建，使用已有产物。底层 `idf.py flash` 仍可能触发构建 |
| `bash tools/build_flash.sh --dry-run host slave_c6` | 激活并检查 ESP-IDF 环境，打印计划，无构建、探测或烧录 |

角色有 `wired`、`host`、`slave_s3`、`slave_c6` 和 `slave_c3`。每个角色使用自己的 `sdkconfig.r_<variant>` 和 `build_r_<variant>/`。默认配置链由 `sdkconfig.defaults` 加相应的 `sdkconfig.defaults.wired`、`sdkconfig.defaults.wireless_host` 或 `sdkconfig.defaults.wireless_slave` 组成。无线构建会核对角色、目标芯片、初始速率、信道及自适应开关，默认期望 24 Mbps、信道 1、自适应开启。可用 `EXPECTED_RATE`、`EXPECTED_CHANNEL`、`EXPECTED_ADAPTIVE` 更改检查值。改变这些变量只影响校验，实际配置仍以角色配置文件为准。

无线组件配置阶段会调用 `tools/pair_key.py` 准备本地配对材料。两端应在同一工作树构建并保留 `.local/wlink_pair.h`。配对材料及含密钥的固件、ELF 和构建目录请保存在本地。

成功烧录后，或只构建且全部成功后，默认裁剪构建目录，保留烧录镜像与参数、配置 JSON、ELF、MAP 和指定日志。用 `--keep-build`（同 `--no-prune`）保留构建中间产物。裁剪时可加 `--gz-symbols` 将 ELF 和 MAP 压缩到 `symbols/`。裁剪后下一次构建需要全量重编。脚本遇到失败会停止后续角色，构建或烧录失败的角色保留现场。

`espconfig` 和 `build_flash.sh` 默认加载 `~/.espressif/tools/activate_idf_v6.0.2.sh`，可用 `IDF_ENV` 指定可由 Bash 加载的激活脚本。`flash.py` 启动烧录子进程时会尝试默认激活路径，也继承调用环境。使用其他安装时，直接运行 `flash.py` 前先激活相应环境。启动日志采集还需要当前 Python 能导入 pyserial。

## `flash.py` 核对板卡并烧录

烧录板卡前关闭串口监视器，优先用 `/dev/serial/by-id/` 路径。默认组合用 S3 主机和 C6 从机，`wired`、`host`、`slave_s3` 都用 S3，需用 MAC 区分角色。先核对芯片、MAC、角色和镜像，再确认写入。

```bash
python3 tools/flash.py --list
python3 tools/flash.py --probe
python3 tools/flash.py --variant host --dry-run
```

`--list` 只枚举串口。`--probe` 和单板或批量的 `--dry-run` 会用 `esptool flash-id` 查询设备，可能复位板卡。`--dry-run` 在写入前打印计划。单板有歧义时，再加 `--port` 并提供已核对的 by-id 路径。明确指定端口可覆盖已有角色映射。`--learn` 在单板烧录成功后更新 [`boards.json`](boards.json) 中的 MAC 映射，随后才检查启动日志。

烧录前会检查产物、源码时间戳和构建角色等元数据。烧录后采集 `build_r_<variant>/boot_flash.log`，检查角色启动日志及 panic、brownout 等异常特征。启动检查失败时先核对镜像与设备状态，再决定是否重刷或只重新采集日志。确认写入范围后可用 `--yes` 跳过提示，`build_flash.sh` 的 `-y` 和 `--yes` 会传递此选项。封装脚本对部分烧录或启动检查失败会再尝试一次。

```bash
python3 tools/flash.py --all --dry-run
python3 tools/flash.py --all --jobs 1
```

`--all` 按 MAC 映射处理所有已识别板卡，未映射的板卡会跳过。批量烧录前逐板核对探测结果与映射，尤其是同芯片的多个角色。`--pair` 额外要求至少一块主机和一块从机，也会处理其他已映射板卡。批量模式忽略 `--port` 和 `--variant`，默认并行烧录并逐板报告，`--jobs 1` 改为串行。两个不同 MAC 映射同一变体时拒绝执行。
