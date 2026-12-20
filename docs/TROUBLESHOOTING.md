# TROUBLESHOOTING — 故障排查（SPEC §3 / §16）

统一错误返回结构（§1.4）：

```jsonc
{ "ok": false, "error": {
    "code": "TOOL_MISSING",          // §3 错误码
    "message": "主机上找不到 fastboot", // 指名真因（§16）
    "hint": "把 fastboot 所在目录加入 PATH 或设置配置项 fastboot_path",
    "evidence": { "searched": ["PATH", ...] },   // 可审计证据
    "level": "L1",                    // 本次工具风险级 L0–L4
    "actionable": "retryable"         // retryable / needs_confirm / needs_backup / blocker
} }
```

- **分层**：`TRANSPORT_RETRY_EXCEEDED` / `ADB_OFFLINE` / `DEVICE_GONE` / `SHELL_TIMEOUT` = **传输层**
  （有界重连，§6，可 `retryable`）；其余 = **业务层**（不自动重试，§7）。
- `actionable` 决定调用方下一步：`retryable`（可重发） / `needs_confirm`（补确认令牌，L2） /
  `needs_backup`（先整分区备份，L3） / `blocker`（不可继续，提示安全替代）。

---

## 1. 错误码 → 真因 → hint（按 §3 + §16）

| 码 | 真因（message 要点） | hint / 处理 | 典型触发 |
|---|---|---|---|
| `INVALID_ARG` | 参数非法（缺 `0x` 前缀、hex 含空格、枚举越界、var 不在白名单、`pattern` 与 `keys` 互斥） | 检查参数后重发（业务错误，**不自动重试**） | `device_props` 同时传 `pattern`+`keys`；`fastboot_getvar` 传非白名单 var |
| `STATE_UNKNOWN` | 状态判不出（任一关键项 `unknown` 且 `state.probe.require_known` 命中） | **拒**。`device_status refresh=true` 后人工判断；**绝不猜** | 模式/槽位/root 判不出时写操作被拒 |
| `STATE_CHANGED` | 状态与预期不符（设备离开 recovery / 槽位变化 / 接口消失） | 按「状态变了」处理，重新判别（§6.3）；**不当作命令失败** | recovery 不活动自动引导（~63s）；中途拔线 |
| `WRONG_MODE` | 当前域与工具要求不符 | 按提示 `fastboot_reboot recovery`/`system` 切换后重发 | `logs_bugreport` 在 recovery；`recovery_sideload` 未进入 sideload |
| `NO_ROOT` | 需要 root 但当前域无 | 切 root 域；不原地补救 | 非 root 系统域读 `dmesg`/`/sys`/QMI → denied |
| `DATA_NOT_MOUNTED` | `/data` 未真挂载 | 先挂载/解密；**严禁**把写入当成功（F19 影子写入） | recovery 未解密时写 `/data` |
| `DATA_NOT_WRITABLE` | `/data` 挂载但不可写 | 换持久目录（`/data/local/tmp` 需先建） | 写探针失败 |
| `REDLINE` | 命中红线/白名单外（闸二） | 见 `check_policy` 的 `hint`（安全替代）；**换安全替代，绝不绕过** | 刷引导链分区；裸 `fastboot reboot`；`pm clear` 未确认 |
| `PATH_DENIED` | 设备路径不在白名单 | 换白名单路径；`hint` 列出允许的前缀 | `files_*` 传 `/system/...` 等只读区 |
| `NOT_AUTHORIZED` | 未授权写操作 | 由**用户**显式确认（闸三）；授权一次性，不累积 | L2 写缺 `confirmToken`；L4 硬开关未开 |
| `CONFIRMATION_REQUIRED` | dry-run 需确认才执行 | 先 dry-run 看「计划（plan）」，再显式确认 | `confirm=False` 时 L2 写操作 |
| `TRANSPORT_RETRY_EXCEEDED` | 传输层重试超限（`max_attempts=5` 或总预算 60s） | 结构性中止；读 `attempts`/`elapsed_ms`/`last_error`/`evidence`/`hint`；**不静默吞** | adb 断连、设备离线持续超预算 |
| `ADB_OFFLINE` | adb 设备 offline/unauthorized | 处理授权/重启 adb server（有界重连 §6）；再判别状态 | 新插线未授权、adb server 版本不匹配 |
| `DEVICE_GONE` | 设备不可达/重枚举 | 检查 USB；有界重连；超限抛 `TRANSPORT_RETRY_EXCEEDED` | 拔线、设备重启、USB 枚举变化 |
| `PORT_DRIFT` | 动态句柄（QMI 端口/接口/mux id）漂移 | 每阶段前重扫；**禁止硬编码**；`hint` 给重扫建议 | 参数出现字面量句柄，或上次端口本次扫不到 |
| `SHELL_TIMEOUT` | adb shell 触及硬上限 | 改后台（`shell_bg_start` + 文件轮询），不前台硬等 | 前台 `timeoutMs > shell_hard_cap_ms` |
| `TOOL_MISSING` | 主机/设备缺工具 | 用矩阵「缺失时」替代；替代也缺 → 拒并给 `hint`（装/配置） | adb/fastboot 不在 PATH；`ip`/`ping`/`route` 缺失 |
| `CRASH_COUNT_CHANGED` | 子系统健康计数变化（曾崩溃） | **不重试**；`hint`：重启（`fastboot_reboot recovery`）+ 停下取证 | 传输层失败时先问 `crash_count`，变化则取代超时 |
| `SCRIPT_SYNTAX` | 脚本语法/编码错 | 重新落盘（LF），再 push；不内联 | CRLF、`sh` 报语法错 |
| `BOOT_IMAGE_INVALID` | boot 镜像校验失败（§11.4） | **绝不刷**；查打包器；用 §11.4 定位 | AVB footer/头部 magic 校验不过 |
| `BUSINESS_FAILURE` | 业务层失败 | **直接抛**（§7），不自动重试；记录上下文上报 | 连接建立但业务结论错误 |
| `NOT_IMPLEMENTED` | 明确未实现/禁止 | 提示「禁止/未实现」；不要尝试 | `edl/*`、`probe/*`、`recovery_screenshot`（Phase 2） |
| `LEVEL_UPGRADE_REQUIRED` | 当前审批级不足 | 按 §1.3.1 升级审批（补令牌/二次确认/开硬开关+物理授权） | L2 无令牌、L3 无二次审批/备份、L4 硬开关未开 |
| `BACKUP_REQUIRED` | 需先整分区备份 | 先 `edl_backup_full` 或 fastboot 侧分区备份 | L3/L4 写底层分区前未备份 |
| `EDL_UNAVAILABLE` | 无 9008 设备/无 firehose | 检查 USB（`Qualcomm HS-USB QDLoader 9008`）；提供 firehose | `edl_detect` 无设备；firehose 缺失 |
| `UNSUPPORTED` | 当前域不支持该能力 | 用域内替代或切换域 | `logs_bugreport` 在 recovery；`verifyAfter` 但 loader 不支持读回 |

---

## 2. 环境问题（主机侧）

### 2.1 adb / fastboot 不在 PATH

- **真因**：`adb_path`/`fastboot_path` 默认 `adb`/`fastboot`（PATH），`exec.find_command` 找不到。
- **错误**：`TOOL_MISSING`；`message`=「主机上找不到 <tool>」；`evidence.searched` 给出搜过的路径。
- **处理**：
  1. 把 platform-tools 目录加入 `PATH`；或
  2. 设置配置项 `adb_path`/`fastboot_path` 为绝对路径（`docs/CONFIG.md`）。
- **验证**：`adb devices`、`fastboot devices` 能跑出结果。

### 2.2 ADB 未授权（unauthorized）

- **真因**：`adb devices` 状态为 `unauthorized`/`offline`。
- **错误**：`ADB_OFFLINE`。
- **处理**：在设备上接受 RSA 指纹授权；`adb kill-server && adb start-server`；重新插线。
- **验证**：`adb devices -l` 状态变为 `device`/`recovery`。

### 2.3 驱动前置（9008/EDL，Phase 2 预留）

- 9008 枚举名 `Qualcomm HS-USB QDLoader 9008`；Windows 需 WinUSB/QCUSB 驱动绑定、Linux 需 `usbfs`+权限、
  macOS 需 IOKit+entitlement —— 这些是**非 Python 宿主前置**，`edl_detect` 的 `hint` 必须区分
  「无依赖缺失」与「驱动/权限前置缺失」。Phase 1 `edl/*` 返回 `NOT_IMPLEMENTED`（Phase 2）。

---

## 3. 状态判别失败（`STATE_UNKNOWN`）

- **真因**：`device_status` 判不出 mode/slot/rootLevel（§5/§9），且 `state.probe.require_known=true`。
- **处理流程**：
  1. 先 `device_status refresh=true`（强制重跑越过缓存）；
  2. 人工判断：`adb devices -l` 传输、`adb shell id`、`getprop ro.debuggable`、`fastboot devices`、`edl_detect`；
  3. 仍判不出 → 保持拒，**绝不猜**（不许按 recovery/系统默认处理）。
- **注意**：root 判定**必须**用 `id`/`su -c`，不得用探针脚本的 `ROOT` 字段（recovery 里 `id` 就是 uid=0）。

---

## 4. 红线与确认令牌流程（§8）

### 4.1 红线（闸二）命中 → `REDLINE`

- 任何「绕过白名单」的意图都属红线，**不是**「再确认一次就能过」。处理：换安全替代，绝不绕过。
- 典型：刷引导链分区（`bootloader`/`xbl`/`sbl*`/`tz`/`hyp`/`keymaster`/`devcfg`/`abl`/`vbmeta`）；
  裸 `fastboot reboot`；`fastboot erase/format/oem *`；直写 by-name 块设备；`rm -rf /`；未经确认的 `pm clear`。

### 4.2 确认令牌（闸三，L2）

- 缺令牌 → `CONFIRMATION_REQUIRED`；提供后重发 → `NOT_AUTHORIZED` 消失。
- `confirm=False`（dry-run）时**零执行**，返回 `{"executed":false,"confirm_required":true,"would_run":...}`。
- 令牌 TTL ≤ 60s、一次性、**不累积授权**；L3 需二次人工确认 + 整分区备份；L4 需硬开关 + 物理授权文件
  （**不可经配置文件开启**）。

---

## 5. 附录 A 示例（不可移植，仅排障参考）

以下为**某台具体设备**（serial `<serial_A>`）的历史事实，**非产品能力**、不写进逻辑（SPEC 附录 A）：
- recovery 无 `/sbin`、toybox 无 `ip` applet → 用 `ifconfig`+`/proc/net/*`（`TOOL_MISSING` 时）。
- recovery 存在不活动自动引导（~63s）→ 取证必须在**单条 shell 内一次完成**（`STATE_CHANGED`）。
- `/data` 未解密时是 tmpfs 空目录，接受一切写入 → 写前必须 `is_mount_point("/data")`（`DATA_NOT_MOUNTED`）。
