# android-debug-mcp — 通用安卓调试 MCP 服务器

通用安卓调试 **MCP**（Model Context Protocol）服务器：主机侧通过 **adb / fastboot** 与任意 Android
设备交互，覆盖 **system / fastboot / recovery / 9008-EDL** 四域。
面向 Claude Desktop / Cursor / MiMo / VS Code 等任何 stdio MCP 客户端，**与具体机型解耦**。

- **语言/分发**：Python（≥3.11），零第三方运行时依赖；`src/` 源码 + 可 `pip install -e .` 或
  `uvx android-debug-mcp`（需先发布或本地安装）。
- **形态**：MCP **stdio**（本地进程），`initialize / tools/list / tools/call` 三方法。
- **安全模型**：分级审批 **L0–L4**（§1.3）——非单一开关；「可能导致整机彻底失效」的擦写/刷写需额外审批。
- **规格权威**：`docs/SPEC.md`（§2 工具清单、§3 错误码、§4 策略默认值、§5 状态矩阵、§8 三道闸、§16 真因文案）。

> **当前交付**：Phase 1 + Phase 2（EDL/探针/recovery 截图）+ 多设备支持，共 **60 个工具、11 族**；
> 交付记录见 `docs/DELIVERY.md`（含验收证据、安装、冒烟 PASS、未验证清单）。

---

## 1. 安装

### 1.1 方式一：`uvx`（需发布或本地安装）

```powershell
# 本地开发/未发布时：先安装到环境（editable 安装），再经 uvx 启动
pip install -e .
# 或（已发布到 PyPI 后）
uvx android-debug-mcp
```

### 1.2 方式二：`python -m`（本地源码直接跑）

```powershell
cd <REPO_ROOT>            # ← 替换为你的仓库绝对路径
$env:PYTHONPATH = "$PWD\src"        # 让包在 sys.path 上（未 pip install 时）
python -m android_debug_mcp.server
```

> 入口点（`pyproject.toml`）：`android-debug-mcp = android_debug_mcp.server:main`；
> 也可 `python src/android_debug_mcp/server.py` 直接启动（脚本自动把 `src` 加入 `sys.path`）。

### 1.3 环境前置（主机侧，非 Python 依赖）

- **adb**（Android platform-tools）：`adb devices` 能枚举设备 → 需在 `PATH` 或配置 `adb_path`。
- **fastboot**：`fastboot devices` → 需在 `PATH` 或配置 `fastboot_path`。
- 缺失时返回 `TOOL_MISSING`，`hint` 给出「加入 PATH 或设置配置项」的可执行建议（见 `docs/TROUBLESHOOTING.md`）。

### 1.4 方式三：单文件可执行（可选，无需 Python）

规格 §1.1 的三平台单文件（Windows x64 / macOS arm64+x64 / Linux x86_64+aarch64）由 CI 构建
（`.github/workflows/pyinstaller.yml`，tag `v*` 发布时自动产出并附到 **GitHub Release**）：

| 平台 | Release 资产名 | 构建 runner |
|---|---|---|
| Windows x64 | `android-debug-mcp-windows-x64.exe` | `windows-latest` |
| macOS x64 | `android-debug-mcp-macos-x64` | `macos-15-intel` |
| macOS arm64 | `android-debug-mcp-macos-arm64` | `macos-15` |
| Linux x86_64 | `android-debug-mcp-linux-x86_64` | `ubuntu-latest` |
| Linux aarch64 | `android-debug-mcp-linux-aarch64` | `ubuntu-24.04-arm` |

- **本机构建**：`pip install pyinstaller && pyinstaller android-debug-mcp.spec`（产物在 `dist/singlefile/`）。
- **运行**：下载/解压后直接执行二进制（Windows 为 `.exe`，其余为可执行文件），无需 Python、无需安装包；
  作为 MCP server 时把 `command` 指向该二进制（见 §7 与 `mcp_examples/` 内 `_comment`）。

---

## 2. 快速开始（3 步 MCP 握手 · 真实示例）

启动服务器（stdio），向其 stdin 写入 newline-delimited JSON-RPC 2.0 请求。以下为本仓库**真机实测输出**
（设备 `<serial_A>`，recovery 域，Phase 2 当前实现）。

### 第 1 步：握手 `initialize`

```jsonc
// → 请求
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}
// ← 响应
{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","capabilities":{"tools":{}},
  "serverInfo":{"name":"android-debug-mcp","version":"0.2.11"}}}
```

### 第 2 步：列出工具 `tools/list`

```jsonc
// → 请求
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
// ← 响应（共 60 个工具；每项含 name/description/inputSchema/annotations/riskLevel）
{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"device_status",
  "description":"返回设备状态快照（§5.1），供所有工具与客户端使用；写操作闸一以此为准。",
  "inputSchema":{"type":"object","properties":{"refresh":{"type":"boolean",
    "description":"true=强制重跑越过缓存"}},"additionalProperties":false},
  "annotations":{"readOnlyHint":true,"destructiveHint":false,"idempotentHint":true},
  "riskLevel":"L0"}, ...]}}
```

### 第 3 步：真实调用 `tools/call`

```jsonc
// → device_status(refresh=true)：只读状态快照（L0）
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"device_status","arguments":{"refresh":true}}}
// ← 响应
{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"{\"ok\": true,
  \"result\": {\"mode\": \"recovery\", \"serial\": \"<serial_A>\",
  \"modeEvidence\": {\"adbTransport\": \"recovery\", ...}, \"slot\": \"unknown\",
  \"slotTrusted\": false, \"rootLevel\": \"unknown\", ...}}"}],"isError":false}}

// → device_props(keys=['ro.product.model','ro.build.type'])：读属性（L0）
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"device_props",
  "arguments":{"keys":["ro.product.model","ro.build.type"]}}}
// ← 响应
{"jsonrpc":"2.0","id":4,"result":{"content":[{"type":"text","text":"{\"ok\": true,
  \"result\": {\"props\": {\"ro.product.model\": \"<model_A>\", \"ro.build.type\": \"user\"}}}"}],
  "isError":false}}
```

> **成功/失败统一返回体**（§1.4）：成功 `{"ok":true,"result":{...}}`；
> 失败 `{"ok":false,"error":{"code","message","hint","evidence","level","actionable"}}`。
> 例如 `edl_detect`（Phase 2）实测返回：
> `{"ok":false,"error":{"code":"EDL_UNAVAILABLE","message":"...",
>   "hint":"无 9008 设备在线；EDL/9008 为独立 USB 传输","level":"L0","actionable":"blocker"}}`。

---

## 3. 工具一览（60 个 · 11 族）

> 审批级 `L0`–`L4`（§1.3.1）。`阶段`列：**P1**=真实实现；**P2**=Phase 2 已实现（EDL/探针/recovery 截图/触摸注入）。
> 注解（`annotations`）风险判定**反向从严**：只读=readOnlyHint=true；写=destructiveHint=true。

### 3.1 device 族（8）

| 工具 | 审批级 | 阶段 | 说明 |
|---|---|---|---|
| `device_status` | L0 | P1 | 设备状态快照（§5.1），写操作闸一以此为准；默认精简（`detail=true` 才内联枚举明细） |
| `device_props` | L0 | P1 | 读 getprop（`pattern`/`keys` 过滤） |
| `device_partitions` | L0 | P1 | 枚举分区表（`/proc/partitions`；fastboot 域走 `getvar`） |
| `device_mounts` | L0 | P1 | 解析 `/proc/self/mountinfo`，`is_mount_point` 查询 |
| `device_serial_check` | L0 | P1 | 校验 serial 与 `device.expected_serial` 一致 |
| `device_list` | L0 | P1 | `adb devices -l` 枚举全部设备（含 offline/unauthorized）+ 合并纯 fastboot 设备（`domain=fastboot`、`fastbootCount`）；`targetSerial`/`ambiguous` 仍只按 adb 侧计算 |
| `device_reboot` | L2 | P1 | 显式目标 reboot（`adb reboot <target>`，禁裸 reboot；`wait`+`timeoutMs` 目标态确认） |
| `device_adb_server_restart` | L2 | P1 | 重启主机 adb server（kill-server→start-server）并重新枚举（adb 半死自愈） |

### 3.2 shell 族（8）

| 工具 | 审批级 | 阶段 | 说明 |
|---|---|---|---|
| `shell_run` | L1 | P1 | 执行**已落盘**脚本（只接受 `remotePath`，不接收内联命令） |
| `shell_bg_start` | L2 | P1 | 后台作业（setsid/nohup），输出写设备端文件 |
| `shell_bg_wait` | L0 | P1 | 等待后台作业，轮询文件增长 |
| `shell_bg_logs` | L0 | P1 | 取后台作业当前输出 |
| `shell_interrupt` | L2 | P1 | 中断/取消后台作业（按 cmdline 匹配） |
| `shell_stream_start` | L2 | P1 | 三通道日志流（script/system/kernel）：设备侧落盘 + 主机行游标增量读取 |
| `shell_stream_read` | L0 | P1 | 增量读取流（按行游标，可循环轮询） |
| `shell_stream_stop` | L2 | P1 | 停止流并上报剩余未读行数（不推进游标） |

### 3.3 files 族（5）

| 工具 | 审批级 | 阶段 | 说明 |
|---|---|---|---|
| `files_push` | L1 | P1 | 推送文件/脚本（`mkdir -p`+`chmod`；路径必须命中白名单；前置状态快照，不需确认令牌） |
| `files_pull` | L0 | P1 | 拉取设备文件（取证） |
| `files_ls` | L0 | P1 | 列目录 |
| `files_stat` | L0 | P1 | stat 单文件/目录 |
| `files_checksum` | L0 | P1 | 校验和（sha256/md5） |

### 3.4 logs 族（5）

| 工具 | 审批级 | 阶段 | 说明 |
|---|---|---|---|
| `logs_dmesg` | L0 | P1 | dmesg 取证（禁 `-c`；非 root 系统域不可读） |
| `logs_logcat` | L0 | P1 | logcat 过滤 |
| `logs_bugreport` | L0 | P1 | 抓 bugreport（系统域） |
| `logs_screenshot` | L0 | P1 | `screencap` 截图并拉回（系统域） |
| `logs_screenrecord` | L2 | P1 | `screenrecord` 录屏（后台、定时停止） |

### 3.5 apps 族（5）

| 工具 | 审批级 | 阶段 | 说明 |
|---|---|---|---|
| `apps_install` | L2 | P1 | 安装 APK（确认令牌，默认 dry-run） |
| `apps_uninstall` | L2 | P1 | 卸载 APK（确认令牌，默认 dry-run） |
| `apps_pm` | L0 | P1 | pm 白名单子命令（`list packages`/`path`/`dump`/…） |
| `apps_am` | L2 | P1 | am 常用（start/broadcast/force-stop/kill） |
| `apps_permissions` | L0 | P1 | 查询应用权限 |

### 3.6 net 族（6）

| 工具 | 审批级 | 阶段 | 说明 |
|---|---|---|---|
| `net_interfaces` | L0 | P1 | 接口列表 + operstate + 统计 |
| `net_routes` | L0 | P1 | 路由表（`/proc/net/route` + `ip route`） |
| `net_dns` | L0 | P1 | DNS 配置 |
| `net_verify` | L2 | P1 | **真实连通性验证**（§11.1：真实 ICMP + 路由绑被测接口；计数器不得当证据）——**真机未实跑** |
| `net_capture_start` | L2 | P1 | 抓包启（tcpdump/dumpcap） |
| `net_capture_stop` | L0 | P1 | 停止抓包并拉回 |

### 3.7 power 族（3）

| 工具 | 审批级 | 阶段 | 说明 |
|---|---|---|---|
| `power_battery` | L0 | P1 | 电池状态 |
| `power_thermal` | L0 | P1 | 温度（thermal_zone*） |
| `power_sample` | L1 | P1 | CPU/内存采样（可后台） |

### 3.8 fastboot 族（6）

> fastboot 态下 `adb devices -l` 不枚举设备（独立 USB 协议），故 fastboot 工具族的目标序列号
> 一律经 `fastboot devices` 解析（`flash`/`reboot`/`set_active` 已接入），不走 adb 轻量快照。

| 工具 | 审批级 | 阶段 | 说明 |
|---|---|---|---|
| `fastboot_devices` | L0 | P1 | `fastboot devices` |
| `fastboot_getvar` | L0 | P1 | `getvar`（var 白名单） |
| `fastboot_flash` | L2 | P1 | 刷白名单分区（boot 镜像 §11.4 校验通过否则绝不刷；引导链默认禁） |
| `fastboot_reboot` | L2 | P1 | 显式目标 reboot（禁裸 reboot；L2 确认令牌，默认 dry-run；`target=edl` 需 L3 二次审批） |
| `fastboot_set_active` | L2 | P1 | 设置活动槽（默认禁，需 `security.allow_set_active=true`） |
| `fastboot_backup_partition` | L0 | P1 | 分区级备份（闸三前置，会话级登记）；fastboot 态不支持读分区（仅系统态 root/三方 recovery 拉取） |

### 3.9 recovery 族（4）

| 工具 | 审批级 | 阶段 | 说明 |
|---|---|---|---|
| `recovery_sideload` | L2 | P1 | `adb sideload`（L2 + 确认令牌，默认 dry-run）；**unverified**（标准 AOSP 命令，本项目未实测） |
| `recovery_screenshot` | L0 | P2 | recovery 域截图，通道由 `recovery.capture.mode` 配置驱动：`skyward_capture`（设备侧 `recovery` 二进制内置帧缓冲截图子命令，raw RGBA→PNG；检测/执行经 `/tmp` 软链调，软链基名不落 argv[0] 拦截集合 `{recovery, 7za, avbctl, resetprop, unzip, zstd}`；输出目录为**位置参数**形态（`<OUT>`，MIX4 0.6.1 实测；无 `--out`/flag 形态））/ `drm_probe`（drmscreen64 探针）；`auto`=探测后择优、不可用回退探针。两通道真机已验证（1080x2400） |
| `recovery_input` | L2 | P2 | recovery 域触摸注入（`sendevent`）：`tap`/`swipe`，显示坐标 + 动态标定（轴 max/显示分辨率），dry-run 取令牌；真机已验证滚动；动作项点击未做（避免破坏性） |
| `recovery_mounts` | L0 | P1 | recovery 域挂载查询（`/proc/self/mountinfo`，含 `/data` 是否解密挂载） |

### 3.10 edl 族（7）—— Phase 2 已实现

| 工具 | 审批级 | 阶段 | 说明 |
|---|---|---|---|
| `edl_detect` | L0 | P2 | 9008/EDL 探测（只读）；无 9008 设备时返回 `EDL_UNAVAILABLE` |
| `edl_chipinfo` | L0 | P2 | 芯片信息（只读） |
| `edl_partition_list` | L0 | P2 | 枚举底层分区表（只读） |
| `edl_upload_firehose` | L4 | P2 | 上传 firehose 编程器（高危，默认禁止+硬开关） |
| `edl_partition_write` | L4 | P2 | 写底层分区（高危，默认禁止+硬开关） |
| `edl_erase_partition` | L4 | P2 | 擦除底层分区（高危，默认禁止+硬开关） |
| `edl_backup_full` | L3 | P2 | 整闪存备份（L3，默认关，需二次确认） |

### 3.11 probe 族（3）—— Phase 2 已实现

| 工具 | 审批级 | 阶段 | 说明 |
|---|---|---|---|
| `probe_push` | L1 | P2 | 推送设备侧静态探针（确认令牌 + dry-run） |
| `probe_collect` | L1 | P2 | 运行探针采集 |
| `probe_status` | L0 | P2 | 探针/工具就绪自检 |

**分级汇总**：L0=34、L1=5、L2=17、L3=1、L4=3（共 60）。**全部真实实现**（Phase 2：edl 7 + probe 3 + recovery_screenshot 1 + recovery_input 1）；无 `NOT_IMPLEMENTED`。

---

## 4. 安全模型摘要

### 4.1 分级审批 L0–L4（§1.3.1，非单一开关）

| 级别 | 名称 | 审批要求 | 默认 | 可否经配置关闭 |
|---|---|---|---|---|
| **L0** | 只读 | 无需令牌 | 允许 | 不可（只读不可配置关闭） |
| **L1** | 可逆写 | 前置状态快照 | 允许 | 可（默认开，可关） |
| **L2** | 显式确认令牌 | 令牌 TTL≤60s + dry-run plan 回显 | 允许 | 可 |
| **L3** | 二次审批 + 备份 | 二次人工确认 + 整分区备份 + 前置快照 | **默认关** | **不可** |
| **L4** | 默认禁止 + 硬开关 | 进程内硬开关 + 物理授权文件 | **默认禁止** | **不可经配置** |

### 4.2 三道闸（§8，任何写操作**顺序**过闸，任一门不过即拒）

1. **闸一 前置条件**：新鲜状态快照 + mode/rootLevel/挂载匹配（判不出 → `STATE_UNKNOWN`，**绝不猜**）。
2. **闸二 红线**：分区/路径/命令/子命令白名单；命中 → `REDLINE` + 安全替代（**非**「再确认一次就能过」）。
3. **闸三 安全**：按 L0–L4 分级审批；L2+ 默认 **dry-run**（只回显 plan，**不下发**），需用户显式确认令牌。

### 4.3 默认禁止 / 显式解锁（§1.3.4）

- **引导链/底层分区**（`bootloader`/`xbl`/`sbl*`/`tz`/`hyp`/`keymaster`/`devcfg`/`abl`/`vbmeta`）：默认禁刷（L4），
  解锁需 `security.allow_bootloader_flash=true` **且** L4 硬开关 + 物理授权文件。
- `fastboot erase/format/oem *`：默认禁；显式配置后 `userdata|cache` 按 L2 令牌、`oem unlock` 按 L3。
- 直写 `/dev/block/by-name/*`、`rm -rf /`、未经确认的 `pm clear`：默认禁。
- 裸 `adb reboot`/`fastboot reboot`（不带目标）：禁止；必须显式 `reboot recovery`/`reboot system`。

### 4.4 确认令牌（L2）

- `write.confirm_token_ttl_ms`（默认 60000）：一次性令牌，TTL≤60s，**不累积授权**。
- L2 写操作缺令牌 → `CONFIRMATION_REQUIRED`；提供后重发，`confirm=False` 时**零执行**返回
  `{"executed":false,"confirm_required":true,"would_run":...}`。

---

## 5. 阶段状态与未验证项

| 项 | 状态 |
|---|---|
| `edl/*`（7 个） | **Phase 2 已实现**：9008 为独立 USB 传输；无 9008 设备时 `edl_detect` 返回 `EDL_UNAVAILABLE`（优雅降级） |
| `probe/*`（3 个） | **Phase 2 已实现**：设备侧静态二进制探针 |
| `recovery_screenshot` | **Phase 2 已实现**：`skyward_capture`（内置 capture 子命令）+ `drm_probe`（DRM 探针）双通道，`recovery.capture.mode` 配置驱动；**真机已验证**（1080x2400，证据 `probes/skyward_capture_findings.md`） |
| `recovery_input` | **Phase 2 已实现**：`sendevent` 触摸注入（L2）；**真机已验证**滚动；动作项点击未做 |
| `recovery_sideload` | 实现（L2 + 确认令牌，默认 dry-run）——但 **unverified** |
| 其余 47 个 | 真实实现 |

> **诚实声明（未真机验证项）**：
> - `recovery_sideload`：标准 AOSP 命令，**本项目未实测**，标 **unverified**；首次使用请自行确认包与设备。
> - `net_verify`：真实连通性验证（§11.1），**真机未实跑**（需设备在线 + 路由可调 + root）；实现按规格，未做端到端确认。
> - `edl/*` L4 写入（`firehose`/分区写/擦除）：**无 9008 设备，未真机验证**；L3/L4 默认关闭。
> - 完整未验证清单见 `docs/DELIVERY.md` §7。

---

## 6. 配置入口（`ADM_CONFIG_PATH`）

- **覆盖优先级（高→低）**：环境变量 `ADM_CONFIG_PATH`（指向一个 TOML） > 包内 `android_debug_mcp/data/defaults.toml` > 源码树 `config/defaults.toml`（editable/开发树回退） > 代码内置默认。
- 全部策略键（§4）见 `docs/CONFIG.md`（含默认值、可改/不可改、示例自定义 TOML）。
- 示例：

```powershell
$env:ADM_CONFIG_PATH = "<REPO_ROOT>\src\android_debug_mcp\data\defaults.toml"   # 或你的自定义 TOML
```

> `ADM_CONFIG_PATH` 指向的 TOML **覆盖 defaults.toml 的对应键**（未写出的键沿用 `android_debug_mcp/data/defaults.toml`）。
> L3/L4 相关键（`l4_hard_switch`/`auth_file` 等）**不可经配置文件开启**（只能代码/进程标志 + 物理授权）。

---

## 7. 客户端接入样例

四份配置样例见 `mcp_examples/`（Claude Desktop / Cursor / MiMo / VS Code），格式与 SPEC §15.1 一致，
路径一律用占位符（`<REPO_ROOT>` 等，替换为你本机绝对路径），不含任何本机真实路径；含 `ADM_CONFIG_PATH` 用法：

| 客户端 | 文件 | 顶层结构 |
|---|---|---|
| Claude Desktop | `mcp_examples/claude_desktop.json` | `mcpServers` |
| Cursor | `mcp_examples/cursor_mcp.json` | `mcpServers`（`type: stdio`） |
| MiMo | `mcp_examples/mimo_mcp.json` | `mcpServers` |
| VS Code | `mcp_examples/vscode_mcp.json` | `mcp.servers`（`type: stdio`） |

---

## 8. 测试

- **单元测试**（505 个）：`python -m unittest discover -s tests/unit`（无 pytest，零第三方依赖）。
- **集成测试**（真机只读）：`python -m unittest discover -s tests/integration`；
  检测到设备才跑，否则 `skip`（不是失败）；只做只读 `device_status`/`device_props`，**不碰写工具**。
- **错误码/故障排查**：见 `docs/TROUBLESHOOTING.md`。
