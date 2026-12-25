# CONFIG — 策略配置说明（SPEC §4）

本文件是 **android-debug-mcp** 的全部策略键参考。键来源以 `android_debug_mcp/data/defaults.toml` 为准（**与源码一致**，
验收依据）；产品代码**禁止**把任何阈值/次数/路径写成字面量，一律经 `config.get_policy(key)` 读取。

## 1. 覆盖优先级（高 → 低）

```
环境变量 ADM_CONFIG_PATH（指向一个 TOML 文件）
  >  包内 android_debug_mcp/data/defaults.toml（wheel 自包含，随 package-data 分发）
  >  源码树 config/defaults.toml（包内数据缺失时回退，editable/开发树）
  >  代码内置默认
```

- `ADM_CONFIG_PATH` 指向的 TOML **只覆盖其中写出的键**；未写出的键沿用 `android_debug_mcp/data/defaults.toml` 默认值。
- `android_debug_mcp/data/defaults.toml` 是**包内规范默认**（`src/android_debug_mcp/data/defaults.toml`）；`pip install .` 或安装 wheel 后仍可读（不再依赖仓库根 `config/`）。
- 测试与部署用 `ADM_CONFIG_PATH` 注入自定义配置，**不依赖环境**。
- **不可经配置文件关闭**（硬约束，§1.3.3）：`security.l4_hard_switch`、`edl.auth_file`、
  `write.default_dry_run`、`net.counter_is_evidence`、`transport.reconnect_state_reprobe`、
  `state.probe.require_known`、`transport.shell_hard_cap_ms`、`security.deny_rm_rf_root`、
  `state.probe.sideload` —— 这些键在 `config.py` 的 `_NOT_MODIFIABLE` 集合中，`set_policy` 拒绝修改。

## 2. 键参考（全部 60 个键）

### 2.1 主机工具路径（§4.5）

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `adb_path` | `adb`（PATH） | 是 | 主机 adb；找不到 → `TOOL_MISSING` + `hint` |
| `fastboot_path` | `fastboot`（PATH） | 是 | 主机 fastboot；找不到 → `TOOL_MISSING` + `hint` |
| `device.expected_serial` | `""`（不校验） | 是 | 期望 serial（空=不校验） |
| `device.reboot_require_confirm` | `true` | 是 | 重启是否要求二次确认；`false` → 降为 L1 免令牌（仍保留前置快照） |

### 2.2 传输层与重连（§4.1）

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `transport.max_attempts` | `5` | 是 | 重试上限（首次 + 重试） |
| `transport.budget_ms` | `60000` | 是 | 总预算 60s（超限抛 `TRANSPORT_RETRY_EXCEEDED`） |
| `transport.backoff_base_ms` | `1000` | 是 | 初始退避 |
| `transport.backoff_max_ms` | `30000` | 是 | 退避封顶 |
| `transport.backoff_multiplier` | `2.0` | 是 | 指数倍率 |
| `transport.backoff_jitter` | `0.2` | 是 | 抖动比例（±20%），必须有（防同步共振） |
| `transport.adb_connect_timeout_ms` | `15000` | 是 | adb 连接/`adb devices` 超时 |
| `transport.shell_timeout_ms` | `210000` | 是 | 前台 `adb shell` 超时（必须 < 220000） |
| `transport.shell_hard_cap_ms` | `220000` | 否 | 硬上限（~220s 被掐断，F5），前台绝不越此 |
| `transport.sideload_timeout_ms` | `600000` | 是 | `recovery_sideload` 长传输超时（默认 10min），独立于 shell 超时 |
| `transport.poll_interval_ms` | `2000` | 是 | 后台作业文件轮询间隔（也作 `device_reboot`/`fastboot_reboot` 等目标态轮询间隔） |
| `transport.poll_max_wait_ms` | `3600000` | 是 | 后台作业最长等待（默认 1h） |
| `transport.reboot_wait_timeout_ms` | `120000` | 是 | 重启后等目标态出现的总超时（`device_reboot`/`fastboot_reboot` 的 `wait=true` 轮询）；超时 → 返回 `confirmed:false`（如实，绝不抛错/编造） |
| `transport.reconnect_state_reprobe` | `true` | 否 | **必须 true**：重连成功后重新判别状态（§6.3） |

### 2.3 状态判别（§4.2）

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `state.probe.timeout_ms` | `20000` | 是 | 状态快照整体超时 |
| `state.probe.refresh_stale_ms` | `3000` | 是 | 快照缓存有效期（未过期且 `refresh=false` 用缓存） |
| `state.probe.require_known` | `true` | 否 | **必须 true**：任一关键项 `unknown` → `STATE_UNKNOWN`（§9） |
| `state.probe.sideload` | `unknown` | 否 | sideload 子状态（`unknown`/`ready`）；本项目未实测，标 unverified；未进入 sideload 时 `recovery_sideload` 拒（`WRONG_MODE`） |

### 2.4 写操作与安全（§4.3）

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `write.default_dry_run` | `true` | 否 | **必须 true**：真实写默认 dry-run，需确认令牌 |
| `write.confirm_token_ttl_ms` | `60000` | 是 | 确认令牌有效期（一次性，过期作废） |
| `security.forbidden_partitions` | `[bootloader, xbl, sbl*, tz, hyp, keymaster, devcfg, abl, vbmeta]` | 是 | 引导链/底层分区（默认禁刷，L4） |
| `security.allowed_partitions` | `[boot, recovery, system, vendor, dtbo, userdata, cache, persist]` | 是 | 常见可刷分区白名单 |
| `security.l1_sensitive_partitions` | `[boot, system, recovery]` | 是 | 闸三 L1「敏感分区带前置备份」所指分区（defaults.toml 键，补充 §4 表） |
| `security.allow_bootloader_flash` | `false` | 是 | 显式解锁引导链刷写（默认关） |
| `security.forbidden_fastboot_sub` | `[erase, format, oem]` | 是 | `fastboot` 禁止子命令 |
| `security.allow_block_direct_write` | `false` | 是 | 直写 by-name 块设备（默认关） |
| `security.confirm_pm_clear` | `true` | 是 | `pm clear` 需确认（默认必须） |
| `security.deny_rm_rf_root` | `true` | 否 | **必须 true**：拒绝 `rm -rf /` |
| `security.path_whitelist` | `[/data/local/tmp, /sdcard, /tmp, /data/misc/*, /data/adb/*]` | 是 | 设备路径白名单前缀 |
| `security.readonly_path_whitelist` | `[/sys/kernel/debug/**]` | 是 | 只读路径白名单（仅 `files_ls`/`files_stat`/`files_checksum` 命中；`files_push` **不**走此表，写入仍只认 `path_whitelist`，故不会连带开放 debugfs 写入）。Android 态默认不挂载 debugfs，读不到就如实报 `UNSUPPORTED`/读失败，绝不编造 |
| `security.dangerous_debugfs_read_paths` | `[]` | 是 | debugfs 危险读路径前缀：命中即 `UNSUPPORTED`（读取会触发内核重启，不是读失败）。默认空、按机型配置。真机实测：`/sys/kernel/debug/ipa/ip4_rt`、`ip4_rt_hw`、`ip6_rt_hw` 读即内核崩机重启；同目录 `ip4_flt`/`ip4_flt_hw` 安全 |
| `backup.dir` | `backups` | 是 | 备份规范名根目录（相对 cwd；建议配到刷机工作区）。`fastboot_backup_partition` 省略 `localPath` 时按 `<backup.dir>/<serial>/<partition>[_<slot>].img` 推导并**原地覆盖**（防堆积，每分区只留一份工具产出的快照） |
| `security.allow_set_active` | `false` | 是 | 改活动槽（默认关，R2；L2 令牌） |
| `security.l4_hard_switch` | `false` | 否 | **进程内硬开关**（L4 放行必要条件；**不可经配置文件开启**，仅代码/进程标志） |
| `edl.firehose_path` | `""`（未配置） | 是 | firehose 编程器本地路径；缺失 → `EDL_UNAVAILABLE` |
| `edl.auth_file` | `""` | 否 | **物理授权文件**（L4 放行必要条件；缺失/不存在 → L4 拒，**不可经配置绕过**） |
| `edl.backup_dir` | `./edl-backups` | 是 | 9008 整闪存备份输出目录（`edl_backup_full`） |

### 2.5 网络与连通性（§4.4）

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `net.counter_is_evidence` | `false` | 否 | **必须 false**：计数器不是证据（F12，不可改） |
| `net.verify.icmp_target` | `223.5.5.5` | 是 | 真实流量目标（§11.1） |
| `net.verify.icmp_count` | `5` | 是 | ICMP 包数 |
| `net.verify.accept_loss_percent` | `0` | 是 | 判定可用允许丢包率 |
| `net.metric.wifi` | `0` | 是 | WiFi 默认路由 metric |
| `net.metric.cell` | `30000` | 是 | 蜂窝默认路由 metric（示例值） |

### 2.6 设备侧探针（§4.6 / §2.10）

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `probe.drmscreen_binary` | `drmscreen64` | 是 | 主机侧 DRM/KMS 帧读回探针（静态 arm64 ELF；纯文件名相对包内 `data/probes/` 解析，绝对路径原样使用） |
| `probe.remote_tmp_dir` | `/tmp` | 是 | 设备侧帧输出 + 探针默认目录（recovery 域恒可用，不依赖 `/data` 挂载） |
| `probe.remote_binary` | `drmscreen64` | 是 | 设备侧探针文件名 |
| `probe.frame_layout` | `rgbx` | 是 | 帧像素**通道内存序**（`rgbx`=R,G,B,X / `bgrx`=B,G,R,X）。legacy GETFB 不报 fourcc，只能按目视证据确定；默认 `rgbx` 已在 <serial_A>（MIX4）与 <serial_B>（15 Ultra）两台 recovery 真机验证——图标色与真机一致（WLAN 蓝、清除数据红、安装绿、恢复紫）。若在其它设备发现色彩对调（蓝↔橙、红↔蓝），改此键即可，勿改代码。 |

### 2.7 recovery 域截图通道（§4.6 / §2.10）

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `recovery.capture.mode` | `auto` | 是 | recovery 域截图通道选择：`auto`（先探测设备侧 recovery 二进制是否内置 `capture` 子命令，可用则走该通道、否则回退 DRM 探针）、`skyward_capture`（强制内置子命令，不可用→`TOOL_MISSING`）、`drm_probe`（强制 drmscreen64 探针，须先 `probe_push` 就位）。取值非法 → `INVALID_ARG` |
| `recovery.capture.binary` | `/system/bin/recovery` | 是 | 内置子命令所在二进制（Skyward 系 recovery 的截图是 recovery **本体**的子命令，**不是独立二进制**；证据见 `probes/skyward_capture_findings.md`） |
| `recovery.capture.subcommand` | `capture` | 是 | 子命令名。检测法 = 先 `ln -sf` 确保 `/tmp` 软链、再运行 `<link_name> <subcommand> --help`：退出码 0 且 stdout 含 `frame_prefix` 即可用（子命令不存在时退出码非 0，真机为 2）。不硬编码设备型号/名称，纯行为探测 |
| `recovery.capture.frame_prefix` | `cap-` | 是 | 帧落盘文件名前缀（`cap-000.rgba` 起递增）。用于**检测**（stdout 是否含此前缀）与**从 capture 自报 stdout 解析实际落盘文件名与尺寸**（绝不硬编码尺寸） |
| `recovery.capture.remote_dir` | `/tmp/.adm_sky_cap` | 是 | 帧输出目录前缀；实际目录 = `remote_dir + "_" + uuid4 前 8 位`（每次唯一，避免与旧帧冲突/覆盖）。recovery 态 `/sdcard` 未挂载、不可写，必须落 `/tmp`（tmpfs，恒可用） |
| `recovery.capture.link_name` | `/tmp/.adm_skyward` | 是 | 设备侧软链路径：检测/执行一律经此软链调 `binary`（`ln -sf` 幂等重建，无则创建/有则覆盖；清理不删，留 `/tmp` 供复用）。**argv[0] 加固**：Skyward 某些构建的 `main.rs` 在 clap 之前按 argv[0] 分派——进程名基名命中集合 `{recovery, 7za, avbctl, resetprop, unzip, zstd}` 即绕过 clap：`recovery` 直接进服务分支（跑 UI、设面板模式→atomic commit，弄黑 recovery 界面且 clap 不执行）、其余 5 个（安装脚本用的辅助工具名）进安装脚本分支；故软链**基名必须不落该集合**（此处 `.adm_skyward`），使进程名永不被拦截；真机验证：`/tmp/.adm_skyward capture --count 1 <dir>` 正常 exit 0；软链基名命中集合 → `INVALID_ARG` |

### 2.8 三通道日志增量读取（§4.8）

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `stream.read_max_lines` | `500` | 是 | `shell_stream_read` 单通道单次最多交付行数；超出部分不丢，由 `pending` 报积压 |
| `stream.max_file_bytes` | `33554432` | 是 | 单通道落盘上限（32 MiB）；超限停止采集器并标 `truncated=cap_exceeded`（真机 logcat 数秒可写 13 MB，上限过小会让 system 通道刚起步就停） |
| `stream.kernel_poll_sec` | `1` | 是 | 内核日志通道轮询间隔（秒） |

## 3. 示例自定义 TOML

```toml
# 自定义策略（ADM_CONFIG_PATH 指向本文件；只覆盖写出的键，其余沿用 android_debug_mcp/data/defaults.toml）
adb_path = "C:\\adb\\adb.exe"            # Windows 绝对路径示例
fastboot_path = "C:\\adb\\fastboot.exe"

[transport]
shell_timeout_ms = 180000                # 收紧前台 shell 超时
sideload_timeout_ms = 900000             # sideload 传输放宽到 15 分钟

[write]
confirm_token_ttl_ms = 30000             # 令牌 TTL 收紧到 30s

[security]
allowed_partitions = ["boot", "recovery", "system", "vendor", "dtbo", "userdata", "cache", "persist"]
path_whitelist = ["/data/local/tmp", "/sdcard", "/tmp", "/data/misc/*", "/data/adb/*"]
# 下面两个键**不可**经配置文件开启（只能代码/进程标志 + 物理授权文件）：
# l4_hard_switch = true          # 无效：set_policy 拒绝
# edl.auth_file = "..."          # 无效：set_policy 拒绝

[edl]
firehose_path = "D:\\firehose\\prog_ufs_firehose_ddr.elf"
backup_dir = "D:\\edl-backups"

[net.verify]
icmp_target = "8.8.8.8"
icmp_count = 10

[device]
expected_serial = "<serial_A>"             # 非空则 device_serial_check 强制校验
```

> **注意**：`[security]` 表内注释掉的两行若被写成 `true`/路径，`set_policy` 会抛 `PolicyError`（不可改键）；
> 部署时不要尝试经配置文件开启 L4。TAML 文件需为 UTF-8 无 BOM（Windows 下避免 BOM 导致解析错误）。
