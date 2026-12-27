# SPEC — 通用安卓调试 MCP 服务器实现规格

> 本文档是**通用安卓调试 MCP 服务器**（`android-debug-mcp`）的实现与验收依据。
> 服务面向 Claude Desktop / Cursor / MiMo / VS Code 等 MCP 客户端，**与任何具体项目、机型解耦**。
>
> **读者须知（验收前提）**：只看本规格、不依赖任何对话，就能安装、使用本服务器，
> 并判断「什么情况下它应当拒绝」。所有「应当拒绝」的判定依据、错误码、默认策略、目录布局、
> 测试用例、交付物全部写全。
>
> **规则来源**：本规格从只读规则库 `RULES_CATALOG.md`（`<RULES_REPO>\mcp-design\`）提炼**通用规则**；
> 该规则库中的**设备/蜂窝专属事实**（如 QMI 端口、PS attach 门控、odins 的 `/sbin` 缺失）只作为
> **配置默认值或故障排查示例**，**不得写进产品逻辑**；蜂窝专属的未解项只放「附录 A：本项目历史证据
> （不可移植）」。

---

## 1. 总览

### 1.1 目标与范围

- **定位**：主机侧为主的安卓调试控制面，通过主机上的 **adb / fastboot**（以及可选 firehose 编程器）
  与任意 Android 设备交互。
- **四域全覆盖**（本次修订核心指示 1）：在 **安卓系统侧、fastboot 侧、recovery 侧、9008（EDL）侧**
  都应可用。系统/fastboot/recovery 走 adb/fastboot；9008（EDL）走 host 侧 firehose 编程器
  （`prog_emmc_firehose_ddr.elf` / `prog_ufs_firehose_ddr.elf`）直连底层分区（见 §2.9）。
- **形态**：MCP **stdio**（本地进程），不要求 HTTP/SSE。
- **语言/分发**：Python 包（PyPI，`uvx android-debug-mcp`）+ Nuitka/PyInstaller 单文件：
  Windows x64 / macOS arm64+x64 / Linux x86_64+aarch64。
- **设备型号无关**：任何 Android 手机都能用；**不针对任何项目/机型写死逻辑**。项目事实
  （设备名、serial、接口名、分区布局、recovery 路径）只作配置默认值与示例，不硬编码。
- **补充形态**：可选**设备侧探针**（静态二进制，推到设备上跑），用于主机侧做不了的事：
  长时间采样、断电前刷盘、批量采集。
- **安全模型**：**分级审批 L0–L4**（§1.3），非单一开关；「可能导致整机彻底失效」的擦写/刷写
  与「特定安全分区」需**额外审批**，按安全规范做（本次修订核心指示 2）。
- **明确不支持/默认禁止**（详见 §1.3 安全模型与 §8 闸二）：
  引导链/底层分区默认禁刷（L4，需硬开关 + 物理授权文件）、`fastboot erase/format/oem *`（默认禁）、
  直写 by-name 块设备、`rm -rf /`、未经确认的 `pm clear`。
- **`sideload`（`recovery_sideload`，§2.8）**：**Phase 1 实现**、**L2**（默认 dry-run + 确认令牌）、
  标注 **unverified**（§12 泛化规则）；仅 `mode==recovery` 且设备进入 sideload 状态时允许。

### 1.2 设计原则

1. **先判状态再动手**：任何操作前先拿状态快照；判不出的项标 `unknown` 并**拒绝继续**，不许猜（§9）。
2. **自动重连只在传输层**：指数退避加抖动，重连成功后**必须重新判别状态**（§6）。
3. **超限自动抛出**：默认 `max_attempts=5`、总预算 60 s；超限抛**结构化异常**，
   必带 `attempts`/`elapsed_ms`/`last_error`/`evidence`/`hint`。**业务层刻意不自动重试**（§7）。
4. **错误指令拒绝执行**：三道闸——前置条件 / 红线（分区与路径白名单）/ 安全（**按 L0–L4 分级审批**：
   L2 默认 dry-run + 确认令牌，L3 二次审批 + 备份，L4 硬开关 + 物理授权）（§8）。
5. **四域全覆盖 + 分级审批**：系统/fastboot/recovery/9008(EDL) 四域均可用（§1.1、§1.3）；
   审批强度随风险升高，**L3/L4 不可经配置文件关闭**。
6. **「未验证」只用于禁止「声称已验证」和「未经审批就执行危险动作」，不用于永久排除
   标准且文档完备的操作**：后者**实现后标注 `unverified`** 即可（§12 泛化规则）。
   「unverified」**不是**「禁止实现」，而是「已实现、本项目未实测、标准能力、
   首次使用请自行确认」。

**硬性工程约束**：

- **绝不把用户输入拼进 shell 字符串**。设备侧命令一律写成**脚本文件推送后执行**；
  主机侧命令用**参数数组**调用（Windows/PowerShell 会吃掉 `$`、`$(...)`、`2>/dev/null`、
  管道与嵌套引号）。
- **连通性验证必须是「发真实流量并把路由绑到被测接口」**，**不允许用计数器当证据**（§11.1）。
- 重连、超时、拒绝、错误处理**只写一次**（`exec.py`/`transport.py`/`policy.py`/`errors.py`）；
  `tools/` 只负责组合。

### 1.3 风险审批分级 L0–L4（本次修订核心指示 2：非单一开关）

**原则**：安全模型由单一「默认 dry-run + 确认令牌」升级为**五级审批**。级别越高越严格：
低级别可配置放松，**高级别（L3/L4）不可经配置文件关闭**，只能靠代码/进程标志与物理授权。
原「默认禁止项清单」保留为下表的兜底说明。

#### 1.3.1 分级审批表

| 级别 | 名称 | 涵盖操作 | 审批要求 | 默认 | 可否经配置关闭 |
|---|---|---|---|---|---|
| **L0** | 只读 | 属性/分区表/挂载表/serial 校验；`device_list`（多设备枚举）；fastboot 查询（`devices`/`getvar`）；9008 探测与 chipinfo；`recovery_screenshot`（system/recovery 域只读截图，Phase 2 已实现） | **无需令牌** | 允许 | **不可**（只读不可配置关闭） |
| **L1** | 可逆写 | 设备侧普通脚本；`flash boot/system/recovery`（带前置备份）；恢复分区 | **前置状态快照** | 允许 | 可（默认开，可关） |
| **L2** | 显式确认令牌 | 敏感但**可逆**分区刷写；`set_active`；`erase`/`format userdata\|cache`；`recovery_input`（recovery 域触摸注入：注入 `sendevent` 序列驱动 recovery UI，可进入/退出菜单、滚动列表，**可逆但会触发 UI 动作**） | **令牌 TTL≤60 s + dry-run plan 回显** | 允许 | 可 |
| **L3** | 二次审批 + 备份 | recovery 域刷写；`fastboot flashing unlock\|lock`；引导链**外围**分区刷写；A/B 活动槽切换 | **二次人工确认 + 整分区备份 + 前置状态快照** | **默认关** | **不可**（只能开一次，且需二次审批） |
| **L4** | 默认禁止 + 硬开关 | 9008/EDL 写入（上传 firehose、写 GPT/底层分区、erase 引导分区）；刷 `bootloader`/`xbl`/`sbl*`/`tz`/`hyp`/`keymaster`/`devcfg`/`abl`/`vbmeta` | **进程内硬开关 + 物理授权文件** | **默认禁止** | **不可经配置文件**（只能代码/进程标志） |

#### 1.3.2 四域归属表

| 域（mode） | 允许审批级 | 说明 |
|---|---|---|
| `system` | L0 / L1 | 普通只读 + 设备侧可逆脚本 |
| `fastboot` | L1 ~ L3（目标为引导链分区**升 L4**） | `flash` 普通分区 = L2；`oem unlock` = L3；`set_active` = L2 |
| `recovery` | L0 / L2 / L3 | 只读（属性/挂载表/`recovery_screenshot`）= L0；recovery 域触摸注入（`recovery_input`）= L2；recovery 域刷写 = L3（默认关） |
| `9008-EDL` | L4 | 直写 GPT/XBL/ABL/tz/hyp 等底层分区 = L4 |

> **升级规则（必读）**：域级范围是「默认上限」；实际级别按**目标分区/动作**逐条判定（§1.3.1）——
> fastboot 域内 `flash` 引导链分区（`bootloader`/`xbl`/`sbl*`/`tz`/`hyp`/`keymaster`/`devcfg`/`abl`/`vbmeta`）**升 L4**；
> recovery 域内写底层分区同样**升 L4**；`erase`/`format` 默认全禁，显式配置后 `userdata|cache` 按 L2、`oem unlock` 按 L3（§1.3.4）。

#### 1.3.3 安全底线（**不可配置关闭**，硬约束）

1. **L4 全级**：9008/EDL 写入、引导链/底层分区刷写，一律默认禁止；只能靠进程内硬开关 + 物理授权文件放行。
2. **L3 的「二次审批 + 备份」**：recovery 域刷写、`unlock/lock`、引导链外围分区、活动槽切换，
   必须**二次人工确认 + 整分区备份 + 前置状态快照**，且默认关。
3. **任何一级都不允许「静默无痕执行破坏性操作」**：即不得在无计划回显、无证据、无审批记录的情况下
   执行擦写/刷写；所有 L2+ 操作必须留下可审计的 plan 与审批记录。

#### 1.3.4 默认禁止项清单（原表保留，作为兜底说明）

| 类别 | 默认**禁止** | 默认允许（白名单） | 覆盖开关 |
|---|---|---|---|
| 刷写 | 引导链分区：`bootloader`、`xbl`、`sbl*`、`tz`、`hyp`、`keymaster`、`devcfg`、`abl`、`vbmeta`（L4） | 常见可刷分区（`boot`、`recovery`、`system`、`vendor`、`dtbo`、`userdata` 等） | `security.allow_bootloader_flash`（默认 false） |
| fastboot | `fastboot erase`、`fastboot format`、`fastboot oem *` | `fastboot flash <白名单分区>`、`reboot`、`reboot <target>`、`set_active`、`sideload`（**非禁止**：Phase 1 实现、L2、标 unverified，见 §2.8 `recovery_sideload`） | —（默认全禁；**显式配置**允许 `erase`/`format userdata\|cache` 后按 **L2** 令牌执行；`oem unlock` 为 **L3**） |
| 块设备 | 直写 `/dev/block/by-name/*` | — | `security.allow_block_direct_write`（默认 false） |
| 文件系统 | `rm -rf /`、写 `/`、`/system`、`/vendor`、`/data` 之外只读区 | 白名单路径（`/data/local/tmp`、`/sdcard`、`/tmp`、`/data/misc/*`） | `security.path_whitelist` |
| 应用 | 未经确认的 `pm clear` | `pm`/`am` 查询、`install`/`uninstall`（需确认令牌） | `security.confirm_pm_clear`（默认 true） |
| 设备 | 裸 `adb reboot`/`fastboot reboot`（不带明确目标） | 显式 `reboot recovery` / `reboot system` | — |
| **EDL/9008** | 上传 firehose、写 GPT/底层分区、erase 引导分区 | 探测/读 chipinfo/分区表（L0） | **硬开关（不可经配置）** |

> 允许**引导链刷写需显式配置开关**（`security.allow_bootloader_flash=true`），默认关；
> 该开关只覆盖 L2 及以下，**L4 仍需硬开关 + 物理授权文件**。
> 任何「绕过白名单」的意图都属 `REDLINE`，**不是**「再确认一次就能过」。

### 1.4 统一错误返回结构

所有工具返回统一结构（**错误码大写 snake**）：

```jsonc
// 成功
{ "ok": true, "result": { /* 工具专属返回 */ } }

// 失败（统一格式）
{ "ok": false, "error": {
    "code": "TOOL_MISSING",              // §3 错误码枚举
    "message": "主机上找不到 fastboot",   // 指名真因
    "hint": "把 fastboot 所在目录加入 PATH 或设置配置项 fastboot_path",
    "evidence": { "searched": ["PATH", "/usr/local/bin"] },   // 结构化的可审计证据
    "level": "L1",                       // 本次工具的风险级 L0–L4（§1.3.1）
    "actionable": "retryable"             // retryable / needs_confirm / needs_backup / blocker；TOOL_MISSING=环境问题→retryable
} }
```

- `message` 必须指名真因（§16）；`hint` 必须给**可执行**建议；`evidence` 必须携带**可审计**证据
  （搜过的路径、失败命令、退出码、部分输出）。
- **新增 `level`**：该工具本次调用的风险级（`L0`–`L4`，§1.3.1）。只读工具恒 `L0`。
- **新增 `actionable`**：调用方下一步怎么处理——
  - `retryable`：可重发（多为传输层瞬时故障，走 §6 有界重连）；
  - `needs_confirm`：需用户显式确认（补 `confirmToken` 后重发，L2）；
  - `needs_backup`：需先完成**整分区备份**（L3，`BACKUP_REQUIRED`）；
  - `blocker`：不可继续（L4 未解锁 / 红线 / 默认禁止），提示安全替代。
- 传输层超限异常在 `evidence` 里额外带 `attempts` / `elapsed_ms` / `last_error`（§6/§7）。
- **MCP `annotations`**（`readOnlyHint`/`destructiveHint`/`idempotentHint`，MCP 规范
  specification/2025-03-26/server/tools）应随**每个工具注册时显式自签**；**风险判定反向从严**：
  无法确定是否只读时 `readOnlyHint=false`，无法确定是否破坏时 `destructiveHint=true`（宁可标破坏）。

### 1.5 术语

- **域（mode）**：`recovery` / `system` / `fastboot` / `edl`（9008）/ `sideload` / `unknown`。
- **四域**：安卓系统侧（`system`）、fastboot 侧（`fastboot`）、recovery 侧（`recovery`）、
  9008/EDL 侧（`edl`）。本 MCP 四域全覆盖（§1.1、§1.3.2）。
- **9008 / EDL**：Qualcomm **EDL（Emergency Download）**模式，USB 枚举名
  `Qualcomm HS-USB QDLoader 9008`，由 **PBL（Pre-boot Loader）**兜底触发；权限**高于 fastboot**，
  可直连存储读写 **GPT 分区表、XBL、ABL、tz、hyp** 等全部底层分区（行业通行认知，非 AOSP 官方文档）。
- **firehose 编程器**：9008 侧写入所需的引导文件（`prog_emmc_firehose_ddr.elf` /
  `prog_ufs_firehose_ddr.elf`），配合 QFIL / edl.py / QPST / MiFlash 使用；部分厂商需「免授权/签名」版本。
- **状态快照（StateSnapshot）**：§5.1 定义，一次取齐的只读状态集合。
- **写操作**：改变设备/主机状态的操作（刷写、改槽、启停服务、安装卸载、写文件、SET 类）。
- **dry-run**：只校验并返回「计划（plan）」，不实际执行。默认 `true`。
- **确认令牌（confirm token）**：由调用方显式确认后颁发的一次性令牌，L2 写操作必须携带才执行（§8 闸三）。
- **风险审批级（L0–L4）**：§1.3.1 的五级审批，决定所需审批强度与默认开关。
- **引导链分区**：§1.3.4 中 `security.forbidden_partitions` 所列分区（`bootloader`/`xbl`/`sbl*`/
  `tz`/`hyp`/`keymaster`/`devcfg`/`abl`/`vbmeta`），默认 **L4** 禁止刷写。
- **探针（probe）**：设备侧静态二进制，`probe_*` 工具负责推送与采集。

---

## 2. 工具清单（逐个：用途/参数与取值范围/返回结构/可能错误码/前置条件/是否 dry-run）

约定：
- 所有工具经 `server.py` 注册与参数校验；参数名 camelCase；`?`=非必填；「默认」列给默认值。
- 「前置条件」不满足直接返回对应错误码，**不得**尝试补救（§7）。
- `dryRun` 列：`—`=只读无 dry-run 语义；`√`=默认 dry-run；`强制`=默认拒绝、需确认令牌。
- **审批级**列：每个工具标注 `L0`–`L4`（§1.3.1），决定所需审批强度；L4 工具**默认不注册**，
  需进程内硬开关放行，否则返回 `NOT_AUTHORIZED`/`LEVEL_UPGRADE_REQUIRED`。
- **annotations**：每个工具注册时**显式自签** MCP 注解（`readOnlyHint`/`destructiveHint`/
  `idempotentHint`），风险判定**反向从严**（§1.4）。
- 返回值统一 `result`（§1.4）；下表只列 `result` 的字段，省略则为通用。

### 2.1 `device`（状态快照、属性、分区表、挂载表、序列号校验、设备枚举、recovery 挂载、显式 reboot）

#### `device_status`
- **用途**：返回设备状态快照（§5.1），供所有工具与客户端使用；写操作闸一以此为准。
- **参数**：`refresh`（boolean，默认 `false`；`true`=强制重跑越过缓存）、
  `detail`（boolean，默认 `false`；`true`=返回完整 `StateSnapshot`，含 `mounts`/`partitions`/`ifaces`/`routes` 枚举明细；
  `false`=精简视图——这些明细各有专门工具 `device_mounts`/`device_partitions`/`net_interfaces`/`net_routes`，
  不在快照内联以免响应膨胀）、
  `serial`（string，`?`，目标设备序列号；缺省按 §3 中心化 `resolve_serial` 解析——多台未指定 → `MULTIPLE_DEVICES`）。
- **返回**：`detail=false` 时默认（无 `refresh`）为**精简状态**（`mode`/`serial`/`slot`/`modeEvidence.adbTransport`/`probedAt`/`staleAfterMs`，
  不携带未探针的 null 占位）；`refresh=true` 且 `detail=false` 为**派生快照**（`mode`/`serial`/`slot`/`rootLevel`/`data`/`network`/`props`，无枚举明细）；
  `detail=true` 为**完整 `StateSnapshot`**（§5.1 结构，含枚举明细）。
- **可能错误**：`DEVICE_GONE`、`MULTIPLE_DEVICES`、`TRANSPORT_RETRY_EXCEEDED`、`TOOL_MISSING`。
- **前置条件**：无（任何 adb 可见设备）。
- **dry-run**：`—`。

#### `device_list`
- **用途**：`adb devices -l` 全量枚举（含 offline/unauthorized），并给出目标选择信息（多设备歧义时如实标 `ambiguous`）；
  **展示层合并仅存在于 `fastboot devices` 的设备**（`domain=fastboot`、`mode=fastboot`、`fastbootCount`）——
  fastboot 态设备 adb 看不见（独立 USB 协议），但需在一个列表里可见。fastboot 枚举 best-effort，失败静默跳过。
- **参数**：无（纯枚举）。
- **返回**：
  `{ devices: [ { serial, state, mode, domain, model? } ], connectableCount, targetSerial, ambiguous, fastbootCount }`；
  `targetSerial` = 无显式 `serial` 时 `resolve_serial` 会选中的序列号；`ambiguous` = 多台可连接且未指定。
  **`connectableCount`/`targetSerial`/`ambiguous` 仍只按 adb 侧可连接设备计算**（设计不变）：fastboot 设备
  不参与 `resolve_serial`（adb 侧工具无法操作它们），`fastbootCount` 单独报告合并进来的 fastboot-only 设备数。
- **可能错误**：`TOOL_MISSING`（无 adb）。枚举本身即使无可连接设备也完整返回（不抛 `DEVICE_GONE`）。
- **前置条件**：无。**dry-run**：`—`。**审批级**：`L0`。

#### `device_props`
- **用途**：读 getprop（过滤）。不依赖 `su`；recovery 也读得到 `ro.*`。
- **参数**：`pattern`（string，`?`，正则过滤 key；缺省全部）、`keys`（string[]，`?`，精确 key 列表，与 `pattern` 互斥）、`serial`（string，`?`，缺省按 `resolve_serial`）。
- **返回**：`{ props: { key: value } }`。
- **可能错误**：`INVALID_ARG`、`DEVICE_GONE`、`MULTIPLE_DEVICES`。
- **前置条件**：无。**dry-run**：`—`。

#### `device_partitions`
- **用途**：枚举分区表。优先 `/proc/partitions` + `getprop ro.boot.slot_suffix`；fastboot 域用 `fastboot getvar partition-type`。
- **参数**：`serial`（string，`?`，缺省按 `resolve_serial`）。
- **返回**：`{ partitions: [ { name, size, slot, type } ] }`。
- **可能错误**：`TOOL_MISSING`、`DEVICE_GONE`、`MULTIPLE_DEVICES`。
- **前置条件**：无。**dry-run**：`—`。

#### `device_mounts`
- **用途**：解析 `/proc/mounts`（与 mountinfo 同源、固定 6 字段，解析更稳），给出挂载表与 `is_mount_point` 查询。
- **参数**：`point`（string，`?`，只返回该挂载点）、`serial`（string，`?`，缺省按 `resolve_serial`）。
- **返回**：`{ mounts: [ { source, target, fstype, opts, isMountPoint } ] }`。
- **可能错误**：`DEVICE_GONE`、`MULTIPLE_DEVICES`。**前置条件**：无。**dry-run**：`—`。

#### `recovery_mounts`
- **用途**：**recovery 域**挂载查询。读 `/proc/self/mountinfo`，给出挂载表 + 常见分区 `known` 视图
  （`data`/`cache`/`system`/`vendor`/`boot`/`recovery`/`persist`），让调用方一眼看出 `/data`
  是否解密挂载（决定能否 push/pull 到 `/data`）。
- **参数**：`serial`（string，`?`，缺省按 `resolve_serial`）。L0 只读，**无确认令牌**。
- **返回**：
  `{ data: { mounted, fstype, source, opts, decrypted }, mounts: [ … ], known: { <name>: { mounted, fstype } } }`；
  `known[name]` 未出现在 mountinfo → `{ mounted: false, fstype: null }`（如实）。
- **`data.decrypted` 是派生判定，不是独立探针**：`/data` 在 mountinfo 中挂在真文件系统
  （`data.mounted=true`）即视为可用/已解密——这是从挂载表推出的结论，不单独探测 `/data` 加密状态。
- **可能错误**：`WRONG_MODE`（非 recovery；hint 指向 `device_mounts`）、`DEVICE_GONE`（设备不在 adb 域）、
  `MULTIPLE_DEVICES`。读 mountinfo 失败 → `BUSINESS_FAILURE`（不静默空返回）。
- **前置条件**：`mode=recovery`。**dry-run**：`—`。**审批级**：`L0`。

#### `device_serial_check`
- **用途**：校验设备 serial 与配置期望一致（`device.expected_serial`）。
- **参数**：`expected`（string，`?`，缺省取配置 `device.expected_serial`）、`serial`（string，`?`，缺省按 `resolve_serial`）。
- **返回**：`{ serial, expected, match }`。
- **可能错误**：`STATE_UNKNOWN`（serial 读不到）、`DEVICE_GONE`、`MULTIPLE_DEVICES`。
- **前置条件**：无。**dry-run**：`—`。

#### `device_reboot`
- **用途**：**显式目标**的 reboot（`adb reboot <target>`），源为任一 adb 可连接态（system / recovery）。
  `target=recovery / system / bootloader（fastboot）`。**禁止裸 reboot**（R2）。
- **参数**：
  | 名 | 类型 | 范围/默认 | 必填 |
  |---|---|---|---|
  | `target` | enum | `recovery`/`system`/`bootloader` | 是 |
  | `wait` | boolean | 默认 `true`：reboot 下发成功后等目标态出现并确认；`false`=立即返回 `{target, waitFor}`（不加等待字段） | 否 |
  | `timeoutMs` | integer | 等目标态出现的总超时；默认 `transport.reboot_wait_timeout_ms`（120000） | 否 |
  | `confirmToken` | string | L2 确认令牌 | 否 |
  | `serial` | string | 目标设备序列号；缺省按 `resolve_serial` | 否 |
- **返回**：`wait=false` → `{ target, waitFor: "recovery"|"system"|"fastboot" }`；
  `wait=true` → `{ target, waitFor, confirmed: bool, mode: <最后观察到>, elapsedMs: int }`
  （成功 `confirmed:true` + `mode=<目标态>`；**超时 → `confirmed:false`** + 最后观察态，**绝不抛错/编造**）。
- **可能错误**：`REDLINE`（裸 reboot）、`INVALID_ARG`、`NOT_AUTHORIZED`、`DEVICE_GONE`、`MULTIPLE_DEVICES`。
- **前置条件**：adb 可见（源 system/recovery）。**dry-run**：`√`（默认 true）。**审批级**：`L2`；
  `device.reboot_require_confirm=false` → 降为 `L1`（保留前置快照，免令牌，不再 dry-run）。

#### `device_adb_server_restart`
- **用途**：重启主机侧 **adb server**（`adb kill-server` → `adb start-server`）并重新枚举设备。
  用于「Windows 设备管理器（USB 枚举层）仍显示设备、但 `adb devices` 列不出」的 **adb server 半死**场景
  ——设备在位而 adb transport 表丢失/卡住，不是设备掉了。
- **参数**：`confirmToken`（string，`?`，L2 确认令牌，先 dry-run 获取）。
- **返回**：`{ restarted: true, kill: {exitCode, stdout, stderr}, start: {...},
  devices, connectableCount, targetSerial, ambiguous }`（重启后重新枚举）。
- **可能错误**：`TOOL_MISSING`（主机无 adb）、`NOT_AUTHORIZED`（坏令牌）、
  `BUSINESS_FAILURE`（kill-server / start-server 非 0，带退出码证据）。
- **前置条件**：无。**dry-run**：`√`（默认 true；无令牌只回显计划、**零副作用**）。**审批级**：`L2`。
- **安全**：`kill-server` 会断开**所有** adb 客户端（其它终端 / IDE / scrcpy）→ 全局副作用，必须显式确认；
  工具**绝不自动触发**（区别于传输层的只读重连）。

> **诊断增强（C）**：`DEVICE_GONE` / `TRANSPORT_RETRY_EXCEEDED` 的 `hint` 会提示——若 Windows 设备管理器
> 仍显示设备而 `adb devices` 列不出，多半是 adb server 半死，用本工具重启后再试。

### 2.2 `shell`（脚本执行、后台作业与等待/取日志、中断）

> 工程约束：设备侧命令**一律脚本落盘**（`stage`→`push`→`run`），绝不内联拼 shell 字符串（F1）。
> 前台 `adb shell` 有 ~220 s 硬上限（F5）——长任务必须后台 + 文件轮询。

#### `shell_run`
- **用途**：在设备上执行**已落盘**的脚本（`sh /data/local/tmp/x.sh`）。
- **参数**：
  | 名 | 类型 | 范围/默认 | 必填 |
  |---|---|---|---|
  | `remotePath` | string | 设备上已存在（先前 push） | 是 |
  | `args` | string[] | `?`，脚本位置参数 | 否 |
  | `as` | enum | `shell`/`su`/`magisk_su`；默认 `su`（recovery 用 `shell`） | 否 |
  | `timeoutMs` | integer | ≤ `transport.shell_hard_cap_ms`（默认 210000） | 否 |
  | `background` | boolean | 默认 `false` | 否 |
  | `outputFile` | string | `?`，后台时必填（设备端落盘路径） | 条件 |
  | `pullLocal` | string | `?`，每轮拉取本地副本 | 否 |
- **返回**：`{ exitCode, stdout, stderr, background, polledBytes }`。
- **可能错误**：`SCRIPT_SYNTAX`、`NO_ROOT`、`SHELL_TIMEOUT`、`TRANSPORT_RETRY_EXCEEDED`、`DEVICE_GONE`。
- **前置条件**：脚本已 push；`as=su` 需 root 可用（§5.4）。
- **dry-run**：`—`（执行本身只读/验；脚本内写操作走 §8 三道闸）。

#### `shell_bg_start`
- **用途**：后台作业（`setsid`/`nohup`），输出写设备端文件（F5）。
- **参数**：`remotePath`、`args`（`?`）、`outputFile`（必填，设备端）、`as`（`?`）。
- **返回**：`{ jobId, outputFile }`。
- **可能错误**：`NO_ROOT`、`SCRIPT_SYNTAX`、`DEVICE_GONE`。
- **前置条件**：脚本已 push。**dry-run**：`√`（默认 true）。

#### `shell_bg_wait`
- **用途**：等待后台作业，轮询文件增长；每轮拉取 `pullLocal` 本地副本。
- **参数**：`jobId`（string，必填）、`timeoutMs`（`?`）、`pullLocal`（`?`）。
- **返回**：`{ jobId, done, exitCode, polledBytes, elapsedMs }`。
- **可能错误**：`SHELL_TIMEOUT`、`STATE_CHANGED`、`DEVICE_GONE`。
- **前置条件**：`jobId` 有效。**dry-run**：`—`。

#### `shell_bg_logs`
- **用途**：取后台作业当前输出（设备端文件 + 本地副本）。
- **参数**：`jobId`、`tail`（integer，`?`，末 N 行）。
- **返回**：`{ jobId, stdout, bytes }`。
- **可能错误**：`INVALID_ARG`、`DEVICE_GONE`。**前置条件**：`jobId` 有效。**dry-run**：`—`。

#### `shell_interrupt`
- **用途**：中断/取消后台作业（发送信号或 kill，**按 cmdline 匹配**而非进程名，F26）。
- **参数**：`jobId`（必填）、`signal`（enum，`INT`/`TERM`/`KILL`，默认 `TERM`）。
- **返回**：`{ jobId, signaled }`。
- **可能错误**：`INVALID_ARG`、`STATE_CHANGED`。**前置条件**：`jobId` 有效。**dry-run**：`√`。

#### `shell_stream_start`
- **用途**：跑脚本时实时看日志。设备侧落盘 + 主机侧**按行游标**增量读取（**不推送、不冒充流式**）。
  三通道：`script`（用户脚本 stdout+stderr，主体，**必选**）/ `system`（`logcat -v threadtime` follow）/
  `kernel`（整表 dump + kmsg 时间戳去重；**绝不含 clear 参数**，R16/F29）。
- **参数**：`remotePath`（必填）、`args`（`?`）、`channels`（`?`，缺省三通道全开，**必须含 `script`**）、
  `confirmToken`（`?`）、`serial`（`?`）。
- **返回**：`{ streamId, serial, mode, channels: {通道→{available, file, jobId?, reason, detail?}},
  cursor, maxLinesPerRead, maxFileBytes }`。通道不可用**必须**给 `reason`
  （`WRONG_MODE`/`NO_LOGCAT`/`NO_DMESG`/`NO_ROOT`），绝不用空 `lines` 冒充「没有日志」。
- **可能错误**：`INVALID_ARG`（未知通道 / 缺 `script`）、`SCRIPT_SYNTAX`（闸二按脚本语义扫描）、
  `DEVICE_GONE`、`NO_ROOT`（仅 kernel 通道，**降级上报而非失败**：脚本/系统通道照常）。
- **前置条件**：脚本已 push；`kernel` 需 root（recovery 域天然 root）。**dry-run**：`√`（默认 true）。

#### `shell_stream_read`
- **用途**：增量读取日志通道。**L0 只读**，调用方可自由循环轮询（不需确认令牌）。
- **参数**：`streamId`（必填）、`channels`（`?`，缺省全部）、`maxLines`（`?`，clamp 到 `stream.read_max_lines`）。
- **返回**：`{ streamId, channels: {通道→{available, lines, cursor, total, pending, alive, state,
  stopped, bytes, exitCode}} }`；不可用通道 `{available:false, reason, lines:[]}`。
- **游标语义**：游标 = 已交付的**完整行数**（设备侧 `wc -l` 只数 `\n`，末尾半行不计入 →
  游标天然落在整行处，不切半行、不受 UTF-8 多字节影响）。超出 `maxLines` 的部分**不丢**，
  由 `pending` 报积压。**可能错误**：`INVALID_ARG`（streamId 无效）、`DEVICE_GONE`。
- **前置条件**：`streamId` 有效（登记表随进程生命周期，server 重启即失效）。**dry-run**：`—`。

#### `shell_stream_stop`
- **用途**：停止流并上报每通道剩余未读行数（**只探 `TOTAL`，不推进游标** → 调用方再 `read` 一次收尾）。
- **参数**：`streamId`（必填）、`reason`（`?`）、`confirmToken`（`?`）。
- **返回**：`{ streamId, channels: {通道→{stopped, reason, pending}} }`。
- **可能错误**：`INVALID_ARG`、`DEVICE_GONE`。**前置条件**：`streamId` 有效。**dry-run**：`√`。

### 2.3 `files`（push/pull/ls/stat/校验和；路径受白名单约束）

> 所有设备端路径必须命中 `security.path_whitelist`（§8 闸二），否则 `PATH_DENIED`。

#### `files_push`
- **用途**：推送本地文件/脚本到设备（`mkdir -p` 目标目录；`chmod`）。
- **参数**：`localPath`（必填）、`remotePath`（必填，白名单）、`mode`（octal，`?`，默认 `0755` 若为脚本）。
- **返回**：`{ remotePath, bytes, sha256 }`。
- **可能错误**：`PATH_DENIED`、`DATA_NOT_MOUNTED`、`DATA_NOT_WRITABLE`、`DEVICE_GONE`、`TOOL_MISSING`。
- **前置条件**：目标目录存在或可建；`/data` 写需挂载可写（§5.5）；L1 要求前置状态快照。
  `/data` 写**强制重探**（不复用快照缓存）：挂载/解密可在写前瞬间变化，缓存会拿到旧判定，
  造成「已解密仍拒」与「未挂载却放行」两类误判；非 `/data` 写（`/tmp` 等）仍走缓存。
- **审批级**：`L1`（前置状态快照 + 路径白名单，**不需确认令牌**）。**dry-run**：无（L1 直接执行，不回显计划）。

#### `files_pull`
- **用途**：拉取设备文件到本地（取证）。
- **参数**：`remotePath`（必填）、`localPath`（必填）。
- **返回**：`{ localPath, bytes, sha256 }`。
- **可能错误**：`DEVICE_GONE`、`TOOL_MISSING`。**前置条件**：无。**dry-run**：`—`。

#### `files_ls`
- **用途**：列目录。
- **参数**：`remotePath`（必填）、`recursive`（boolean，默认 `false`）。
- **返回**：`{ entries: [ { name, path, size, mtime, mode } ] }`。
- **可能错误**：`PATH_DENIED`、`DEVICE_GONE`。**前置条件**：无。**dry-run**：`—`。

#### `files_stat`
- **用途**：stat 单文件/目录。
- **参数**：`remotePath`（必填）。**返回**：`{ path, exists, size, mtime, mode, fstype }`。
- **可能错误**：`PATH_DENIED`、`DEVICE_GONE`。**前置条件**：无。**dry-run**：`—`。

#### `files_checksum`
- **用途**：校验和（`sha256sum`/`md5sum`，缺失时回落 `toybox`）。
- **参数**：`remotePath`（必填）、`algo`（enum，`sha256`/`md5`，默认 `sha256`）。
- **返回**：`{ path, algo, digest }`。
- **可能错误**：`PATH_DENIED`、`TOOL_MISSING`。**前置条件**：无。**dry-run**：`—`。

### 2.4 `logs`（dmesg、logcat 过滤、bugreport、截图、录屏、recovery 域截图）

#### `logs_dmesg`
- **用途**：取证。**禁止 `dmesg -c`**（会销毁证据，F29/R19）；只 `dmesg > 文件` 后 pull。
- **参数**：`filter`（string，`?`）、`tail`（integer，`?`）、`pullLocal`（`?`）。
- **返回**：`{ localPath, bytes, filtered }`。
- **可能错误**：`NO_ROOT`（非 root 系统 `dmesg` denied，U13）、`TOOL_MISSING`、`DEVICE_GONE`。
- **前置条件**：root 或可读。**dry-run**：`—`。

#### `logs_logcat`
- **用途**：logcat 过滤。
- **参数**：`tag`（`?`）、`level`（enum `V/D/I/W/E/F`，`?`）、`pid`（`?`）、`tail`（integer，`?`）、`buffer`（enum `main/system/crash/radio/all`，默认 `all`）。
- **返回**：`{ lines: [ { ts, pid, tid, level, tag, msg } ] }`。
- **可能错误**：`DEVICE_GONE`、`TOOL_MISSING`。**前置条件**：系统域。**dry-run**：`—`。

#### `logs_bugreport`
- **用途**：抓 bugreport（系统域）。
- **参数**：`pullLocal`（`?`）、`timeoutMs`（`?`，后台）。
- **返回**：`{ localPath, bytes }`。
- **可能错误**：`WRONG_MODE`、`DEVICE_GONE`。**前置条件**：域 ∈ {system}。**dry-run**：`—`。

#### `logs_screenshot`
- **用途**：截图（`screencap`）并拉回。
- **参数**：`pullLocal`（`?`）、`display`（integer，默认 0）。
- **返回**：`{ localPath, bytes, width, height }`。
- **可能错误**：`WRONG_MODE`、`DEVICE_GONE`。**前置条件**：域 ∈ {system}。**dry-run**：`—`。

#### `recovery_screenshot`
- **用途**：**按设备当前 mode 分派**查看当前画面：`system` 域走标准 `screencap`（与 `logs_screenshot` 同构）；
  **recovery 域**按 `recovery.capture.mode` 配置选通道：`skyward_capture`（设备侧 recovery 二进制内置
  帧缓冲截图子命令，raw RGBA→PNG）或 **DRM 探针**通道（recovery 无 `screencap`、通常也无 fbdev）。
  `recovery_screenshot` 是**统一入口**，覆盖「系统域 + 第三方 recovery 域」两种场景（用户明确要求）。
- **命名理由**：recovery 域没有 `screencap`、通常也没有 fbdev（`/dev/fb0`），画面来自 **DRM/KMS**
  （现代设备高通 `msm_drm`/DPU，`/dev/dri/card0`）；唯一通道是**设备侧读回 scanout 帧**，
  机制与 `logs_screenshot` 完全不同，故独立成工具。
- **实现通道（按优先级，配置驱动 + 探测校正）**：
  ① **skyward_capture**（`recovery.capture.mode=auto|skyward_capture`）：Skyward 系 recovery 的
  `recovery` 二进制**内置** `capture` 子命令（`recovery capture [--count N] [--interval MS]
  [--card PATH] <OUT>`；`<OUT>` 是输出**目录**，默认 `--card /dev/dri/card0`=DRM/KMS）；
  输出 **raw RGBA** `cap-000.rgba` 起递增，**无 PNG/JPEG 封装、无文件头、无行 padding**
  （1080×2400×4=10,368,000 B/帧）。**argv[0] 加固**：Skyward 某些构建的 `main.rs` 在 clap 之前
  按 argv[0] 分派——进程名基名命中集合 `{recovery, 7za, avbctl, resetprop, unzip, zstd}` 即绕过
  clap：`recovery` 直接进服务分支（跑 UI、设面板模式→atomic commit，弄黑 recovery 界面且 clap
  不执行），其余 5 个（安装脚本用的辅助工具名）进安装脚本分支；故检测/执行一律改走 `/tmp` 软链
  （`recovery.capture.link_name`，默认 `/tmp/.adm_skyward`，`ln -sf` 幂等重建），使进程名基名不落
  该集合（真机验证：软链 `.adm_skyward capture --count 1 <dir>` 正常 exit 0）。软链基名命中集合
  → 配置错误（`INVALID_ARG`，不静默分派）。capture 输出目录为**位置参数**形态
  （`<OUT>`，MIX4 0.6.1 构建实测 `Usage: recovery capture [OPTIONS] <OUT>`；对端 Rust 源码确认
  `out` 为位置参数，无 `--out`/flag 形态）。
  检测 = **先 `ln -sf` 确保软链**、再运行 `<link_name> <subcommand> --help`：`exit_code==0`
  且 stdout 含帧前缀（`cap-`）即可用（子命令不存在时退出码非 0，真机为 2）。尺寸**从 capture
  自报的 stdout 解析**（形如 `<OUT>/cap-000.rgba 1080x2400 in 48 ms`），**绝不硬编码**；解析不到
  → `UNSUPPORTED`。帧落设备侧 `/tmp`（recovery 态 `/sdcard` 未挂载、不可写）。`auto` 时探测可用
  则走此通道，否则回退 ②。清理只删输出目录，**不删软链**（留 `/tmp` 供复用，`ln -sf` 幂等保证一致）。
  ② **DRM 探针**（`recovery.capture.mode=drm_probe` 或 `auto` 时 skyward 不可用；**已验证路径**：
  `GETCRTC`/`GETPLANE` 枚举 plane→crtc→活动 `fb_id` → **legacy `GETFB`(0xAD)** → `PRIME_HANDLE_TO_FD` →
  `mmap` dma-buf fd 读回；`GETFB2`(0xCE) 在 msm/DPU 返回 `EINVAL`，**不可作主路径**；`fb_id` 不稳定
  （TWRP 持续重提交），**每次截图须重新枚举 + 有限重试**；`/dev/dri/card0` 的 `read()` 阻塞，唯一读回
  途径是 mmap PRIME fd；需 `CAP_SYS_ADMIN` 或 DRM master，recovery `su` 已具备）
  ③ fbdev 回落（读 `/dev/fb0`，仅支持 fbdev 的老 recovery）
  ④ 均不可用 → `UNSUPPORTED` + `hint`（改用 TWRP GUI 手动截图 / `logs_screenshot` 在 system 域）。
- **参数**：`pullLocal`（`?`，本地保存路径，缺省自动生成）、`maxWidth`（integer，`?`，等比缩放到最大宽）。
- **返回**：`{ localPath, bytes, width, height, channel, verified }`；`channel` ∈
  {`skyward_capture`,`drm_probe`,`screencap`}，`verified` 恒 `false`（unverified，§12）。
  skyward_capture 额外返回 `{pitch, bpp, pixelFormat, frameLayout, remoteTmp, remoteCleanupOk,
  captureStdout}`，且 `fbId`/`frame` 恒 `None`（不适用，与 `drm_probe` 键集合一致供消费方统一取用）。
  `fbdev` 回落**未实现**（真机无 `/dev/fb0`；如遇支持 fbdev 的老 recovery，按 §2.4 通道③另行扩展）。
- **可能错误**：`WRONG_MODE`（不在 system/recovery 域）、`UNSUPPORTED`（无可用通道或读回受限、
  skyward stdout 未自报尺寸）、`TOOL_MISSING`（recovery 域探针缺失 / skyward 强制模式子命令不可用）、
  `BUSINESS_FAILURE`（skyward capture 执行失败）、`INVALID_ARG`（`recovery.capture.mode` 配置非法、
  软链基名命中 argv[0] 拦截集合）、
  `DEVICE_GONE`。
- **前置条件**：域 ∈ {system, recovery}。
- **审批级**：**L0 只读**（不改设备状态）。**dry-run**：`—`。
- **硬约束（如实）**：读不回 scanout 帧**必须** `UNSUPPORTED`，**绝不**返回全黑/空白图冒充成功；
  skyward 尺寸未从 stdout 解析到**绝不编造**。
- **状态标注（如实）**：recovery 域 DRM 探针已在 `<serial_A>`（MIX4 / odin）与 `<serial_B>`（15 Ultra /
  xuanyuan）两台真机**端到端验证读回成功**（TWRP 界面；1080×2400 与 1440×3200、`fbId=59`、
  `pitch=4352`、内存序 `RGBX8888`=R,G,B,X、`getfb2`=EINVAL）；skyward_capture 通道已在 `<serial_A>`
  真机验证（`recovery capture --count 1` → stdout 自报 `cap-000.rgba 1080x2400 in 48 ms`、
  10368000 B、像素内存序 R,G,B,A 且 A=FF，见 `probes/skyward_capture_findings.md`）；像素通道序由
  `probe.frame_layout` 配置（默认 `rgbx`，`bgrx` 为可切换备选），两机图标色（WLAN 蓝 / 清除数据红 /
  安装绿 / 恢复紫）与真机目视一致（见 §R5 修订）；
  **建议保持 `unverified`**（§12 泛化规则）以便**其它设备复验**——不同驱动/内核读回路径可能不同；
  首次在其它设备使用请自行确认。system 域 `screencap` 路径**未在真机验证**（需 system 域设备）。
- **实现阶段**：**Phase 2 已实现**（system→`screencap`；recovery→配置驱动：`skyward_capture` +
  `drm_probe` 双通道）。

#### `logs_screenrecord`
- **用途**：录屏（`screenrecord`），后台跑、定时停止。
- **参数**：`durationSec`（integer，1–180，默认 30）、`pullLocal`（`?`）、`bitrate`（integer，`?`）。
- **返回**：`{ localPath, bytes, durationSec }`。
- **可能错误**：`WRONG_MODE`、`SHELL_TIMEOUT`。**前置条件**：域 ∈ {system}。**dry-run**：`√`。

### 2.5 `apps`（install/uninstall、pm/am 常用、权限查询）

#### `apps_install`
- **用途**：安装 APK。写操作 → 闸三（确认令牌）。
- **参数**：`apkPath`（必填，本地）、`options`（enum[]，`-r`/`-d`/`-g`，`?`）、`confirmToken`（必填）。
- **返回**：`{ package, installed }`。
- **可能错误**：`NOT_AUTHORIZED`、`CONFIRMATION_REQUIRED`、`WRONG_MODE`、`DEVICE_GONE`。
- **前置条件**：域 ∈ {system}；`confirmToken` 有效。**dry-run**：`√`。

#### `apps_uninstall`
- **用途**：卸载 APK。写操作 → 闸三。
- **参数**：`package`（必填）、`keepData`（boolean，默认 false）、`confirmToken`（必填）。
- **返回**：`{ package, uninstalled }`。
- **可能错误**：`NOT_AUTHORIZED`、`CONFIRMATION_REQUIRED`、`WRONG_MODE`、`DEVICE_GONE`。
- **前置条件**：域 ∈ {system}。**dry-run**：`√`。

#### `apps_pm`
- **用途**：`pm` 常用子命令（**仅白名单**：`list packages`、`list packages -3`、`path`、`dump`、`get-app-links`、`query-activities`）。
- **参数**：`subcommand`（enum，白名单）、`args`（string[]，`?`）。
- **返回**：`{ output }`。
- **可能错误**：`REDLINE`（非白名单子命令，如 `pm clear` 未经确认）、`WRONG_MODE`、`DEVICE_GONE`。
- **前置条件**：域 ∈ {system}。**dry-run**：`—`（只读子命令）。

#### `apps_am`
- **用途**：`am` 常用（`start`、`start-service`、`broadcast`、`force-stop`、`kill`）。
- **参数**：`action`（enum）、`component`（string，`?`）、`extras`（object，`?`）。
- **返回**：`{ output }`。
- **可能错误**：`WRONG_MODE`、`DEVICE_GONE`。**前置条件**：域 ∈ {system}。**dry-run**：`√`（`force-stop`/`kill`）。

#### `apps_permissions`
- **用途**：查询应用权限。
- **参数**：`package`（必填）、`group`（string，`?`）。
- **返回**：`{ package, permissions: [ { name, granted } ] }`。
- **可能错误**：`WRONG_MODE`、`DEVICE_GONE`。**前置条件**：域 ∈ {system}。**dry-run**：`—`。

### 2.6 `net`（接口/路由/DNS、真实连通性验证、抓包启停）

> **recovery 域联网限制**：`net_*` 在 `recovery` 域执行时**依赖该 recovery 本身是否支持并建立了网络，不是通用能力**。
> 只有**支持联网的 recovery**（如 Skyward recovery 会拉起 `wlan0` 并取得 `192.168.128.x` 地址）才有接口/路由/DNS 可读、可做真实连通性验证；
> **AOSP 原生 recovery 通常无网络栈**（`wlan0` 未拉起、无默认路由），此时 `net_*` 返回空接口表/无默认路由，`net_verify` 因
> 「被测接口无地址或无唯一默认路由」失败——属**设备侧能力限制，非工具缺陷**。
> 可用判据：`StateSnapshot.network`（§5.1）是否含非空 `ifaces`/`defaultRoutes`。系统域不受此限。

#### `net_interfaces`
- **用途**：接口列表（`/sys/class/net` + `operstate` + 统计）。
- **参数**：`iface`（string，`?`）。
- **返回**：`{ interfaces: [ { name, operstate, addr, rxPackets, rxBytes, txPackets, txBytes, txDropped } ] }`。
- **可能错误**：`DEVICE_GONE`。**前置条件**：无。**dry-run**：`—`。

#### `net_routes`
- **用途**：路由表（`/proc/net/route` + `ip route`，recovery 无 `ip` 则只读 proc）。
- **参数**：`iface`（`?`）。
- **返回**：`{ routes: [ { iface, dest, via, metric, onlink } ] }`。
- **可能错误**：`DEVICE_GONE`、`TOOL_MISSING`。**前置条件**：无。**dry-run**：`—`。

#### `net_dns`
- **用途**：DNS 配置（`/etc/resolv.conf`、`getprop net.dns*`、`dumpsys connectivity`）。
- **参数**：无。**返回**：`{ servers: [ ... ], systemProps: { ... } }`。
- **可能错误**：`DEVICE_GONE`。**前置条件**：无。**dry-run**：`—`。

#### `net_verify`
- **用途**：**真实连通性验证**（§11.1）。步骤固定：①确保被测接口**唯一**默认路由（必要时降其它接口）
  ②确保 `ping_group_range` 非空（临时写宽，用完**逐字节还原**）③发**真实 ICMP**（`toybox ping -c N target`）
  ④只信**业务接口**计数（`rx_packets`/`rx_bytes` 增长且 `tx_dropped==0`）。
  **禁止**只读计数器下「可用」结论。
- **参数**：`target`（`?`，默认 `net.verify.icmp_target`）、`count`（integer 1–100，默认 5）、
  `iface`（必填，被测接口）、`restore`（boolean，默认 true，结束后还原路由与 ping_group_range）。
- **返回**：`{ sent, received, lossPercent, iface, gatewayNoIcmp, evidence: { baseline, after } }`。
- **可能错误**：`TOOL_MISSING`（无 ping/toybox ping）、`STATE_CHANGED`、`INVALID_ARG`、`DEVICE_GONE`。
- **前置条件**：被测接口有地址；`ping_group_range` 可写宽（root）。**dry-run**：`√`。

#### `net_capture_start`
- **用途**：抓包启停（`tcpdump`/`dumpcap`，若设备无则提示装探针或 host 侧抓）。
- **参数**：`iface`（`?`）、`filter`（`?`）、`remoteFile`（`?`）。
- **返回**：`{ captureId, remoteFile }`。
- **可能错误**：`TOOL_MISSING`、`NO_ROOT`。**前置条件**：root；工具存在。**dry-run**：`√`。

#### `net_capture_stop`
- **用途**：停止抓包并拉回。
- **参数**：`captureId`（必填）、`pullLocal`（`?`）。
- **返回**：`{ captureId, localPath, bytes }`。
- **可能错误**：`INVALID_ARG`、`DEVICE_GONE`。**前置条件**：`captureId` 有效。**dry-run**：`—`。

### 2.7 `power`（电池、温度、CPU/内存采样）

#### `power_battery`
- **用途**：电池状态（`/sys/class/power_supply/*`、`dumpsys battery`）。
- **参数**：无。**返回**：`{ level, status, health, tempC, voltageUv }`。
- **可能错误**：`DEVICE_GONE`。**前置条件**：无。**dry-run**：`—`。

#### `power_thermal`
- **用途**：温度（`/sys/class/thermal/thermal_zone*`）。
- **参数**：无。**返回**：`{ zones: [ { name, tempC } ] }`。
- **可能错误**：`DEVICE_GONE`。**前置条件**：无。**dry-run**：`—`。

#### `power_sample`
- **用途**：CPU/内存采样（`/proc/stat`、`/proc/meminfo`、`top` 或 toybox `top`），可后台跑。
- **参数**：`intervalMs`（integer，默认 1000）、`durationSec`（integer，`?`，后台）、`pullLocal`（`?`）。
- **返回**：`{ samples: [ { ts, cpuPct, memUsedKb, memTotalKb } ], localPath }`。
- **可能错误**：`TOOL_MISSING`、`DEVICE_GONE`。**前置条件**：无。**dry-run**：`√`（后台）。

### 2.8 `fastboot`（devices/getvar/flash(白名单)/reboot/set_active）与 recovery 域工具（`recovery_sideload`（`adb sideload`）/`recovery_input`（触摸注入））

> 主机侧 `fastboot`（配置 `fastboot_path`）；默认**禁止** `erase`/`format`/`oem *`（§1.3）。
>
> **fastboot 域设备解析**：fastboot 态下 `adb devices -l` **不枚举**该设备（fastboot 是独立 USB 协议），
> 故 fastboot 工具族的目标序列号一律经 `fastboot devices` 解析（§5.2 交叉验证），**不得**走 adb 轻量快照
> （否则永远「不在可连接状态」）。解析规则同 §3：显式 `serial` > `device.expected_serial` > 唯一一台；
> 多台未指定 → `MULTIPLE_DEVICES`；无设备/指定不在场 → `DEVICE_GONE`。

#### `fastboot_devices`
- **用途**：`fastboot devices`。
- **参数**：无。**返回**：`{ devices: [ { serial, state } ] }`。
- **可能错误**：`TOOL_MISSING`（找不到 fastboot）。**前置条件**：无。**dry-run**：`—`。

#### `fastboot_getvar`
- **用途**：`fastboot getvar <var>`。
- **参数**：`var`（string，必填；白名单：`current-slot`、`slot-count`、`partition-type:*`、`has-slot:*`、`product`、`version`）、`serial`（`?`，缺省按 resolve_serial；多台 fastboot 设备时应显式指定，命中则下发 `fastboot -s <serial>`）。
- **返回**：`{ var, value }`。
- **可能错误**：`INVALID_ARG`（非白名单 var）、`TOOL_MISSING`。**前置条件**：fastboot 可见。**dry-run**：`—`。

#### `fastboot_flash`
- **用途**：刷写**白名单分区**（§1.3）。写操作 → 闸三。**默认禁止引导链**。
  `slots` ∈ `{active, a, b, both}`（默认 `active`）控制 A/B 槽位刷写。
- **参数**：
  | 名 | 类型 | 范围/默认 | 必填 |
  |---|---|---|---|
  | `partition` | string | 白名单分区（§1.3） | 是 |
  | `image` | string | **本地镜像**，校验存在 | 是 |
  | `slots` | enum | `active`/`a`/`b`/`both`；默认 `active` | 否 |
  | `slot` | string | **旧参数（向后兼容）**：`_a`→`slots=a`、`_b`→`slots=b`；与 `slots` 都传且不一致 → `INVALID_ARG` | 否 |
  | `backupPath` | string | 该分区当前内容的分区级备份（本地文件）；与 `backupSha256` 成对 | 否 |
  | `backupSha256` | string | `backupPath` 的 sha256，与文件实际哈希一致才放行 | 否 |
  | `confirmToken` | string | 确认令牌（L1 敏感分区必填） | 否 |
  | `serial` | string | 目标设备序列号；缺省按 `resolve_serial` | 否 |
- **slots 解析**：
  - `active` → 刷 `[partition]`（无后缀）；
  - `a`/`b` → 刷 `[partition_a]` / `[partition_b]`；
  - `both` → 若 `fastboot getvar partition-type:<partition>_ab` 返回**有效类型** → 刷
    `[partition_ab]`（逻辑分区一次，备份键 `slot=""`）；否则刷
    `[partition_a, partition_b]`（两条命令，按 `_a` 再 `_b`）。
- **备份闸（§8）**：
  - `active`/`a`/`b`：同现逻辑（`is_backed_up(serial, partition, 槽位)` 或显式 `backupPath`/`backupSha256`）。
  - `both` 逻辑 `_ab`：`is_backed_up(serial, partition, "")` 或显式 `backupPath`（一个文件即逻辑分区内容，合法）。
  - `both` 槽对：**两个槽都必须已备份**
    `is_backed_up(serial, partition, "_a") and is_backed_up(serial, partition, "_b")`（或 EDL 整闪存）；
    **显式 `backupPath`/`backupSha256` 在此分支被拒**（`INVALID_ARG`，hint：一个文件代表不了两槽，
    用 `fastboot_backup_partition` 分别备份 `partition_a` 与 `partition_b`）。
- **返回**：
  `{ partition, slots, slot, targets: [...], image, sha256, size, flashed: [...], partial: bool }`
  （`slot` 为解析后的槽位后缀：`""`/`_a`/`_b`，槽对为 `"_a/_b"`；`targets`=意图刷写目标，
  `flashed`=实际成功目标）。
  **槽对部分失败**（第一条成功、第二条失败）→ `{ partial: true, flashed: [...], failed: [...] }`
  （`failed` 每项 `{ target, slot, exitCode, stdout, stderr }`），已刷的照常 `mark_write`——
  **绝不冒充全部成功**；全部失败 → `BUSINESS_FAILURE`。
- **可能错误**：`REDLINE`（分区不在白名单/引导链未解锁）、`INVALID_ARG`（slots/slot 冲突、槽对显式备份）、
  `NOT_AUTHORIZED`、`CONFIRMATION_REQUIRED`、`BACKUP_REQUIRED`、
  `BOOT_IMAGE_INVALID`（§11.4 校验失败）、`TOOL_MISSING`、`DEVICE_GONE`。
- **前置条件**：fastboot 可见（目标经 `fastboot devices` 解析，§2.8 注）；分区在白名单；boot 镜像校验通过（§11.4，否则**绝不刷**）；`confirmToken` 有效。
- **审批级**：`boot`/`system`/`recovery` 带前置备份 = **L1**；其余可逆白名单分区 = **L2**；引导链分区 = **L4**（拒绝）。
- **dry-run**：`√`。

#### `fastboot_reboot`
- **用途**：**显式目标**的 reboot。**禁止**裸 `fastboot reboot`（会进系统且可能触发槽位切换，F17/R2）。
  含 `target=edl`（进入 9008/EDL，L3）。
- **参数**：`target`（enum，`recovery`/`system`/`bootloader`/`edl`，必填）、
  `wait`（boolean，默认 `true`：reboot 下发成功后等目标态出现并确认；`false`=立即返回 `{target, waitFor}`）、
  `timeoutMs`（integer，等目标态总超时；默认 `transport.reboot_wait_timeout_ms`（120000））、
  `confirmToken`（`?`，**L2 确认令牌**，默认 dry-run：无令牌只回计划、不下发）、`secondConfirm`（`?`，`target=edl` 另需二次人工确认（**L3**））。
- **返回**：`wait=false` → `{ target, waitFor: "recovery"|"system"|"fastboot"|"edl" }`；
  `wait=true` → `{ target, waitFor, confirmed: bool, mode: <最后观察到>, elapsedMs: int }`
  （成功 `confirmed:true` + `mode=<目标态>`；**超时 → `confirmed:false`** + 最后观察态，**绝不抛错/编造**）。
- **可能错误**：`REDLINE`（裸 reboot）、`NOT_AUTHORIZED`、`LEVEL_UPGRADE_REQUIRED`、`DEVICE_GONE`。
- **前置条件**：fastboot 可见（目标经 `fastboot devices` 解析，§2.8 注）；`target=edl` 需 **L3 二次审批**（§1.3.1）。**dry-run**：`√`。

#### `fastboot_set_active`
- **用途**：设置活动槽。**默认禁止**（R2：改活动槽会落到坏槽）；显式配置 `security.allow_set_active`（默认 false）。
- **参数**：`slot`（enum `_a`/`_b`，必填）、`confirmToken`（必填）。
- **返回**：`{ slot }`。
- **可能错误**：`REDLINE`（未解锁）、`NOT_AUTHORIZED`、`DEVICE_GONE`。
- **前置条件**：`security.allow_set_active=true`（目标经 `fastboot devices` 解析，§2.8 注）。**dry-run**：`√`。

#### `recovery_sideload`
- **命名理由**：实际执行的是 **`adb -s <serial> sideload <file>`**，属 **recovery 域**（不是 fastboot 命令），
  故不再沿用 `fastboot_sideload` 之名；命令由主机侧 `adb` 发起，向处于 **sideload 状态**的 recovery
  推送 OTA/zip 包。
- **用途**：向已进入 `sideload` 状态的 recovery 推送 OTA/zip 包并触发安装（`adb sideload`）。
  **写操作** → 闸三；**默认 dry-run**。
- **参数**：
  | 名 | 类型 | 范围/默认 | 必填 |
  |---|---|---|---|
  | `file` | string | **本地文件路径**；必须**存在且非空**；做基本识别（zip/OTA 包：magic 或扩展名+头部），不符 → `INVALID_ARG` | 是 |
  | `confirmToken` | string | L2 确认令牌 | 是 |
  | `timeoutMs` | integer | 默认 `transport.sideload_timeout_ms`（600000）；**独立超时**，**不占用** `transport.shell_timeout_ms`（220 s 上限） | 否 |
  | `cancel` | boolean | 默认 `false`；`true`=取消进行中的长传输 | 否 |
- **返回**：`{ sent: bool, packageBytes: int, sha256: string, mode: "recovery" }`。
- **可能错误**：`INVALID_ARG`（文件不存在/为空/非 zip-OTA 识别）、`WRONG_MODE`（不在 recovery 或未进入
  sideload 状态）、`NOT_AUTHORIZED`、`CONFIRMATION_REQUIRED`、`SHELL_TIMEOUT`、`DEVICE_GONE`、`TOOL_MISSING`。
- **前置条件**：`mode==recovery` **且** 设备已进入 `sideload` 状态（`state.probe.sideload`）；
  `file` 存在且非空；zip/OTA 识别通过；`confirmToken` 有效。
- **审批级**：**L2**（默认 dry-run + 确认令牌，§1.3.1/§8 闸三）。
- **dry-run**：`√`。
- **状态标注（如实）**：本能力**未在该项目真机上验证过**，属**标准 AOSP 命令**；首次使用请自行
  确认包与设备（标注 **unverified**，§12 泛化规则）。

#### `recovery_input`
- **命名理由**：recovery 域通常无 `input`（toolbox 裁剪）与 `screencap`，但触摸控制器节点在
  root 下可写（`/dev/input/event*`），`/system/bin/sendevent` 可注入多点触摸事件，从而
  **驱动 recovery UI**（菜单点击 / 上下滚动）。这是 recovery 域独有的**输入**能力，独立成工具。
- **用途**：向 recovery 域触摸设备注入 `tap`（单点）/ `swipe`（多插值点）手势，坐标为
  **显示坐标**（内部动态换算为设备坐标）。**写操作** → 闸三；**默认 dry-run**。
- **参数**：
  | 名 | 类型 | 范围/默认 | 必填 |
  |---|---|---|---|
  | `action` | string | `tap` / `swipe` | 是 |
  | `x` / `y` | integer | 起点（显示坐标，≥0，<显示宽/高） | 是 |
  | `x2` / `y2` | integer | 终点（显示坐标，`swipe` 必填） | 否（`swipe` 必填） |
  | `durationMs` | integer | `swipe` 时长；缺省 `recovery.input.default_duration_ms` | 否 |
  | `confirmToken` | string | L2 确认令牌（先 dry-run 获取） | 否（执行必填） |
  | `serial` | string | 目标设备；缺省按 `resolve_serial`（多台未指定 → `MULTIPLE_DEVICES`） | 否 |
- **坐标标定（全部动态发现，禁止硬编码×10）**：触摸设备节点与 `ABS_MT_POSITION_X/Y` 轴 max 来自
  `getevent -pl`（只读）；显示分辨率来自 `/sys/class/drm/*/modes`（只读）；
  比例 = 轴 max / 显示分辨率，显示坐标 → 设备坐标。触摸设备枚举失败 / 无 `WxH` / 坐标越界
  → `UNSUPPORTED` / `INVALID_ARG`（优雅报错）。
- **注入**：生成 `sendevent` 序列（`EV_ABS` ABS_MT_SLOT / ABS_MT_TRACKING_ID / ABS_MT_POSITION_X/Y、
  `EV_KEY` BTN_TOUCH DOWN/UP、`EV_SYN` SYN_REPORT），stage→push→run→清理；参数数组，
  **绝不内联拼 shell 串**；`tap` 单点，`swipe` 多插值点（步数 = `durationMs / step_ms`）。
- **返回**：`{ injected, action, touchDevice, display, scale, displayPoints, devicePoints, steps, exitCode, remoteCleanupOk }`。
- **可能错误**：`WRONG_MODE`（不在 recovery 域）、`INVALID_ARG`（坐标越界/缺参/坏 action）、
  `UNSUPPORTED`（无触摸设备/无 `getevent`/无显示分辨率）、`NOT_AUTHORIZED`、`CONFIRMATION_REQUIRED`、
  `BUSINESS_FAILURE`（`sendevent` 不可用/节点不可写）、`DEVICE_GONE`、`MULTIPLE_DEVICES`。
- **前置条件**：`mode==recovery`；触摸设备带 `ABS_MT_POSITION_X/Y`；`confirmToken` 有效。
- **审批级**：**L2**（默认 dry-run + 确认令牌，§1.3.1/§8 闸三；可驱动 UI/触发 recovery 动作）。
- **dry-run**：`√`。
- **安全（如实）**：注入只生成标准多点触摸序列；**不触碰任何动作项**（不点击安装/清除数据/
  重启/挂载），仅用滚动手势 + 返回/还原坐标；调用方负责选点，工具本身不做菜单语义。
- **实现阶段**：**Phase 2 已实现**（真机 `<serial_A>` recovery 验证：滚动 + 返回还原）。

### 2.9 `edl`（9008/EDL 探测与救砖；四域覆盖的第四域）

> **定位**：9008（EDL）是救砖最后通道（逻辑变砖基本可救，硬砖仅在存储芯片物理损坏或 CPU 烧毁）。
> 覆盖它但**从严**：探测/读 chipinfo/列分区 = **L0**；整闪存备份 = **L3**；写 GPT/底层分区、
> 上传 firehose、erase 引导分区 = **L4（默认禁止 + 硬开关）**。
> **L4 工具默认不注册**，需进程内硬开关 + 物理授权文件放行；未放行返回 `NOT_AUTHORIZED` 或
> `LEVEL_UPGRADE_REQUIRED`。sahara-mcp 覆盖 9008 但**无 confirm/dry-run**，我方**做全审批即差异化**（附录 B）。
> 9008 事实（枚举名、PBL 兜底、进入方式、可直写 GPT/XBL/tz/hyp）见 §1.5 与 §5.2，标注为
> **行业通行认知，非 AOSP 官方文档**。
> **USB 传输层可行性（判定：受限可实现，见 `docs/PHASE2-EDL-FEASIBILITY.md`）**：9008 枚举 + sahara/firehose
> 字节流**可纯 Python 标准库实现、不需 libusb**（Win=`ctypes`+SetupAPI/WinUsb；Linux=`/dev/bus/usb`+
> `ioctl(USBDEVFS_*)`；macOS=IOKit，**未验证**）。但**各平台都有非 Python 宿主前置**（Win 需 WinUSB/QCUSB
> 驱动绑定；Linux 需 `usbfs` + 权限；mac 需 IOKit + entitlement），这些**不是 Python 依赖**——**不得**把
> 「零第三方 Python 依赖」宣传成「零环境前提」；`edl_detect` 的 `hint` 必须区分「无依赖缺失」与「**驱动/权限
> 前置缺失**」（给安装 WinUSB/QCUSB 或 udev 规则的具体指引）。
> **平台矩阵（用户决策 D1：mac 不支持）**：Windows = **可实现**（`ctypes`+SetupAPI/WinUsb，且必须走
> `WinUsb_Initialize` 入口，旧 `WinUsb_GetDeviceHandle` 在 Win11 `winusb.dll` 已不存在）；Linux = **可实现**
> （`/dev/bus/usb`+`ioctl(USBDEVFS_*)`，`USBDEVFS_BULK` 编号依赖指针宽度，须用 `_IOC` 宏 + `ctypes.sizeof`
> 计算，禁止硬编码）；**macOS = 不支持** → 全 7 个 `edl_*` 工具一律 `TOOL_MISSING` + `hint`（指引外接
> `edl.py`/libusb；**本项目不实现 IOKit 路径、不引入 libusb**，守住全平台零第三方 Python 依赖）。

#### `edl_detect`
- **用途**：探测 9008/EDL 设备（`adb reboot edl` / 厂商组合键进入后，USB 枚举
  `Qualcomm HS-USB QDLoader 9008`）。**只读**，不改状态。
- **参数**：`refresh`（boolean，默认 `false`）。
- **返回**：`{ present: bool, devices: [ { serial, transport, usbId } ] }`。
- **可能错误**：`TOOL_MISSING`（host 侧 edl 工具/火线协议缺）、`EDL_UNAVAILABLE`（无 9008 设备）。
- **前置条件**：无。**审批级**：**L0**。**dry-run**：`—`。

#### `edl_chipinfo`
- **用途**：读 9008 芯片信息（sahara handshake / chipinfo）。**只读**。
- **参数**：无。
- **返回**：`{ chipId, elementId, swVersion, emmcOrUfs, serial }`；字段依 sahara 版本取不同 `exec_cmd`
  （`chipId`=`msm_hw_id`(`0x02`)/V3 `chip_id_v3`(`0x0A`)；`serial`=`SAHARA_EXEC_CMD_SERIAL_NUM_READ`(`0x01`)；
  `swVersion`=`GET_SOFTWARE_VERSION_SBL`(`0x07`)，均**非 AOSP 官方字段**，§12 U7）。
  **`emmcOrUfs` 无法仅凭 sahara 判定**：取 `"unknown"`，须待 `edl_upload_firehose` 后由
  `supported_functions`/`storage_info` 决策，**不得硬编码**（§1.2 设计原则 3）。
- **可能错误**：`EDL_UNAVAILABLE`、`TOOL_MISSING`。
- **前置条件**：`edl_detect` 发现设备。**审批级**：**L0**。**dry-run**：`—`。

#### `edl_partition_list`
- **用途**：枚举底层分区表（GPT 分区表、XBL/ABL/tz/hyp 等全部）。**只读**。
- **参数**：无。
- **返回**：`{ partitions: [ { name, startSector, sizeSectors, type } ] }`；`startSector`/`sizeSectors` 单位为
  `SECTOR_SIZE_IN_BYTES`（默认 512，**verify**），`type` 为 GPT 分区类型 GUID/字符串（**verify**）。
- **可能错误**：`EDL_UNAVAILABLE`、`TOOL_MISSING`、`LEVEL_UPGRADE_REQUIRED`（**firehose 未加载**时 →
  `actionable=needs_firehose`）。
- **前置条件**：**`edl_upload_firehose` 成功**（读 GPT 必须已加载 firehose；仅 `edl_detect` 不够）→
  本工具虽为 L0，但**硬前置**依赖 L4 工具成功（「读前置」）。**审批级**：**L0**。**dry-run**：`—`。

#### `edl_upload_firehose`
- **用途**：上传 firehose 编程器（`prog_emmc_firehose_ddr.elf` / `prog_ufs_firehose_ddr.elf`），
  进入可写底层分区的状态。**高危（L4）**。
- **参数**：
  | 名 | 类型 | 范围/默认 | 必填 |
  |---|---|---|---|
  | `firehosePath` | string | 本地已存在 | 是 |
  | `programmer` | enum | `emmc`/`ufs`；默认按 `edl_chipinfo` 探测 | 否 |
  | `confirmToken` | string | L4 放行令牌 | 是 |
- **返回**：`{ uploaded, programmer, chipId, swVersion }`；`uploaded` 判定 = **收到 `<?xml` 且 `configure` 成功**
  （**不是**「发送完成」；发送完成≠可用），否则 `uploaded=false`。
- **可能错误**：`EDL_UNAVAILABLE`、`TOOL_MISSING`、`NOT_AUTHORIZED`、`LEVEL_UPGRADE_REQUIRED`、`INVALID_ARG`
  （`firehosePath` 与 `edl_chipinfo` 的 emmc/ufs 不匹配）。
- **前置条件**：`edl_detect` 发现设备；`firehosePath` 与 emmc/ufs **匹配**（`prog_emmc_firehose_ddr.elf` vs
  `prog_ufs_firehose_ddr.elf`；部分设备需**免授权/签名**编程器，§12 U7，**verify**）；**L4 硬开关已开 +
  物理授权文件在位**；`confirmToken` 有效。
- **审批级**：**L4**（默认禁止）。**dry-run**：`强制`（默认拒绝，需硬开关 + 令牌）。

#### `edl_partition_write`
- **用途**：写一个**底层分区**（GPT/XBL/ABL/tz/hyp/…）。**高危（L4），默认禁止**。
- **参数**：`partition`（必填，需 `edl_partition_list` 确认存在）、`image`（必填，本地，校验存在）、
  `confirmToken`（必填）、`verifyAfter`（boolean，默认 true，写后读回校验）。
- **返回**：`{ partition, bytes, sha256, verified }`。
- **可能错误**：`EDL_UNAVAILABLE`、`NOT_AUTHORIZED`、`LEVEL_UPGRADE_REQUIRED`、`REDLINE`、
  `BACKUP_REQUIRED`（L3 备份缺失）、`INVALID_ARG`（image 大小 > 分区大小，参考实现校验 sectors）、
  `UNSUPPORTED`（`verifyAfter=true` 但 loader 不支持读回）、`TOOL_MISSING`。
- **前置条件**：`edl_upload_firehose` 成功；`image` 大小 ≤ 分区大小；**L4 硬开关 + 物理授权**；
  整分区备份已就位；`confirmToken` 有效；`verifyAfter=true` 时需 loader 支持读回
  （先查 `supported_functions`，缺失 → `UNSUPPORTED` 而非静默跳过，「绝不冒充成功」）。
- **审批级**：**L4**（默认禁止）。**dry-run**：`强制`。

#### `edl_erase_partition`
- **用途**：擦除一个底层分区（含 GPT 引导分区）。**高危（L4），默认禁止**。
- **参数**：`partition`（必填，`edl_partition_list` 确认）、`confirmToken`（必填）、`secureErase`（boolean，默认 false）。
- **返回**：`{ partition, erased }`。
- **可能错误**：`EDL_UNAVAILABLE`、`NOT_AUTHORIZED`、`LEVEL_UPGRADE_REQUIRED`、`REDLINE`、
  `BACKUP_REQUIRED`、`INVALID_ARG`、`TOOL_MISSING`。
- **前置条件**：`edl_upload_firehose` 成功；**L4 硬开关 + 物理授权**；整分区备份已就位；`confirmToken` 有效。
- **审批级**：**L4**（默认禁止）。**dry-run**：`强制`。

#### `edl_backup_full`
- **用途**：整闪存（或指定分区）备份到主机。救砖前**必须**先做；是 L3 的「备份」前置手段。
- **参数**：`localPath`（必填，本地目录）、`partitions`（string[]，`?`，缺省=全部）、`verify`（boolean，默认 true）。
- **返回**：`{ localPath, partitions: [ { name, bytes, sha256 } ], totalBytes }`；建议备份后立即本地
  `sha256sum` 校验；备份写满前先校验磁盘空间（`verify`）。
- **可能错误**：`EDL_UNAVAILABLE`、`TOOL_MISSING`、`DATA_NOT_WRITABLE`（本地不可写）、`INVALID_ARG`、
  `LEVEL_UPGRADE_REQUIRED`（**firehose 未加载** → `actionable=needs_firehose`）。
- **前置条件**：**`edl_upload_firehose` 成功**（备份要读 flash，必须已加载 firehose；仅 `edl_detect` 不够，
  否则规格自相矛盾）；`localPath` 可写。**审批级**：**L3**（默认关，需二次人工确认）。
  **本工具是 L3/L4 写操作的强制前置**（§1.3.3 安全底线 2），**不可经配置关闭**。
- **dry-run**：`√`。

### 2.10 `probe`（探针推送与采集）

#### `probe_push`
- **用途**：推送设备侧探针（静态二进制），用于主机侧做不了的事。
- **参数**：`localBinary`（必填）、`remotePath`（`?`，默认 `/tmp/`——recovery 域恒可用，不依赖 `/data` 挂载）、`mode`（默认 `0755`）、
  `confirmToken`（`?`，L1 确认令牌；先 dry-run 获取）。
- **返回**：`{ remotePath, sha256 }`。
- **可能错误**：`DATA_NOT_WRITABLE`、`DEVICE_GONE`、`CONFIRMATION_REQUIRED`。
  **前置条件**：`/data` 可写（§5.5）。**审批级**：**L1**（任务硬约束加严：**确认令牌 + 默认 dry-run**，
  缺令牌只回显计划并签发一次性令牌，绝不静默写设备）。**dry-run**：`√`。

#### `probe_collect`
- **用途**：运行探针采集（长时间采样、断电前刷盘、批量采集）。
- **参数**：`remotePath`（必填）、`args`（`?`）、`timeoutMs`（`?`，后台）、`pullLocal`（`?`）。
- **返回**：`{ exitCode, stdout, localPath, bytes }`。
- **可能错误**：`TOOL_MISSING`、`SHELL_TIMEOUT`、`DEVICE_GONE`。**前置条件**：探针已 push。**dry-run**：`√`。

#### `probe_status`
- **用途**：探针/工具就绪自检（`which`/`ls`，F6 自带自检）。
- **参数**：`remotePath`（`?`）。**返回**：`{ present: { [tool]: bool } }`。
- **可能错误**：`DEVICE_GONE`。**前置条件**：无。**dry-run**：`—`。

### 2.11 工具能力矩阵（域 → 存在性，查表 + 探测校正）

同一命令在不同域存在性不同，工具层**查表**（`resources/tool_matrix.toml`），**不假设存在**；
会话开始与域切换时用一次存在性探测校正。

| 能力 | recovery(root) | 系统(无root) | 系统(Magisk) | 缺失时 |
|---|---|---|---|---|
| `id`→uid=0 | 有 | 无(uid=2000) | 经 `su -c` | `su -c id` |
| `ip` | **没有** | 有 | 有 | `ifconfig`+`/proc/net/{route,fib_trie}`+rtnetlink |
| `ifconfig` | 有(toybox) | 有 | 有 | — |
| `ping` | 只有 `toybox ping` | 有 | 有 | `toybox ping` |
| `route` | **没有** | 有 | 有 | `cat /proc/net/route` |
| `/sbin` | **不存在** | — | — | **不要 exec 任何 `/sbin/*`**（F2） |
| `nc -U` | 存在但 **SOCK_STREAM** | — | — | 自编 SOCK_SEQPACKET 客户端（F4） |
| `grep` | toybox 默认 **ERE** | 有 | 有 | 一律 `-E`（F13） |
| `dmesg` | 可读 | **denied** | 可读 | 取证在 root 域完成（U13） |
| `/sys/bus/msm_subsys/**` | 可读 | **denied** | 可读 | 仅 root 域 |
| `AF_QIPCRTR` | 有 | **socket: Permission denied** | 有 | 只在 root 域跑 QMI |
| `su` | recovery 直接 root，无需 su | 无 | `su -c`/`magisk su` | — |
| `getprop` | 有 | 有 | 有 | — |
| `fastboot`(主机) | — | — | — | 唯一能写分区的域：`flash 白名单`/`reboot <target>` |
| `edl`(主机) | — | — | — | **独立传输**：9008 不是 adb 域；firehose 编程器在 host 侧（§2.9），`edl_detect` 探测 |

> 注：QMI/`subsys`/`/dev/ipa` 等蜂窝专属行仅作**本项目证据**（附录 A），通用 MCP 不将其作为产品能力；
> 但「工具存在性因域而异、缺失即报 `TOOL_MISSING` 并给替代」这一**通用规则**必须落地。
> `edl` 行：9008 走**独立 USB 传输**（host 侧 edl/firehose），不是 adb/fastboot 的设备域，`mode=edl` 由
> `edl_detect` 探测确认（§5.2）。

---

## 3. 错误码表（全局枚举）

所有工具返回统一结构（§1.4）。错误码**全局枚举**（**共 27 项**，以 `errors.py` 实际枚举为准），含义稳定，调用方按码处理。`message` 必须指名真因（§16）。

| 码 | 含义 | 何时抛 | 调用方如何应对 |
|---|---|---|---|
| `INVALID_ARG` | 参数非法 | 校验失败（缺 `0x` 前缀、hex 含空格、枚举越界、var 不在白名单、pattern 与 keys 互斥） | 检查参数后重发（业务错误，**不自动重试**） |
| `STATE_UNKNOWN` | 状态判不出 | §9：任一关键项 `unknown` 且 `state.probe.require_known` 命中 | **拒**。`device_status refresh=true` 后人工判断；**绝不猜** |
| `STATE_CHANGED` | 状态与预期不符 | 中途设备离开 recovery / 槽位变化 / 接口消失（F25） | 按「状态变了」处理，重新判别（§6.3）；不当作命令失败 |
| `WRONG_MODE` | 当前域与工具要求不符 | 工具前置要求某域，实际在另一域 | 按提示 `fastboot_reboot recovery`/`system` 切换后重发 |
| `NO_ROOT` | 需要 root 但当前域无 | 非 root 系统域读 `dmesg`/`/sys`/QMI → denied | 切 root 域；不原地补救 |
| `DATA_NOT_MOUNTED` | `/data` 未真挂载 | `is_mount_point("/data")==false` 时尝试写 | 先挂载/解密；**严禁**把写入当成功（F19 影子写入） |
| `DATA_NOT_WRITABLE` | `/data` 挂载但不可写 | 写探针失败 | 换持久目录（`/data/local/tmp` 需先建） |
| `REDLINE` | 命中红线/白名单外 | §8 闸二拦截（分区、路径、命令、子命令） | 见 `check_policy` 的 `hint`（安全替代）；**换安全替代，绝不绕过** |
| `PATH_DENIED` | 设备路径不在白名单 | `security.path_whitelist` 未命中 | 换白名单路径；`hint` 列出允许的前缀 |
| `NOT_AUTHORIZED` | 未授权写操作 | 缺 `confirmToken` / `authorize` | 由**用户**显式确认（闸三）；授权一次性，不累积 |
| `CONFIRMATION_REQUIRED` | dry-run 需确认才执行 | `dryRun=true` 且未传确认 | 先 dry-run 看「计划（plan）」，再显式确认 |
| `TRANSPORT_RETRY_EXCEEDED` | 传输层重试超限 | 超 `max_attempts=5` 或总预算 60 s（§6.4） | 结构性中止；读 `attempts`/`elapsed_ms`/`last_error`/`evidence`/`hint`；**不静默吞** |
| `ADB_OFFLINE` | adb 设备 offline/unauthorized | `adb devices` 状态非 `device` | 处理授权/重启 adb server（有界重连 §6）；再判别状态 |
| `DEVICE_GONE` | 设备不可达/重枚举 | `adb devices -l`/`fastboot devices` 不见 | 检查 USB；有界重连；超限抛 `TRANSPORT_RETRY_EXCEEDED` |
| `PORT_DRIFT` | 动态句柄（QMI 端口/接口/mux id）漂移 | 参数出现字面量句柄，或上次记录的端口本次扫不到（F9/R15） | 每阶段前重扫；**禁止硬编码**；`hint` 给重扫建议 |
| `SHELL_TIMEOUT` | adb shell 触及硬上限 | 单次超 `shell_hard_cap_ms=220000`（F5） | 改后台（`shell_bg_start` + 文件轮询），不前台硬等 |
| `TOOL_MISSING` | 主机/设备缺工具 | 查 `fastboot_path`、`which`、能力矩阵（§2.11） | 用矩阵「缺失时」替代；替代也缺 → 拒并给 `hint`（装/配置） |
| `CRASH_COUNT_CHANGED` | 子系统健康计数变化（曾崩溃） | 传输层失败时**先问** `crash_count`，变化则取代超时（F21/R13） | **不重试**；`hint`：重启（`fastboot_reboot recovery`）+ 停下取证 |
| `SCRIPT_SYNTAX` | 脚本语法/编码错 | CRLF、`sh` 报语法错（F16） | 重新落盘（LF），再 push；不内联 |
| `BOOT_IMAGE_INVALID` | boot 镜像校验失败 | §11.4 任一检查不过 | **绝不刷**；查打包器；用 §11.4 定位 |
| `BUSINESS_FAILURE` | 业务层失败 | 业务逻辑/解析失败 | **直接抛**（§7），不自动重试；记录上下文上报 |
| `NOT_IMPLEMENTED` | 明确未实现/禁止 | 未解锁的引导链/改槽 | 提示「禁止/未实现」；不要尝试 |
| `LEVEL_UPGRADE_REQUIRED` | 当前审批级不足 | L2 操作在未确认（无令牌）、L3 无二次审批/备份、L4 硬开关未开 | 按 §1.3.1 升级审批（补令牌/二次确认/开硬开关+物理授权）；`actionable` 区分 `needs_confirm`/`needs_backup`/`blocker` |
| `BACKUP_REQUIRED` | 需先整分区备份 | L3/L4 写底层分区前未备份（§1.3.3） | 先 `edl_backup_full` 或 fastboot 侧分区备份；`actionable=needs_backup` |
| `EDL_UNAVAILABLE` | 无 9008 设备/无 firehose | `edl_detect` 无设备，或 firehose 编程器缺失 | 检查 USB（`Qualcomm HS-USB QDLoader 9008`）；提供 firehose；`actionable=retryable` |
| `UNSUPPORTED` | 当前域不支持该能力 | 如 `logs_bugreport` 在 recovery | 用域内替代或切换域 |
| `MULTIPLE_DEVICES` | 多台可连接且未指定 serial | 中心化 `resolve_serial`（§3.1）解析出多台可连接且无 `serial`、`device.expected_serial` 为空 | **确定性拒绝，绝不静默选第一台**；先 `device_list` 查看，再显式传 `serial` 或设置 `device.expected_serial`；`actionable=blocker`；**不自动重试** |

> 分层：`TRANSPORT_RETRY_EXCEEDED`/`ADB_OFFLINE`/`DEVICE_GONE`/`SHELL_TIMEOUT` = **传输层**（有界重连，§6）；
> 其余 = **业务层**（不自动重试，§7）。`MULTIPLE_DEVICES` 属业务层 blocker（调用方决策错误，不是单设备重连问题），
> **不入** `TRANSPORT_LAYER_CODES`。调用方据此分流。

### 3.1 serial 解析规则（多设备支持）

所有以设备为目标的工具都接受可选 `serial` 参数；未传时按**中心化 `resolve_serial`**（`transport.py`）解析，
优先级固定（绝不静默猜第一台）：

| 序 | 条件 | 结果 |
|---|---|---|
| a | 显式传入 `serial` | 用它 |
| b | `device.expected_serial` 非空 | 用它 |
| c | 恰好一台可连接设备 | 自动用那一台 |
| d | 多台可连接且 a/b 均无 | `MULTIPLE_DEVICES`（blocker） |
| e | a/b 指定的 serial 不在场（未连接/离线/未授权） | `DEVICE_GONE` |

`device_list` 是**纯枚举**：即使无可连接设备也完整返回 `{devices, connectableCount, targetSerial, ambiguous, fastbootCount}`
（不抛 `DEVICE_GONE`；fastboot-only 设备以 `domain=fastboot` 合并展示，不参与目标解析），供调用方先看清设备再定向。`serial` 一路透传到
`read_only_snapshot(ctx, serial=…)`/`full_snapshot(…)` → `transport.device_status(serial=…)`/`state.snapshot(serial=…)`。

---

## 4. 策略默认值（集中一处可改，不改代码）

全部在 `config.py` 集中 + 包内 `android_debug_mcp/data/defaults.toml`（wheel 自包含，随 package-data 分发）；
`get_policy`/`set_policy` 可读改（`set_policy` 仅限「可改」列）。
**产品代码禁止把任何阈值/次数/路径写成字面量**——一律读策略。
配置覆盖优先级（高→低）：环境变量 `ADM_CONFIG_PATH`（指向一个 TOML 文件，覆盖 defaults.toml 的对应键）>
包内 `android_debug_mcp/data/defaults.toml` > 源码树 `config/defaults.toml`（editable/开发树回退）> 代码内置默认；
测试与部署用 `ADM_CONFIG_PATH` 注入自定义配置，不依赖环境。

### 4.1 传输层与重连

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `transport.max_attempts` | `5` | 是 | 重试**上限**（首次 + 重试） |
| `transport.budget_ms` | `60000` | 是 | **总预算** 60 s（超限抛 `TRANSPORT_RETRY_EXCEEDED`） |
| `transport.backoff_base_ms` | `1000` | 是 | 初始退避 |
| `transport.backoff_max_ms` | `30000` | 是 | 退避封顶 |
| `transport.backoff_multiplier` | `2.0` | 是 | 指数倍率 |
| `transport.backoff_jitter` | `0.2` | 是 | 抖动比例（±20%），**必须有**（防同步共振） |
| `transport.adb_connect_timeout_ms` | `15000` | 是 | adb 连接/`adb devices` 超时 |
| `transport.shell_timeout_ms` | `210000` | 是 | 前台 `adb shell` 超时（**必须 < 220000**） |
| `transport.shell_hard_cap_ms` | `220000` | 否 | **硬上限**（~220 s 被掐断，F5），前台绝不越此 |
| `transport.sideload_timeout_ms` | `600000` | 是 | `recovery_sideload` 长传输超时（默认 10 分钟）；**独立于** `shell_timeout_ms`（220 s 上限），**不占用**前台 shell 超时 |
| `transport.poll_interval_ms` | `2000` | 是 | 后台作业文件轮询间隔 |
| `transport.poll_max_wait_ms` | `3600000` | 是 | 后台作业最长等待（默认 1 h） |
| `transport.reconnect_state_reprobe` | `true` | 否 | **必须 true**：重连成功后**重新判别状态**（§6.3） |
| `stream.read_max_lines` | `500` | 是 | `shell_stream_read` 单通道单次最多交付行数；超出部分不丢，由 `pending` 报积压 |
| `stream.max_file_bytes` | `33554432` | 是 | 单通道落盘上限（32 MiB）；超限停止采集器并标 `truncated=cap_exceeded` |
| `stream.kernel_poll_sec` | `1` | 是 | 内核日志通道轮询间隔（秒） |

### 4.2 状态判别

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `state.probe.timeout_ms` | `20000` | 是 | 状态快照整体超时 |
| `state.probe.refresh_stale_ms` | `3000` | 是 | 快照缓存有效期（未过期且 `refresh=false` 用缓存） |
| `state.probe.require_known` | `true` | 否 | **必须 true**：任一关键项 `unknown` → `STATE_UNKNOWN`（§9） |
| `state.probe.sideload` | `unknown` | 否 | 可探测（实现时探测，值可为 `unknown`/`ready`）；sideload 属**标准 AOSP 能力**，本项目**未实测**，标 **unverified**（§12 泛化规则）；未进入 sideload 状态时 `recovery_sideload` 拒（`WRONG_MODE`） |

### 4.3 写操作与安全

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `write.default_dry_run` | `true` | 否 | **必须 true**：真实写默认 dry-run，需确认令牌 |
| `write.confirm_token_ttl_ms` | `60000` | 是 | 确认令牌有效期（一次性，过期作废） |
| `security.forbidden_partitions` | `[bootloader, xbl, sbl*, tz, hyp, keymaster, devcfg, abl, vbmeta]` | 是 | 引导链/底层分区（默认禁刷，**L4**；含 `abl`/`vbmeta`，见 §1.3.1） |
| `security.allowed_partitions` | `[boot, recovery, system, vendor, dtbo, userdata, cache, persist]` | 是 | 常见可刷分区白名单（`vbmeta`/`abl` 已移至 L4 禁刷，不在其中） |
| `security.allow_bootloader_flash` | `false` | 是 | **显式**解锁引导链刷写（默认关） |
| `security.forbidden_fastboot_sub` | `[erase, format, oem]` | 是 | `fastboot` 禁止子命令 |
| `security.allow_block_direct_write` | `false` | 是 | 直写 by-name 块设备（默认关） |
| `security.confirm_pm_clear` | `true` | 是 | `pm clear` 需确认（默认必须） |
| `security.deny_rm_rf_root` | `true` | 否 | **必须 true**：拒绝 `rm -rf /` |
| `security.path_whitelist` | `[/data/local/tmp, /sdcard, /tmp, /data/misc/*, /data/adb/*]` | 是 | 设备路径白名单前缀 |
| `security.allow_set_active` | `false` | 是 | 改活动槽（默认关，R2；L2 令牌） |
| `security.l4_hard_switch` | `false` | 否 | **进程内硬开关**（L4 放行必要条件；**不可经配置文件开启**，仅代码/进程标志，§1.3.3） |
| `edl.firehose_path` | `""`（未配置） | 是 | firehose 编程器本地路径；缺失 → `EDL_UNAVAILABLE` |
| `edl.auth_file` | `""` | 否 | **物理授权文件**（L4 放行必要条件；缺失/不存在 → L4 拒，**不可经配置绕过**） |
| `edl.backup_dir` | `./edl-backups` | 是 | 9008 整闪存备份输出目录（`edl_backup_full`） |
| `probe.remote_tmp_dir` | `/tmp` | 是 | 设备侧探针帧输出 + 探针二进制默认目录；recovery 域恒可用，不依赖 `/data` 挂载（§2.4/§2.10） |

### 4.4 网络与连通性

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `net.verify.icmp_target` | `223.5.5.5` | 是 | 真实流量目标（§11.1） |
| `net.verify.icmp_count` | `5` | 是 | ICMP 包数 |
| `net.verify.accept_loss_percent` | `0` | 是 | 判定可用允许丢包率 |
| `net.metric.wifi` | `0` | 是 | WiFi 默认路由 metric |
| `net.metric.cell` | `30000` | 是 | 蜂窝默认路由 metric（示例值） |
| `net.counter_is_evidence` | `false` | 否 | **必须 false**：计数器不是证据（F12，不可改） |

### 4.5 主机工具路径

| 键 | 默认 | 可改 | 说明 |
|---|---|---|---|
| `adb_path` | `adb`（PATH） | 是 | 主机 adb；找不到 → `TOOL_MISSING` + `hint` |
| `fastboot_path` | `fastboot`（PATH） | 是 | 主机 fastboot；找不到 → `TOOL_MISSING` + `hint` |
| `device.expected_serial` | `""`（不校验） | 是 | 期望 serial（空=不校验） |
| `device.reboot_require_confirm` | `true` | 是 | 重启是否要求二次确认；`false` → 降为 L1 免令牌（仍保留前置快照） |

---

## 5. 状态矩阵（判定方法 + 判据）

> 判据全部来自**只读探测**；凡判据依赖的路径/接口/分区均从探测或配置读取，**不硬编码**。
> 通用 MCP 只覆盖「任何安卓设备」可判定的维度；蜂窝专属判据（QMI 端口、PS attach 等）只作附录 A。

### 5.1 状态快照（StateSnapshot）

主机侧一次 `adb` 会话取齐（设备侧一次性脚本 `resources/scripts/state_probe.sh`），缓存为 `StateSnapshot`：

```text
StateSnapshot {
  serial:      string,                  // 设备序列号（客户端定向依据；由探测/配置给出，不硬编码）
  mode:        "recovery" | "system" | "fastboot" | "edl" | "sideload" | "unknown",
  modeEvidence: { adbTransport, idUid, debuggable, recoveryBin, fastbootSerial, edlUsb },  // 判据原值
  slot:        "_a" | "_b" | "unknown",
  slotTrusted: bool,          // 是否已与 mode 交叉验证（§5.3）
  rootLevel:   "none" | "root" | "magisk" | "unknown",   // root=recovery adbd；magisk=su -c context
  data:        { mounted, writable, decrypted, localTmpReady },
  network:     { ifaces: [ { name, operstate, addr, rxPackets, rxBytes, txPackets, txBytes, txDropped } ],
                 defaultRoutes: [ { iface, via, metric } ],
                 wifiIface, cellIface },
  props:       { slotSuffix, debuggable, buildType, secure, bootCompleted, ... },
  probedAt:    timestamp, staleAfterMs: int
}
```

> **`network` 字段的 recovery 限制**：`network.ifaces`/`defaultRoutes`/`wifiIface` 在 `recovery` 域**只在支持联网的 recovery 下才非空**
> （Skyward recovery 拉起 `wlan0` 得 `192.168.128.x` 地址；实测见 `probes/skyward_capture_findings.md`）；
> AOSP 原生 recovery 无网络栈 → 字段为空，此时 `net_*`（§2.6）不可用，属**设备侧能力限制**。系统域始终有接口/路由。

### 5.2 模式判定（recovery / system / fastboot / edl / sideload / unknown）

| 判据 | 检测 | 判定 |
|---|---|---|
| recovery | `adb devices -l` 传输=`recovery`；`adb shell id`→`uid=0`；`getprop ro.debuggable`=`1`；`/system/bin/recovery` 存在 | mode=recovery（旁证：debuggable=1 + recovery 二进制） |
| 系统（无 root） | `adb shell id`→`uid=2000(shell)`；`ro.build.type`=`user`、`ro.secure`=`1`、`ro.debuggable`=`0`；`adb root`→`adbd cannot run as root` | mode=system，rootLevel=none |
| 系统（Magisk） | `su -c id`→`uid=0 context=u:r:magisk:s0`；`magisk -v`→`MAGISK:R` | mode=system，rootLevel=magisk |
| fastboot | `fastboot devices` 出 serial **且** adb 不见设备 | mode=fastboot（开机失败后 bootloader 会落到 fastboot，可刷回） |
| **edl（9008）** | USB 枚举出现 `Qualcomm HS-USB QDLoader 9008`（`edl_detect` 探测）；adb/fastboot 均不见设备 | mode=edl（9008 是**独立 USB 传输**，非 adb/fastboot 域；由 PBL 兜底触发，权限高于 fastboot，可直写 GPT/XBL/ABL/tz/hyp） |
| sideload（recovery 子状态） | `adb devices -l` 传输=`recovery`，且 recovery 侧显示已进入 `sideload` 会话（实现时探测：`adb` 输出/`getprop`；本项目未实测） | mode=recovery；`state.probe.sideload` ∈ {`unknown`,`ready`}，标 **unverified**；`mode==recovery` **且** 设备进入 sideload 状态才允许 `recovery_sideload`（否则 `WRONG_MODE`） |
| 判不出 | 上述皆无法确定 | mode=unknown → 写操作拒（§9） |

**9008/EDL 事实（写入规格，行业通行认知，非 AOSP 官方文档）**：
- 9008 = Qualcomm **EDL（Emergency Download）** 模式；USB 枚举名 `Qualcomm HS-USB QDLoader 9008`；
  由 **PBL（Pre-boot Loader）** 兜底触发。
- **进入方式**：`adb reboot edl`、厂商组合键、或擦除 sbl1 使其进入。
- **权限高于 fastboot**：可直连存储读写 **GPT 分区表、XBL、ABL、tz、hyp** 等全部底层分区，也能整闪存备份。
- **需要 firehose 编程器**（`prog_emmc_firehose_ddr.elf` / `prog_ufs_firehose_ddr.elf`），配合
  QFIL / edl.py / QPST / MiFlash；部分厂商需「免授权/签名」引导文件。
- **硬砖仅在存储芯片物理损坏或 CPU 烧毁**；逻辑变砖基本可救（9008 是最后救砖通道）。
- **事实来源标注**：上述为**行业通行认知**（非 AOSP 官方文档），本规格不把单一 CSDN 来源当权威引用。

**模式判断两个陷阱（必须写进实现）**：

1. `fastboot reboot` 进的是**系统**，不是 recovery；只有 `fastboot reboot recovery` 才进 recovery。
   → `fastboot_reboot` 必须**显式 target**，禁止裸 reboot。
2. 「探针脚本报 ROOT=no」在 recovery 是**误报**（recovery 里 `id` 就是 uid=0）。
   → root 判定**必须**用 `id`/`su -c`，不得用脚本的 ROOT 字段。

### 5.3 槽位判定

| 判据 | 检测 | 判定 | 备注 |
|---|---|---|---|
| 当前启动槽 | `getprop ro.boot.slot_suffix` | `_a`/`_b` | 本项目 recovery 实测 `_b` |
| **槽位真值不可盲信** | 与「人在哪个模式」**交叉验证** | recovery 里 `slot_suffix` 会误导；`reboot system` 常切到**反面槽**（`current.other()`） | `slotTrusted=false` 时涉及槽位的写操作拒 |
| 系统侧槽位 | `ro.boot.slot_suffix` + `sys.boot_completed` | 系统起来后 `=1` | — |

### 5.4 root 判定（rootLevel：none / root / magisk）

| 判据 | 检测 | 判定 |
|---|---|---|
| recovery root | `id`→`uid=0(root)` | rootLevel=root |
| **`su 0 id` 失败 ≠ 无 root** | 改用 `su -c id`；Magisk 用 `magisk su -c id` | 一律 `su -c`（F18）；`su 0 id` 有 PATH 怪癖，**禁用** |
| Magisk root | `su -c id`→`context=u:r:magisk:s0`；`magisk -v`→`MAGISK:R` | rootLevel=magisk |
| 健康标志（4 条同时） | `su -c id`、`magisk -v`、`ps` 有 magiskd、`ls /data/adb/magisk/` | 全满足=健康；≥3=可自愈；否则 NO_ROOT |

### 5.5 `/data` 判定（mounted / writable）

| 判据 | 检测 | 判定 | 备注 |
|---|---|---|---|
| **是否真挂载（唯一可靠）** | 读 `/proc/mounts`（与 `/proc/self/mountinfo` **同源**、固定 6 字段）判 `/data` 是挂载点（`is_mount_point`） | true 才算挂载 | **只看「能写」一定误判**（F19 影子写入）。⚠️ mountinfo 的 `mount_point` 是**第 5 字段**、`-` 之后才是 fstype——手写 `read` 极易错位（曾因此把 maj:min 当挂载点，`/data` 在**所有域**恒判未挂载） |
| **可写判定（只读）** | 挂载 ∧ 持久 fstype（非 `tmpfs`/`ramfs`/`rootfs` 影子）∧ `rw` 标志 | 三者全真才可写 | **不做哨兵写**：`rw` 标志 + 持久 fstype 即足以区分真存储与 tmpfs 影子；哨兵写会污染设备状态 |
| 解密状态 | `recovery data`→`every user's own files can be read` | 已解密 | 未实测；判不出就保持 `null`/unknown（**诚实**，不猜 true） |
| `/data/local/tmp` | **存在性检查**（`[ -d ... ]`） | 存在即 ready | `files_push` 自行 `mkdir`；显式 `/data/...` 路径依赖目录已存在（recovery 真机存在） |
| 影子目录防护 | fstype 感知：`tmpfs`/`ramfs`/`rootfs` → **影子** | 拒写 | 见下 |

> **影子写入事故（必须防）**：未解密时 `/data` 是 ramdisk 空目录，tmpfs 接受一切写入 → 假阳性。
> 一切 `/data` 写必须先 `is_mount_point("/data")`，再写探针，再写目标。

### 5.6 网络判定（WiFi / 蜂窝接口与地址）

| 判据 | 检测 | 判定 |
|---|---|---|
| WiFi 是否起来 | `cat /sys/class/net/wlan0/operstate` | `up`/`down` |
| WiFi 有无地址 | `ifconfig wlan0`；`/proc/net/fib_trie`；`/proc/net/route` | `inet 192.168.x.y`；recovery **没有 `ip`** |
| 蜂窝有无接口 | `ls /sys/class/net/` | `rmnet_*`/`wwan*` 存在 |
| 蜂窝有无地址 | `/proc/net/route`；`/proc/net/fib_trie` | 空/只有表头 = 无 IP |
| 默认路由 | `/proc/net/route` + `ip route` | metric 决定优先级（WiFi 0 < 蜂窝 30000） |

---

## 6. 核心能力一：自动重连（只在传输层，指数退避加抖动）

**原则**：重连**只**发生在传输层；**业务层刻意不自动重试**（§7）。重连成功后**必须重新判别状态**。
所有阈值来自 §4.1（`max_attempts=5`、`budget_ms=60000`、`jitter=0.2`），不散落字面量。

### 6.1 触发重连的传输层故障（白名单）

| 故障 | 检测 | 处理 |
|---|---|---|
| adb server 掉线 / 版本不匹配 | `adb` 返回 `adb server version doesn't match` / 连接失败 | 重启动 `adb server`（有界） |
| 设备重枚举 | `adb devices -l` 状态 = `offline` / `unauthorized` / serial 变化 | `ADB_OFFLINE`；重试后重新枚举 |
| 连接失败 | `adb connect`/`get-state` 失败 | 重连，指数退避 |
| shell 超时 | 单次 `adb shell` 超 `shell_hard_cap_ms` | `SHELL_TIMEOUT`（**不**重试同参数，转后台） |

### 6.2 退避算法

```
attempts = 0
t0 = now()
while attempts < max_attempts:
    err = attempt()                # 传输层动作（非业务）
    if success: break
    elapsed = now() - t0
    if elapsed >= budget_ms or attempts >= max_attempts: break
    delay = min(backoff_base_ms * multiplier^attempts, backoff_max_ms)
    delay = delay * (1 + uniform(-jitter, +jitter))     # 抖动必须有
    sleep(delay)
    attempts += 1
    if not device_visible(): break          # 退避后设备消失 → 直接 DEVICE_GONE
```

- **必须有抖动**（防多客户端/多设备同步共振）。
- **总预算硬顶**：`budget_ms=60000`；即使未达 `max_attempts`，超预算即抛。
- 退避后可做**轻量存在性检查**（`adb devices -l`），见不到直接抛 `DEVICE_GONE`，不浪费剩余重试。

### 6.3 重连成功后必须重新判别状态

- `transport.reconnect_state_reprobe=true`（不可关）：任何重连后，**立刻**跑一次 `device_status`（refresh）。
- 若新快照的 `mode`/`slot`/`rootLevel` 与操作前提不符 → 抛 `STATE_CHANGED`（不当作传输失败重试）。
- 典型：recovery 存在**不活动自动引导**（实测 ~63 s、以及「跑了约 3 h 只有 adb 轮询」后自动走，U10）→
  取证必须在**单条 shell 内一次完成**；发现离开按「状态变了」处理，**不**当命令失败重试。

---

## 7. 核心能力二：超限自动抛出 + 业务层不自动重试

### 7.1 结构化异常（超限必抛，含五项）

超限（`max_attempts` 或 `budget_ms`）时抛 `TRANSPORT_RETRY_EXCEEDED`，`error` 必带：

```jsonc
{ "ok": false, "error": {
    "code": "TRANSPORT_RETRY_EXCEEDED",
    "message": "adb 传输层 5 次尝试耗尽（37.2s），最后一步：shell 连接失败",
    "hint": "检查 USB 线与授权；adb server version 是否匹配；设备是否离线/未解锁",
    "evidence": {
        "attempts": 5, "elapsed_ms": 37200,
        "last_error": "Connection refused on 5037",
        "history": [ { "at": 0, "err": "..." }, ... ],
        "snapshot": { "mode": "recovery", "slot": "_b", "rootLevel": "root" }
    }
} }
```

### 7.2 业务层**刻意**不自动重试

| 业务失败示例 | 抛码 | 为什么**不**重试 |
|---|---|---|
| `/sbin` 不存在（F2） | `TOOL_MISSING` | 环境事实，重试不会让 `/sbin` 出现 |
| `/data` 未挂载仍写（F19） | `DATA_NOT_MOUNTED` | 每次都会写进影子目录，重试只会扩大污染 |
| 分区不在白名单 | `REDLINE` | 红线是安全边界，重试绕过即违规 |
| 状态判不出 | `STATE_UNKNOWN` | 盲执行风险 > 等待风险 |
| boot 镜像校验失败 | `BOOT_IMAGE_INVALID` | 刷坏会进 fastboot，重试刷坏更糟 |
| 连通性验证 | `BUSINESS_FAILURE` | 数据面不通是根因未解（附录 A U3），重试不改变 |

**边界**：
- 「传输成功但业务结论错误」（如连接建立但 `ps_attach=false`）→ 抛业务码（`BUSINESS_FAILURE`），**不得**降级成「再试一次」。
- 重连是**传输层**重连（adb/QMI 端点）；**不是**「再连一次业务」。业务重连需调用方显式再次调用工具。

---

## 8. 核心能力三：错误指令拒绝执行（三道闸）

任何写操作在下发前必须**顺序**过三闸；任一门不过即拒。「拒绝比执行便宜」——闸二在**命令下发前**拦截。

### 闸一：前置条件闸（root / 挂载 / 模式）

1. 必须持有新鲜 `StateSnapshot`（§5.1；过期自动 refresh）。
2. `mode` 必须匹配工具要求（否则 `WRONG_MODE`）。
3. `rootLevel` 满足要求（否则 `NO_ROOT`）。
4. 涉及 `/data` 写：`data.mounted==true` **且** `data.writable==true`（否则 `DATA_NOT_MOUNTED`/`DATA_NOT_WRITABLE`）。
5. 涉及分区写：`mode==fastboot` 且 serial 在 `fastboot devices` 中。
6. 任一关键项 `unknown` → `STATE_UNKNOWN`（§9）。
7. 不满足时**必须说明缺什么**（`hint` 指名：如「需要 root，但当前域 `rootLevel=none`」）。

### 闸二：红线闸（分区与路径白名单）

`policy.py` 查 `resources/redlines.toml`（§1.3 + 下表），命中即 `REDLINE` + 安全替代。

| 红线 | 禁止动作 | 拦截判据（实现要点） | 安全替代 |
|---|---|---|---|
| R1 | 刷引导链分区（`bootloader`/`xbl`/`sbl*`/`tz`/`hyp`/`keymaster`/`devcfg`/`abl`/`vbmeta`） | `partition` ∈ `forbidden_partitions` 且未解锁 | 只刷 `allowed_partitions`；解锁需 `allow_bootloader_flash=true`；**L4 需硬开关+物理授权** |
| R2 | 改活动槽 / 裸 `adb reboot`/`fastboot reboot` | 动作含 `set_active` 未解锁；或裸 reboot（无 target） | 显式 `reboot recovery`/`system`（`allow_set_active` 默认 false） |
| R3 | 写触发整机复位的驱动 sysfs 节点（如 `boot_adsp/ssr`） | 目标路径匹配已知「复位类」sysfs | 冷启动；不复位 |
| R4 | `unbind`/`bind` 驱动（`subsys-pil-tz` 等） | 动作含 unbind/bind + pil 节点 | 用已验证触发；不用 reprobe |
| R5 | `rmmod`/`insmod`/`finit_module`（含自制模块） | 动作含模块加载 | 用 stock CFI-valid 模块或 fd-hold / 内核路径 |
| R6 | 写只读 sysfs 状态节点（`subsysN/state`） | 目标含 `subsys*/state` | 用 restart_level + 启动触发；块设备**只能 open 持引用** |
| R7 | 把 `restart_level` 钉成 `NONE`/`0`/`disable` | 值 ∈ 该集合 | 只写 `RELATED` |
| R8 | 二次触发一次性节点（`/dev/ipa`） | 本次会话已触发 | 节点是**单次**触发；固件须提前就位 |
| R9 | 阻塞式 `disconnect` | 动作=阻塞 `disconnect` | 用 `-async`；状态从 `status.json` 对账 |
| R10 | kill 被监管重拉的进程 | 动作=kill 且无同脚本行 start | 走应用命令停止；换二进制须同脚本行 `kill -9`+`nohup` |
| R11 | remount `/system`/`/vendor` 为 rw；改只读分区 | 动作含 remount/写只读分区 | 放 ramdisk 或 persist；只读分区不改 |
| R12 | 删/改 `/data/adb/magisk*` | 动作含 delete/mv + magisk 路径 | `magisk --ensure` 自愈；验证用「改名而非删除」 |
| R13 | 设备崩溃后**原地重试** | 已见健康计数（crash_count）变化 | 重启 + 停下取证；不重试 |
| R14 | 未显式授权的写操作（QMI SET 类） | `authorize=false` | SET 必须显式授权；默认只 GET |
| R15 | 硬编码动态句柄（端口/接口名/mux id） | 端口来自字面量而非扫描 | 每阶段重扫；接口按 `rmnet_*`/`wlan*` 扫描 |
| R16 | `dmesg -c`（销毁证据） | 参数含 `-c` | `dmesg > 文件` 后 pull |
| R17 | 覆盖已有镜像/文件 | 目标已存在 | 新名字，出包前确认未占用 |
| R18 | 同一资源两个写者（WiFi/数据面） | 已有控制者 | 同一时刻只有一个写者 |
| R19 | 直写 `/dev/block/by-name/*` | 目标为块设备 | 走 `fastboot flash` 或文件系统接口 |
| R20 | `rm -rf /`（及 `/`、`/system` 等） | 危险删除模式 | 只允许白名单路径下删除 |
| R21 | 未经确认的 `pm clear` | `pm clear` 且无确认 | 需确认令牌（`confirm_pm_clear=true`） |
| R22 | 写 NV/加密镜像前不备份 | 敏感区写且无备份步骤 | 先备份、写后验证读回；L3/L4 强制（`BACKUP_REQUIRED`） |
| R23 | 9008/EDL 侧写 GPT/底层分区/erase 引导分区（`edl_partition_write`/`edl_erase_partition`/`edl_upload_firehose`） | 目标在 9008 域且为写操作 | **默认禁止（L4）**；需硬开关+物理授权+整闪存备份 |

> **解锁**：红线可带「授权解锁」标记，但解锁必须是**显式、由用户做出**的决定（配置开关或确认令牌），
> 且解锁后仍保留「健康计数变化即停」条件。未解锁的红线 = 硬拦。

### 闸三：安全闸（按 L0–L4 分级审批）

**分级原则**：安全闸不再只做「默认 dry-run + 单一确认令牌」，而是按 §1.3.1 的 **L0–L4 分级**执行。
`level` 由工具注册时声明（§1.4），本次调用的实际级别由「工具声明级别 + 目标分区/动作」决定。

| 级别 | 安全闸要求 | 不满足时返回 |
|---|---|---|
| **L0** 只读 | **直通**（无令牌、无 dry-run） | — |
| **L1** 可逆写 | **直通**，但**要求前置状态快照**（§5.1）+ 敏感分区（`boot`/`system`/`recovery`）**带前置备份** | `STATE_UNKNOWN` / `BACKUP_REQUIRED` |
| **L2** 显式令牌 | **dry-run plan 回显 + 确认令牌**（`confirm_token_ttl_ms` 内一次性，TTL≤60 s）；`confirm=False` 时**零执行**返回 `{"executed":false,"confirm_required":true,"would_run":...}` | `CONFIRMATION_REQUIRED` / `NOT_AUTHORIZED` |
| **L3** 二次审批+备份 | **二次人工确认 + 整分区备份 + 前置状态快照**；默认关 | `LEVEL_UPGRADE_REQUIRED` / `BACKUP_REQUIRED` |
| **L4** 硬开关 | **进程内硬开关（`security.l4_hard_switch`）+ 物理授权文件（`edl.auth_file`）**；默认禁止、默认不注册 | `NOT_AUTHORIZED` / `LEVEL_UPGRADE_REQUIRED` |

**硬性规则**：

- **默认 dry-run**（`write.default_dry_run=true`，不可关）：L2+ 写操作只返回**计划（plan）**——
  构造出的脚本、命令、目标路径、将改写的键值、预计影响、命中的红线清单，**不下发**；
  需用户显式确认（令牌/二次确认）后才执行。
- **令牌一次性**：一次确认只对当前这一次调用生效，**不累积授权**。
- **L3/L4 不可被 dry-run 绕过**：dry-run 只回显计划，**绝不**因「已 dry-run」就降级审批——
  L3 仍需二次确认 + 备份，L4 仍需硬开关 + 物理授权文件；`dry_run=false` 不豁免任何审批。
- dry-run 输出必须可审计（含闸一状态快照摘要 + 闸二命中/放行记录 + 审批级）。
- `shell_run` 例外说明：执行已落盘的只读/验证脚本属读/验；但脚本内容含写操作时，
  调用方必须先以同一内容过闸一/闸二/闸三（**闸二按脚本语义而非文件名判断**）。

---

## 9. 核心能力四：状态判别（判不出就拒，不许猜）

1. **单一入口**：状态只经 `device_status`（§5.1）获取；**禁止**工具内部各自零散 `getprop`/`cat`
   判断域（每次都可能是「上一次的模式」，F17/F25）。
2. **判不出就拒**：
   - `mode==unknown` → 任何写操作返回 `STATE_UNKNOWN`；**不**默认按 recovery 或系统处理。
   - `slotTrusted==false` → 涉及槽位的写操作拒（§5.3）。
   - 设备侧能力（root/dmesg/subsys）读不到 → 按 `NO_ROOT`/`UNSUPPORTED` 拒，不猜。
3. **每次写操作前必跑快照**：写工具开头强制 `device_status`（`refresh=true` 或未过期）。
   快照过期（> `refresh_stale_ms=3000`）视为未知 → 拒。
4. **状态变了就按「状态变了」处理**：抛 `STATE_CHANGED`，**不当命令失败/ modem 故障**；重新判别后再继续。
5. **交叉验证优先于字段**：`mode`↔`slot`、`mounted`↔`writable`、`id`↔magisk 探针 必须两两交叉；
   单字段结论不得作为写依据（§5.2 陷阱 2、§5.5 影子写入）。
6. **sideload 状态可探测（unverified）**：`state.probe.sideload` ∈ {`unknown`,`ready`}（实现时探测），
   本项目未实测，标注 **unverified**（§12 泛化规则）；未进入 sideload 状态时 `recovery_sideload` 拒
   （`WRONG_MODE`）。

---

## 10. 通用规则与拒绝用例（§2/§3 的 32 签名 + 23 红线 → 通用化归类）

> 规则库 §2 的 32 条失败签名、§3 的 22 条红线**不做设备专属实现**，而是**通用化归类**：
> 能抽象为通用规则的，落地为「工具应当拒绝 + 指名真因」的**拒绝用例**（`tests/rejection/`）；
> 设备/蜂窝专属的（如「本 recovery 无 /sbin」）只作**配置默认值或故障排查示例**（附录 A），
> 不写进产品逻辑。（R23 为本次新增：9008/EDL 写底层分区，§8 闸二。）

### 10.1 通用规则（portable）→ 拒绝用例

| 通用规则 | 来源签名/红线 | 拒绝用例（应拒 + 真因） | 断言 |
|---|---|---|---|
| G1 主机 shell 会吃掉 `$`/管道/引号 → **脚本落盘执行** | F1 | `shell_run` **拒**接收内联命令字符串（只接受 `remotePath`）；主机侧用**参数数组** | `INVALID_ARG` +「远端命令必须落盘为脚本后执行；禁止内联含 $/管道/重定向」 |
| G2 **不假设工具存在**（`ip`/`ping`/`route`/`/sbin`） | F2/F3 | 缺 `ip`→回落 `ifconfig`+`/proc/net/*`；缺 `ping`→回落 `toybox ping`；缺 `route`→读 `/proc/net/route`；全缺 → 拒 | `TOOL_MISSING` +「本域无 <tool>，改用 <替代>；不可 exec 任何 /sbin/*」 |
| G3 协议/套接字类型必须验证，不凭假设 | F4 | 用 `nc -U` 前先验 socket 类型（SOCK_SEQPACKET vs STREAM），不符 → 拒 | `UNSUPPORTED` +「nc -U 是 SOCK_STREAM，无法驱动 SEQPACKET」 |
| G4 `adb shell` ~220 s 硬上限 → 后台 + 轮询 | F5 | 前台 `timeoutMs > shell_hard_cap_ms` → 拒；改 `shell_bg_start`+轮询 | `SHELL_TIMEOUT` +「单次 adb shell 约 220s 上限；改后台 + 文件轮询」 |
| G5 易失路径重建 + 工具存在性自检 | F6 | 工具开头自检（`which`/`ls`）；`/data/local/tmp` 先 `mkdir -p`；缺失 → 重新 push | `TOOL_MISSING` +「/tmp 是 tmpfs、reboot 即空；先建目录再 push」 |
| G6 进程存活判定用锁/句柄，不用 socket 存在性 | F7 | daemon 存活用 flock/pid 文件；socket 存在不代表活 | `STATE_CHANGED` +「以 flock 判活；socket 存在不代表进程活着」 |
| G7 受监管进程「同脚本行 kill+start」，停止走应用命令 | F8/R10 | 换二进制必须同脚本行 `kill -9`+`nohup`；**禁**「仅 kill」 | `REDLINE` +「进程被 ~1s 重拉；停止走应用命令，换二进制须同脚本行」 |
| G8 动态句柄（端口/接口/mux）每阶段重扫，**禁止硬编码** | F9/R15 | 参数出现字面量端口/mux id → 拒；每阶段前扫描 | `INVALID_ARG`/`PORT_DRIFT` +「句柄每 boot 漂移，必须重扫，禁止硬编码」 |
| G9 私有 ioctl 需专用解码器，不依赖通用 strace | F10 | 工具**拒**「用 strace 解私有 ioctl」；用自写 ptrace dumper | `TOOL_MISSING` +「通用 strace 不解私有 ioctl；需专用解码」 |
| G10 **计数器不是证据，必须发真实流量 + 路由绑被测接口** | F12 | `net_verify` 无真实 ICMP 不得判「可用」；辅助网卡计数不作判据 | `BUSINESS_FAILURE` +「计数器不是证据；必须发真实流量并把路由绑到被测接口」 |
| G11 toybox grep 默认 ERE → 一律 `-E` | F13 | 检测 BRE 的 `\|` 模式 → 拒并给 `-E` 改写 | `SCRIPT_SYNTAX` +「toybox grep 默认 ERE，`\|` 被当字面量；一律用 -E」 |
| G12 CLI 参数必须显式、严格格式 | F14/F23 | 无参调用、缺 `0x` 前缀、hex 含空格 → 拒 | `INVALID_ARG` +「参数需 0x 前缀、hex 连写、必须显式传参」 |
| G13 脚本 push 前 CRLF→LF | F16 | `stage`/`push` 拒未转换 CRLF；转换后校验无 `\r` | `SCRIPT_SYNTAX` +「Windows CRLF 会让 sh 把 \r 当内容；已转 LF」 |
| G14 reboot 必须显式目标，禁裸 reboot | F17/R2 | `fastboot_reboot` 无 `target` → 拒；`target∈{recovery,system,bootloader}` | `REDLINE` +「fastboot reboot 进的是系统；必须显式 reboot recovery/system」 |
| G15 root 判定用 `su -c`，不用 `su 0 id` | F18 | root 判定**拒**用 `su 0 id`；只认 `su -c`/`magisk su`/`id` | `NO_ROOT`（若仅靠 `su 0 id`）+「su 0 id 有 PATH 怪癖，用 su -c」 |
| G16 写 `/data` 先 `is_mount_point` | F19 | `is_mount_point("/data")==false` → 拒 | `DATA_NOT_MOUNTED` +「/data 未挂载，ramdisk 空目录会接受一切写入（影子）；先挂载」 |
| G17 设备自动离开 → 按状态变了处理 | F25/U10 | 取证单条 shell 一次完成；离开 → `STATE_CHANGED` | `STATE_CHANGED` +「设备已离开当前模式（自动引导）；重判别，勿当命令失败」 |
| G18 进程按 cmdline 匹配，不按名字 | F26 | 进程定位用 `/proc/<pid>/cmdline`；socket 归属用 inode+fd 反查 | `STATE_CHANGED` +「按 cmdline 匹配；进程名 grep 会漏」 |
| G19 **不销毁证据**（`dmesg -c` 禁） | F29/R16 | 含 `-c` 的 dmesg → 拒 | `REDLINE` +「dmesg -c 会销毁证据；改 snapshot+pull」 |
| G20 校验断言不得恒真 | F30 | AVB 页脚偏移 `+12/+20/+28` + 额外断言 magic/结束位置/大小；拒 `+8/+16/+24` | `BOOT_IMAGE_INVALID` +「旧偏移在 img_size=0 时断言恒真」 |
| G21 崩溃后不原地重试 | F21/R13 | 健康计数（crash_count）变化 → 拒重试，抛崩溃码 | `CRASH_COUNT_CHANGED` +「crash_count N -> M 说明子系统已重启；不重试、请重启」 |
| G22 单次触发节点不得二次触发 | R8 | 本次会话已触发过 → 拒 | `REDLINE` +「状态机只消费第一次请求；固件须提前就位」 |

### 10.2 设备/蜂窝专属（→ 附录 A，只作配置默认值或故障排查示例）

| 来源 | 内容 | 处理 |
|---|---|---|
| F11 | `IFLA_RMNET_FLAGS` 位（只开 bit0，开 bit1 下行全丢） | 附录 A 故障排查示例；通用 MCP 不实现 rmnet 属性 |
| F15 | `qmi_ind` 冒号形式静默丢 payload | 附录 A（QMI 工具专属） |
| F20 | `restart_level=SYSTEM` 整机复位 | 附录 A（驱动级限制示例） |
| F22 | QMI TLV 无 pad、2 字节 LE、严格消费 | 附录 A（协议解析示例；通用校验规则见 G12） |
| F24 | 写 `boot_adsp/ssr` = 整机重启 | 附录 A（对应通用 G？/R3 的驱动例子） |
| F27 | PIL 不认 `firmware_class.path`，需 `/etc/firmware` | 附录 A 故障排查示例 |
| F28 | `WDS 0x26` 打死 QMI 栈 | 附录 A（QMI 红线示例） |
| F31/F32 | 模块加载不可靠/`module_init` 直调崩溃 | 附录 A（模块示例） |

---

## 11. 验证标准 → 集成测试断言（§4 的 6 组 → 通用化）

> 目录 §4 的 6 组验证标准转成**集成测试断言**（`tests/integration/`）。通用规则（真实流量、计数不当证据、
> 显式 reboot、校验不得恒真、先验证后刷）**必须**落地；蜂窝专属（免重启开关、PS attach 门控）只作附录 A。

### 11.1 真实连通性（§4.1，通用，**强制**）

| # | 断言 | 判据 |
|---|---|---|
| A1.1 | 让被测接口唯一 | 降其它接口（`ifconfig wlan0 down`）→ 被测成为**唯一**默认路由 |
| A1.2 | 打通 ICMP 前置 | `ping_group_range` 非空（临时写宽，用完**逐字节还原**） |
| A1.3 | 发**真实应用流量** | `toybox ping -c 5 <target>` → `5/5`、`0% loss` |
| A1.4 | 只信业务接口计数 | 被测接口 `rx_packets`/`rx_bytes` 增长 **且** `tx_dropped==0` |
| A1.5 | 网关不回 ICMP 不算失败 | ping 网关 0/2 仍允许（`gatewayNoIcmp==true` 不判失败） |
| A1.6 | 反面基线 | 只有 tx 增长、`rx_*` 恒 0、`tx_dropped` 恒高 → 判**不可用** |
| A1.7 | 计数不当证据（强制） | 未发真实流量就下「可用」结论 → 断言**失败**（`net.counter_is_evidence=false` 不可改） |

### 11.2 路由优先级（§4.2，通用化）

| # | 断言 |
|---|---|
| A2.1 | 两条默认路由并存时 metric：WiFi `0`，蜂窝 `30000`（`net.metric.*` 配置） |
| A2.2 | 双接口在线时流量走低 metric 接口 |
| A2.3 | 低 metric 接口 down 后高 metric 接口成为唯一默认，流量仍通（兜底） |
| A2.4 | 接口 up 后**地址保留但路由不自动恢复**；需显式重加（或等 supplicant 自行恢复） |

### 11.3 免重启开关（§4.3）——**蜂窝专属，附录 A**，通用 MCP **不**实现断言

通用 MCP 的 `net` 不承诺「免重启」；若客户端需要，作为附录 A 证据提供，不进入产品验收。

### 11.4 镜像有效（刷机前，§4.4，通用**先验证后刷**）

| # | 断言 | 期望 |
|---|---|---|
| A4.1 | 文件大小 | 等于目标分区大小（从 `device_partitions` 探测，**不硬编码**） |
| A4.2 | 末尾 64 字节起始 4 字节 | `AVBf` |
| A4.3 | 头部 magic | `ANDROID!` |
| A4.4 | AVB 页脚字段（偏移 **+12/+20/+28**，大端 u64） | `image_size == vbmeta_offset`；`vbmeta_offset + vbmeta_size <= footer`；`data[..+4]==b"AVB0"` |
| A4.5 | 打包顺序 | Magisk 补丁在铺 AVB footer **之前** |
| A4.6 | 刷坏了怎么知道 | 开机失败后 bootloader 落 **fastboot**（可刷回）；fastboot 也不响应才是真麻烦 |
| A4.7 | 打包器拒绝面 | 拒绝 LZ4/非 stock ramdisk（说明 stock boot 需 AVB footer + gzip newc） |

### 11.5 新代码真进镜像（§4.5，通用化）

| # | 断言 |
|---|---|
| A5.1 | 二进制是否换掉：设备端 `sha256sum` 与本地一致后再跑 |
| A5.2 | 修复是否生效：`strings -a` 确认旧失败串**零命中**、新串存在 |
| A5.3 | 配置是否进镜像：解包断言关键配置行（`auto_dial`/`reprobe`/`helpers`） |
| A5.4 | 能力是否真启用：行为断言（非「看起来启用」）+ 反向证据 |

### 11.6 数据域已附着（§4.6）——**蜂窝专属，附录 A**，通用 MCP 不实现

「PS attach 门控（NAS 0x24 TLV 0x01 byte2==1 且 NAS 0x4d TLV 0x19 Domain∈{PS,CS_PS}；TLV 0x14 不门控）」
是蜂窝专属判据，**不写进通用产品逻辑**；仅在附录 A 完整记录供参考（不可移植）。

### 11.7 9008/EDL（§4.4 扩展，通用**只读 + 分级审批**；真机用例同样「检测到设备才运行，否则 skip」）

> 9008 用例只在**真机进入 9008** 时运行（`conftest.py` 探测 USB 枚举 `Qualcomm HS-USB QDLoader 9008`）；
> 未检测到 → `pytest.skip`，**不是失败**。L4 写用例需显式 `--edl-write` 标记 + 硬开关，否则跳过。

| # | 断言 | 判据 |
|---|---|---|
| A7.1 | 9008 探测 | `adb reboot edl`（或厂商组合键）进入后 `edl_detect` → `present=true` |
| A7.2 | 芯片信息 | `edl_chipinfo` → `chipId`/`swVersion` 非空（**只读，L0**） |
| A7.3 | 分区枚举 | `edl_partition_list` → 列出 GPT/XBL/ABL/tz/hyp（非空），**只读，L0** |
| A7.4 | L4 默认拒 | 未开硬开关：`edl_partition_write`/`edl_erase_partition`/`edl_upload_firehose` → `NOT_AUTHORIZED`/`LEVEL_UPGRADE_REQUIRED`（**零执行**） |
| A7.5 | 备份先行 | 未整闪存备份时 L3/L4 写 → `BACKUP_REQUIRED` |
| A7.6 | 整闪存备份 | `edl_backup_full` → 产物非空、写后 `sha256` 校验一致（L3 前置） |

---

## 12. 未解问题（通用 MCP 范围内，照实标 unknown；「未验证」按下方泛化规则处理，不用于永久排除标准能力）

> **实现红线**：以下通用项**照实标 `unknown`**；任何工具/默认值/判据都**不得**基于它们给确定性结论。
> **蜂窝专属未解项**（modem QMI 端口、PS attach 门控、IPA ioctl 等）**不适用**通用 MCP，**不写进产品逻辑**，
> 只放「附录 A：本项目历史证据（不可移植）」。
>
> **「未验证」语义（泛化规则）**：`unverified` 只用于**禁止「声称已验证」**和**禁止「未经审批就执行
> 危险动作」**，**不用于永久排除标准且文档完备的操作**；后者**实现后标注 `unverified`** 即可。
> `unverified` **不是**「禁止实现」，而是「已实现、本项目未实测、标准能力、首次使用请自行确认」。

| # | 问题 | 已知两侧证据 | 状态 | 服务器必须怎么处理 |
|---|---|---|---|---|
| U1 | **sideload 模式**：本项目**未实测**（无检测命令），但属**标准 AOSP 命令、文档完备** | 全库检索无记录（无本项目实测） | **unverified（非禁止）** | 按 §12 泛化规则**不排除**：Phase 1 实现 `recovery_sideload` 并标 **unverified**；仅 `mode==recovery` 且设备进入 sideload 状态时允许（否则 `WRONG_MODE`）；首次使用需自行确认包与设备 |
| U2 | 设备**自动离开**当前模式（自动引导） | 实测 ~63 s 自动 reboot、以及「3 h 只有 adb 轮询」后自动走；触发条件未定位 | **未解，需真机** | 不得声称已定位；`STATE_CHANGED` 文案只描述「设备自己离开了」，给取证建议（单条 shell） |
| U3 | 非 root 系统侧 `dmesg`/pstore 不可读 | `ro.build.type=user`、`adb root` 被拒、`dmesg`/`/sys/fs/pstore`/`/proc/last_kmsg` 全 denied | **能力缺失，不是故障** | 非 root 域**不尝试**读 dmesg/pstore；文案说明能力缺失并指向 root 域取证 |
| U4 | `restart_level` 是否能钉成 NONE | 5 次写 sysfs 不报错但读回始终 `SYSTEM` | **未解（驱动级拒绝）** | 不承诺可 pin NONE；只支持 `RELATED`，并承认「整机重启风险不可消除」 |
| U5 | 主机/设备侧 `fastboot oem` 子命令面 | 因厂商而异，无通用证据 | **unknown** | **默认全禁**（`forbidden_fastboot_sub`）；要开启需用户显式配置并自担风险 |
| U6 | 引导链刷写对普通用户的风险面 | 无实测、后果不可逆（变砖） | **未解且高风险** | 默认禁（`allow_bootloader_flash=false`）；解锁需**用户显式开关** + 确认令牌 + 备份 |
| U7 | 9008/EDL 事实来源权威性 | 无 AOSP 官方文档；仅行业通行认知（CSDN 等，标注 AI 创作） | **非官方，采信需谨慎** | 规格中已标注「行业通行认知，非 AOSP 官方文档」（§1.5/§5.2）；不把单一来源当权威；实现**不依赖**未验证的厂商细节（firehose 文件名、免授权引导等仅作提示） |
| U8 | **recovery 域截图**（`recovery_screenshot`）：recovery 无 `screencap`/fbdev，画面来自 DRM/KMS（高通 `msm_drm`/DPU，`/dev/dri/card0`）；读回 scanout 帧**无标准 API，但 legacy `GETFB`(0xAD) 路径已真机验证可行**（`GETFB2`(0xCE) 在 msm/DPU 返回 `EINVAL`） | 真机只读探测（<serial_A>，recovery）：`screencap`/`screenshot`/`fbcat`/`minui` 均不存在；`/dev/fb0`、`/dev/graphics/*` 不存在；`/sys/class/drm` 仅 card0/`card0-DSI-1`(connected)/`sde-crtc-0/1`/`renderD128`（**无 `card0-plane*`**）；`/sys/kernel/debug` 不存在 | **已真机验证读回成功（<serial_A> 与 <serial_B> 双机）；建议保持 `unverified`（§12）以便其它设备复验** | Phase 1 注册返回 `NOT_IMPLEMENTED`；Phase 2 探针路径**已证可行**：plane 63→crtc 132→fb_id 59→`GETFB`→`PRIME_HANDLE_TO_FD`→`mmap`，1080×2400×4=10,444,800 B，内存序 `RGBX8888`=R,G,B,X（`probe.frame_layout=rgbx`，旧 BGRX 假设会把蓝/红图标读成橙/蓝——见 §R5 修订）/`pitch=4352`，拉回 `probes/color_mix4.png`、`color_15ultra.png` 目视确认为 **Skyward TWRP 界面且颜色与真机一致**；**每次截图须重枚举 fb_id + 有限重试**（TWRP 持续重提交）；`/dev/dri/card0` 的 `read()` 阻塞，唯一读回=mmap PRIME fd；需 `CAP_SYS_ADMIN`（recovery `su` 具备）；读不回**必须** `UNSUPPORTED`（**绝不**返回全黑/空白图冒充成功）；**新通道（skyward_capture）**：Skyward 系 recovery 的 `recovery` 二进制**内置** `capture` 子命令（`recovery capture [--count N] [--interval MS] [--card PATH] <OUT>`，输出 raw RGBA `cap-000.rgba` 起递增、无文件头/无行 padding），已真机验证（`<serial_A>` 1080×2400、10368000 B，stdout 自报 `cap-000.rgba 1080x2400 in 48 ms`，见 `probes/skyward_capture_findings.md`）；`recovery.capture.mode` 配置驱动：`auto`（先探测 `--help` 的 exit 0 + stdout 含 `cap-`，可用则走该通道、否则回退 DRM 探针）/`skyward_capture`（强制，不可用→`TOOL_MISSING`）/`drm_probe`（强制探针）；尺寸**从 stdout 解析**，绝不硬编码；帧落 `/tmp`（recovery 态 `/sdcard` 未挂载不可写）；**argv[0] 加固**：检测/执行一律经 `/tmp` 软链（软链基名不落 `{recovery, 7za, avbctl, resetprop, unzip, zstd}`，命中→`INVALID_ARG`；`recovery` 进服务分支弄黑界面、其余 5 个进安装脚本分支，均绕过 clap）；capture 输出目录为**位置参数**形态（`<OUT>`，MIX4 `skyward 0.6.1` 实测；对端 Rust 源码确认 `out` 为位置参数，无 `--out`/flag 形态）；替代：TWRP GUI 手动截图、`logs_screenshot`（system 域） |

> **§R5 修订（帧通道内存序，`frame_layout`）**：recovery 帧缓冲在设备内存中按 **R,G,B,X** 存储
> （Qualcomm msm_drm/DPU scanout），旧假设按 B,G,R,X（XRGB8888 惯例）读会导致 **R↔B 对调**
> （蓝/红图标读成橙/蓝）。legacy `GETFB`/内置 capture 均**不报 fourcc**，只能按目视证据确定内存序；
> 故 `probe.frame_layout`（默认 `rgbx`=R,G,B,X，`bgrx`=B,G,R,X 为可切换备选）决定两通道共同的
> 像素通道序，**已在 `<serial_A>`（MIX4）与 `<serial_B>`（15 Ultra）双 recovery 真机目视验证**
> （WLAN 蓝、清除数据红、安装绿、恢复紫，与真机一致）；若在其它设备发现色彩对调（蓝↔橙、红↔蓝），
> 改配置键即可，勿改代码。skyward_capture 通道沿用同一 `probe.frame_layout`（内存序 R,G,B,A、A=FF，
> 与探针通道 `rgbx` 布局一致，丢弃第 4 字节=alpha 得正确 RGB）。

> 蜂窝专属未解项（modem QMI 端口漂移、PS attach 根因、IPA ioctl 子命令、`mux_id` 取值、
> `IFLA_RMNET_FLAGS` 实测配对、recovery 自动离开触发、`WDS 0x00af` 结果、`qrtr_lookup 0xffe4` 语义、
> QMI inter-TLV pad、`STATUS_CELLULAR.md` 编码）→ **全部**在附录 A，标注为**不可移植的项目事实**。

---

## 13. 目录结构（架构）

```text
android-debug-mcp/
├── pyproject.toml              # 依赖、版本、入口 android-debug-mcp = android_debug_mcp.server:main
├── README.md                   # ★ 安装与快速上手（交付物 1）
├── requirements.txt
├── LICENSE
├── docs/
│   └── SPEC.md                 # 本文件
├── resources/
│   ├── redlines.toml          # ★ 闸二红线表（§1.3 + §8 R1–R23，结构化）
│   ├── tool_matrix.toml       # ★ 能力矩阵（§2.11，域 → 工具存在性）
│   ├── device_example.toml    # ★ 示例配置（设备名/serial/接口/路径——仅作示例，逻辑不得硬编码）
│   └── scripts/
│       ├── state_probe.sh     # ★ 状态快照脚本（§5.1，设备侧落盘执行）
│       ├── bg_job.sh          #   后台作业（setsid/nohup + 文件轮询）
│       ├── process_ctl.sh     #   同脚本行 kill+start（G7/R10）；flock 判活（G6）
│       └── verify_avb.py      #   §11.4 AVB 页脚校验（+12/+20/+28）
├── mcp_examples/                # ★ 交付物 5：各客户端 mcp.json 样例
│   ├── claude_desktop.json
│   ├── cursor.json
│   ├── mimo.json
│   └── vscode.json
├── src/android_debug_mcp/
│   ├── __init__.py
│   ├── data/                  # ★ wheel 自包含规范资源（package-data；pip install . / 装 wheel 后仍可读）
│   │   ├── defaults.toml      #   策略默认值集中处（§4 全部键；get_policy/set_policy 可改）
│   │   └── probes/
│   │       ├── drmscreen64    #   静态 arm64 ELF 探针（recovery 域 DRM 取帧）
│   │       └── drmscreen.c    #   探针源码
│   ├── server.py              # ★ MCP 入口、stdio 传输、工具注册、参数校验
│   ├── config.py              # ★ 路径/超时/重试预算/策略（读 data/defaults.toml，禁字面量）
│   ├── errors.py              # ★ 错误码表（§3）与结构化异常（§7.1）
│   ├── exec.py                # ★ 执行层：脚本落盘执行、超时、后台作业、取消（只写一次）
│   ├── transport.py           # ★ 设备发现、重连、退避+抖动、超限抛出（只写一次）
│   ├── state.py               # ★ 状态判别（§5/§9，判不出就拒）
│   ├── policy.py              # ★ 白名单、红线（闸二）、dry-run、确认令牌（闸三）
│   └── tools/                 # ★ 只负责「组合」，不重复实现重连/超时/拒绝/错误
│       ├── __init__.py
│       ├── device.py          #   device_status / props / partitions / mounts / serial_check
│       ├── shell.py           #   shell_run / bg_start / bg_wait / bg_logs / interrupt
│       ├── files.py           #   files_push / pull / ls / stat / checksum
│       ├── logs.py            #   logs_dmesg / logcat / bugreport / screenshot / screenrecord
│       ├── apps.py            #   apps_install / uninstall / pm / am / permissions
│       ├── net.py             #   net_interfaces / routes / dns / verify / capture_*
│       ├── power.py           #   power_battery / thermal / sample
│       ├── fastboot.py        #   fastboot_devices / getvar / flash / reboot / set_active
│       ├── edl.py             #   edl_detect / chipinfo / partition_list / upload_firehose / partition_write / erase_partition / backup_full（§2.9）
│       └── probe.py           #   probe_push / collect / status
├── build/                     # Nuitka / PyInstaller 配置与产物
│   ├── nuitka.spec
│   └── platform_artifacts/    #   Windows x64 / macOS arm64+x64 / Linux x86_64+aarch64
└── tests/
    ├── unit/
    │   ├── test_policy.py     # ★ 红线/白名单/确认令牌 单测（交付物 3）
    │   ├── test_parser.py     # ★ 解析器单测（mountinfo/proc/AVB/props/端口扫描）
    │   └── test_errors.py     #   错误码枚举与结构化异常字段完整性
    └── integration/            # ★ 真机：检测到设备才运行，否则 **skip 而不是失败**
        ├── test_state.py      #   §5 状态矩阵
        ├── test_net_verify.py #   §11.1 真实连通性
        ├── test_reject.py     #   §10.1 拒绝用例
        ├── test_edl.py        #   §11.7 9008/EDL（无 9008 设备 → skip）
        └── conftest.py        #   设备探测 fixture（无设备 → pytest.skip）
```

**分层要点（强制）**：
- `exec.py` **以下**是「怎么安全地跑一条命令」（脚本落盘、超时、后台、取消、参数数组、CRLF 归一）。
- `transport.py` 是「怎么保持连接」（发现、重连、退避+抖动、预算、超限抛结构化异常）。
- `policy.py` 是「允不允许」（闸二红线 + 闸三 dry-run/确认令牌）。
- `state.py` 是「现在是什么状态」（判不出就拒）。
- `tools/` **只负责组合**以上四项：重连、超时、拒绝、错误处理**只写一次**，不在工具里重复。

---

## 14. 工程约束落地（正文级）

1. **绝不把用户输入拼进 shell 字符串**：
   - **设备侧**命令一律写成脚本文件推送后执行（`stage`→`push`→`run`），`shell_run` 只接受 `remotePath`。
   - **主机侧**命令用**参数数组**调用（如 `["adb", "-s", serial, "shell", ...]`），不经 shell 解析。
   - 原因：Windows/PowerShell 会吃掉 `$`、`$(...)`、`2>/dev/null`、管道与嵌套引号（F1）。
2. **业务层刻意不自动重试**：只有传输层重试且有上限（§6/§7）；超限抛结构化异常（带
   `attempts`/`elapsed_ms`/`last_error`/`evidence`/`hint`）。业务失败直接抛。
3. **连通性验证不允许用计数器当证据**：必须发**真实流量**并把**路由绑到被测接口**（F12、§11.1）；
   `net.counter_is_evidence=false` **不可改**。
4. **拒绝先于执行**：红线（闸二）在命令**下发前**拦截，不执行完再解释。
5. **状态先于写**：任何写操作前必跑状态快照；判不出就拒（§9）。
6. **重连后必重判别状态**（§6.3）：`transport.reconnect_state_reprobe=true` 不可关。

---

## 15. 交付物（README / 工具参考 / 错误码表 / 策略配置说明 / 故障排查 / mcp.json 样例）

| # | 交付物 | 位置 | 必含内容 |
|---|---|---|---|
| 1 | **README（安装与快速上手）** | `README.md` | PyPI 安装（`pip install android-debug-mcp` / `uvx android-debug-mcp`）、各平台单文件下载与运行、首次 `adb`/`fastboot` 配置、5 分钟上手、安全模型概览（默认禁什么、怎么显式解锁） |
| 2 | **工具参考** | 本规格 §2 | 逐工具：用途/参数与取值范围/返回结构/可能错误码/前置条件/是否 dry-run（**已是本文件 §2**） |
| 3 | **错误码表** | 本规格 §3 | 统一错误返回格式（§1.4）+ 全码枚举 + 调用方应对（**已是本文件 §3**） |
| 4 | **策略配置说明** | `docs/CONFIG.md`（指向 §4） | 全部键、默认值、可改/不可改、覆盖方式（`defaults.toml` / 环境变量 / 客户端参数） |
| 5 | **故障排查** | `docs/TROUBLESHOOTING.md` | 按 `code` 索引（含 `TOOL_MISSING` 的「搜过哪些路径」证据、`STATE_CHANGED`、`DATA_NOT_MOUNTED`、`SHELL_TIMEOUT`）+ 附录 A 示例 |
| 6 | **各客户端 `mcp.json` 样例** | `mcp_examples/*.json` | Claude Desktop / Cursor / MiMo / VS Code 四份 |

### 15.1 `mcp.json` 样例

**Claude Desktop**（`claude_desktop.json`，stdio）：
```json
{
  "mcpServers": {
    "android-debug": {
      "command": "uvx",
      "args": ["android-debug-mcp"]
    }
  }
}
```

**Cursor**（`cursor.json`）：
```json
{
  "mcpServers": {
    "android-debug": {
      "type": "stdio",
      "command": "uvx",
      "args": ["android-debug-mcp"],
      "env": { "ADM_CONFIG_PATH": "<REPO_ROOT>/config/defaults.toml" }
    }
  }
}
```

**MiMo**（`mimo.json`）：
```json
{
  "mcpServers": {
    "android-debug": {
      "command": "uvx",
      "args": ["android-debug-mcp"]
    }
  }
}
```

**VS Code**（`vscode.json`，`mcp` 设置节）：
```json
{
  "mcp": {
    "servers": {
      "android-debug": {
        "type": "stdio",
        "command": "uvx",
        "args": ["android-debug-mcp"]
      }
    }
  }
}
```

> 单文件构建版本把 `command`/`args` 换成绝对路径二进制，例如
> `"command": "C:\\tools\\android-debug-mcp.exe"`（Windows）、`/usr/local/bin/android-debug-mcp`（Linux）。

---

## 16. 错误信息指名真因（文案表）

错误文案不得只写「失败」。以下为实现**必须包含**的真因要素（`<…>` 为运行时填值）：

| 场景 | 必须写进 `message` 的真因 | `hint` 示例 |
|---|---|---|
| 主机缺工具 | 「主机上找不到 <fastboot/adb>」（F？） | 「把 <tool> 所在目录加入 PATH 或设置配置项 `fastboot_path`/`adb_path`」，`evidence.searched=[...]` |
| `/sbin` 缺失 | 「本域无 /sbin，不要 exec 任何 /sbin/*；数据面请改走 rtnetlink」 | 用 `ifconfig`+`/proc/net/*` |
| 无 `ip`/`ping`/`route` | 「本域无 <ip/ping/route> 二进制」 | 「ping 用 `toybox ping`；查路由读 `/proc/net/route`」 |
| 220 s 超时 | 「`adb shell` 单次上限约 220s，本调用将超 <n>ms」 | 「改后台（`shell_bg_start`）+ 文件轮询」 |
| 端口漂移 | 「端口每 boot 漂移（<svc> 上次=<p>，本次扫不到）」 | 「已按全扫重扫；勿硬编码」 |
| 影子写 | 「`/data` 未挂载，ramdisk 空目录会接受一切写入（影子目录）」 | 「先挂载/解密；写前必须 `is_mount_point("/data")`」 |
| crash 计数变化 | 「crash_count N -> M 说明子系统已重启」 | 「不重试、请重启（`fastboot_reboot recovery`）」 |
| 计数器误判 | 「计数器不是证据（辅助网卡 `tx_dropped` 恒高属正常）」 | 「必须发真实流量并把路由绑到被测接口」 |
| 红线分区 | 「红线 R1：默认禁刷引导链分区（<partition>）」 | 「只刷白名单分区；解锁需 `security.allow_bootloader_flash=true`；**L4 分区还需硬开关+物理授权**」 |
| 审批级不足（新） | 「审批级不足：本操作为 <L2/L3/L4>，需 <令牌/二次确认/硬开关>」 | 「按 §1.3.1 升级审批；L3/L4 不可经配置文件关闭」 |
| 需先备份（新） | 「写底层分区前需整分区备份（<partition>）」 | 「先 `edl_backup_full`/分区备份，再重试」 |
| 无 9008 设备（新） | 「未检测到 9008/EDL 设备（<searched>）」 | 「`adb reboot edl` 或厂商组合键进入；检查 USB `Qualcomm HS-USB QDLoader 9008`」 |
| 裸 reboot | 「红线 R2：裸 `fastboot reboot` 会进系统且可能切槽」 | 「用 `fastboot_reboot target=recovery`」 |
| `su 0 id` | 「`su 0 id` 有 PATH 怪癖，不代表无 root」 | 「用 `su -c id` / `magisk su -c id`」 |
| 状态变了 | 「设备已离开当前模式（自动引导）」 | 「重新判别状态（§6.3），勿当命令失败」 |
| 非 root | 「非 root 系统侧 `dmesg`/pstore 不可读（能力缺失，非故障）」 | 「切 root 域取证」 |
| sideload（`recovery_sideload`） | 「sideload 未在本项目真机验证（**unverified**），属标准 AOSP 命令；首次使用请自行确认包与设备」 | 「仅 `mode==recovery` 且设备进入 sideload 状态时允许；确认包与设备后再用」 |

---

## 附录 A：本项目历史证据（**不可移植**，仅供故障排查参考）

> **保留说明（用户明确指示）**：本附录是**一台具体设备**的特定调试历史记录，
> **正常安卓设备一般不会遇到类似问题**；**保留它是可以的**，仅作文档留档与故障排查参考，
> **不作为产品逻辑**。

> **明确声明**：以下全部是**某一台具体设备/项目**的实测事实（设备代号 `odin`/`SM8350`、serial `<serial_A>`、
> recovery-as-boot 无 recovery 分区、`boot_a`=系统+Magisk / `boot_b`=Skyward recovery、接口名 `rmnet_aera`/
> `rmnet_ipa0`/`wlan0`、`/sbin` 与 `/etc/firmware` 路径等）。**这些是项目事实，不是产品能力**：
> 通用 MCP **不得**把它们写进逻辑、不得作为默认行为、不得在文案里当通用结论。
> 它们只能出现在**配置示例**（`resources/device_example.toml`）与**故障排查条目**里，并明确标注来源。

### A.1 通用 MCP 不实现、但排障时会遇到的蜂窝专属项（证据，非能力）

| 项 | 历史事实（不可移植） |
|---|---|
| QMI 端口漂移 | 端口每次 modem 重启重分配（DMS 68/71/72、NAS 56/57、WDS 60/61/62、UIM 59/60、WDA 63、DPM 59、PDC 25/72/76/84、MCFG 17/18）；全扫 `qrtr_lookup 0 12`；`0xffe4` 是 MCFG 单服务查询，**不是**端口发现 |
| PS attach 门控（**唯一判据**） | `NAS 0x24` TLV 0x01 **byte2(PS Attach)==1** **且** `NAS 0x4d` TLV 0x19 **Domain ∈ {PS(2), CS_PS(3)}**；**TLV 0x14 不含 attach 位，不得门控**；系统金帧 `01 02 01 02 01 08`=PS ATTACHED，recovery 帧 `02 02 02 00 01 00`=PS DETACHED |
| QMI 回包解析 | 无 inter-TLV pad；TLV=`type(1)+len(2, LE)+value`；解析断言：类型严格升序 + 恰好消费完 n 字节 |
| IPA 单次触发 | `printf '1' > /dev/ipa` 是**唯一**已验证触发；IPA 状态机**只消费第一次**固件请求（`ignore multiple requests to load FW`）；固件必须**唯一一次**写前就位 `/etc/firmware` |
| PIL 固件路径 | PIL（`subsys-pil-tz`）**不认** `firmware_class.path`，走 sysfs fallback → ueventd → `/etc/firmware`；报 `Direct firmware load ... failed with error -2` |
| `/sbin` 缺失 | 该 recovery **没有 `/sbin`** 目录、toybox 也无 `ip` applet → `exec /sbin/busybox` 失败 → 改用原生 rtnetlink |
| `restart_level` | fresh boot 默认 `SYSTEM`（任何崩溃整机复位）；可写 `RELATED`；**无法** pin 成 NONE（5 次写读回仍 `SYSTEM`） |
| `/dev/ipa`/`subsys_modem` | `/dev/ipa` `chr 494,0`；`subsys8/state` 为 `0444` 只读；`/dev/subsys_modem` 写 `1`/`start`/`boot`/`modem` 全 `EINVAL`，**只能 open 持引用** |
| 免重启开关 | 重连门禁是 `/tmp/aera-cellular/modem-owner` 里的 `boot_id`（per-boot 所有权），**不是** `state==ONLINE`；早期按 `ONLINE` 拒绝导致「一次关后再开必须重启」 |
| 自动引导 | 实测 ~63 s、以及「3 h 只有 adb 轮询」后自动离开 recovery；触发条件**未定位**（U2） |

### A.2 附录 A 里**明确不可移植**的未解项（**不**进产品逻辑）

`modem` QMI/PS attach 根因（缺载波 MBN/PDC、CDMA 偏好）；`ipacm` 是否必需（两份证据相反，采信 A/B 实验「不需要」，但仅在本机）；
IPA ioctl 子命令 6/7 参数（本移植的猜测）；`IFLA_RMNET_MUX_ID` 取值（`0xbc000071` vs modem 侧 `MUX_ID=1`，trace 里 4/3/2 都出现）；
`0xbc000071/0xffffffff` 是否真修好下行（未证实）；`WDS 0x00af` 回包结果（未追）；
`STATUS_CELLULAR.md`（GBK 编码不一致且已过时，**不采信**）。

---

## 附录 B：参照实现与业界先例（选型依据，非产品逻辑）

> 本附录记录本次修订的**调研选型依据**（结论 1–7，含来源仓库 URL）。它是**设计依据**，
> **不是产品逻辑**——不写进实现；实现以 §1–§12 为准。仓库 URL 仅供溯源，不构成依赖。

### B.1 工具粒度——细粒度专用工具是绝对主流（结论 1）

- 细粒度：`iksnerd/adb-mcp`（81 工具）、`mobile-next/mobile-mcp`（38）、`JuanCF/scrcpy-mcp`（44）、
  `st412m/brickproof-adb`（18）、`charettep/scrcpy-mcp`（22）。
- 万能 shell 透传只作**辅助口**存在（`adb_shell`/`shell_command`/`shell_exec`/`run_code`），且几乎都加门禁：
  `Neem2004/android-mcp-server` 的 `adb_execute_shell` 只接受前缀 `getprop`/`dumpsys`/`pm list`，
  用 `execFile` 无中间 shell，禁链式 `&&`/`||`/`;`/`` ` ``，逻辑集中 `src/adb/security.ts`。
- **没有一家把万能透传当唯一入口** → 我方 `shell_run`「只接受已落盘 `remotePath`、不接收内联命令」与主流一致。

### B.2 防变砖确认模型最佳参照——brickproof-adb 六件套（结论 2）

`st412m/brickproof-adb`（MIT）六件套，**全部采纳**为安全基线：
1. 默认 **dry-run**（不带 `dry_run=false` 只返回「将做什么 + 每步回滚路径」）；
2. **设备读出的保护集**（不能缺的包如 launcher，在设备上读出并拒绝触碰，**无 override**，
   返回 `REFUSED: the list contains protected packages - …`）；
3. **网络守卫**（正对外提供服务的包不受理）；
4. **账户金丝雀**（批次间校验账户数防误清）；
5. **快照 + 一键回滚**（每次变更写快照，`adb_app action=restore` 一次整体回滚）；
6. **危险开关默认关**（`adb_shell`/`uninstall` 默认关，需 `brickproof-adb set allow_shell`，
   且**工具自身无法改这些开关**）。
- 它诚实承认「**ADB 不是沙箱**」。

### B.3 确认返回结构最佳参照——libertyrights/fastboot-mcp（结论 3）

- 显式 `confirm=True` + 统一 `_guard`；`confirm=False` 时**零执行**，返回
  `{"executed": false, "confirm_required": true, "would_run": "fastboot flash boot boot.img", "message": "…"}`。
- → 我方 L2 采用**同一结构**（§8 闸三：`confirm=False` 零执行 + `would_run` 回显）。

### B.4 9008/EDL 覆盖「极少但非零」（结论 4）——我方差异化点

- 唯一真做 9008 的是 `libertyrights/sahara-mcp`（Qualcomm Sahara 应急下载协议，pyusb；
  工具 `sahara_list_devices`/`sahara_handshake`/`sahara_chipinfo`/`sahara_upload`/`sahara_execute`/
  `sahara_reset`；**无 confirm/dry-run**，仅 README 写 "use at your own risk，可变砖"；GPL-3.0、alpha、
  未进官方 awesome 列表）。另 `libertyrights/fastboot-mcp` 有 `fastboot_reboot(target="edl")` 只能重启进 9008。
- 主流 adb/scrcpy/mobile MCP **一概不覆盖** fastboot/刷机/EDL；官方 awesome 列表
  （`punkpeye/awesome-mcp-servers`）**零** EDL 条目。
- → **我方补上 9008 + 分级审批就是差异化点**（sahara-mcp 没做确认，我方做全审批）。

### B.5 MCP 官方工具注解（结论 6，**必须纳入**）

- Anthropic 定义 `ToolAnnotations{title, readOnlyHint（默认 false）, destructiveHint（默认 true）,
  idempotentHint, openWorldHint}`。**无注解默认视为「非只读、可能破坏、非幂等、开放世界」**；
  **注解除非来自可信服务器否则视为不可信**（blog.modelcontextprotocol.io/posts/2026-03-16-tool-annotations）。
- MCP 规范：工具 = `name/description/inputSchema(JSON Schema)/annotations`
  （modelcontextprotocol.io/specification/2025-03-26/server/tools）。
- → 我方**自带工具必须显式自签注解**，且**风险判定反向从严**（宁可标破坏，§1.4）。

### B.6 其它审批先例（结论 7）

- **GitHub MCP server**：写保护核心是**只读开关**（`--read-only`/`GITHUB_READ_ONLY=1`）而非 per-call confirm；
  只读优先，即使显式请求写工具也跳过；仓库删除保留既有确认流。
- **playwright-mcp**：`--allowed-origins` 明确注明「**不构成安全边界**」；`browser_run_code_unsafe`
  标注为 **RCE 等价**。
- **AOSP 安全**：信任链 root-of-trust → bootloader → boot → system/vendor；「关键分区」= 引导到 bootloader
  所需部分，含**第一阶段引导加载器（xbl/sbl）与 fuse**；**锁定 bootloader 时禁止刷写任何分区**
  （source.android.com/docs/core/architecture/bootloader/locking_unlocking、
  source.android.com/docs/security/features/verifiedboot）。
- **A/B 槽**：`markBootSuccessful()` → 未读到成功态则活动槽**回退**
  （source.android.com/docs/core/ota/ab）。若系统未标记成功，刷坏 boot 后设备会回退到旧槽——这是救砖关键。
- **fastboot**：`flashing unlock/lock` 需 OEM 解锁（`get_unlock_ability`），解锁后**恢复出厂**；
  `oem` 用于重建/提取关键分区数据。

### B.7 白名单不构成安全边界 + 已核实不存在的仓库

- **`--allowed-origins` 明确不构成安全边界**（B.6）；我方同理：路径/分区白名单是**默认策略**，
  不是安全边界；L4 硬开关 + 物理授权才是（§1.3.3）。
- **`mike-hawkins/mcp-android` 经核实不存在（404）**——避免后续误引；勿以它作为选型依据。



## 附：与 RULES_CATALOG.md 的差异说明

1. **文档定位已按最新任务书重定**：本规格最初按「面向某台 Xiaomi MIX 4 的蜂窝调试服务器」起草，
   后按最新权威任务书改为**通用安卓调试 MCP 服务**（Python/PyPI+Nuitka、stdio、任意 Android 设备、
   只依赖主机 adb/fastboot、可选设备侧探针）。**本文件所有正文内容均为通用版本**；原草稿的
   QMI/蜂窝工具已从正文移除，只保留在附录 A（不可移植证据）。
2. **行数**：任务描述称 `RULES_CATALOG.md` 为 349 行；实测文件为 **348 行**（1–348），内容完整无截断。
   **以实测为准**，不影响任何章节提炼。
3. **章节号对齐**：本规格 §3/§4/§6 在**标题层级**上分别对应目录的 §3 红线 / §4 验证标准 / §6 未解问题，
   但**本规格自己的编号**与目录不同（本规格 §2=工具清单、§3=错误码表、§4=策略默认值、§5=状态矩阵、
   §6=自动重连、§7=超限抛出、§8=三道闸、§9=状态判别、§10=通用规则与拒绝用例、§11=验证标准、
   §12=未解问题、§13=目录结构）。**引用目录时以「目录 §n」明示**，避免与本规格章节混淆。
4. **错误码/策略默认值**：目录未给错误码枚举与具体阈值。本规格 §3 错误码、§4 具体数值
   （`max_attempts=5`、`budget_ms=60000`、`backoff_jitter=0.2`、`shell_hard_cap_ms=220000` 等）为
   **本规格的工程默认**，集中一处可改。其中 `~220 s` adb shell 上限、metric `30000`、
   `QMI ready on attempt N/60` 直接来自目录；其余为本规格建议默认，**不视为目录事实**。
5. **工具命名**：目录未规定工具名；本规格 §2 工具名（`device_status`、`net_verify`、`fastboot_flash` 等）
   是为满足最新任务书（device/shell/files/logs/apps/net/power/fastboot/probe 九族）定义的接口契约。
6. **能力矩阵**：目录 §5.1 部分单元格原为「?」/空缺。本规格**照原样保留不确定项**（§2.11），
   以「会话内探测校正」为准，**不替目录补填**。
7. **红线数量**：最新任务书要求红线闸聚焦「分区与路径白名单」；本规格 §8 闸二共列 **R1–R23 共 23 条**，
   其中 R1–R2 是最新任务书明确点名的安全模型（引导链/`erase`/`format`/`oem`/块设备/`rm -rf /`/`pm clear`），
   **R23 为本次修订新增**（9008/EDL 写底层分区，L4），其余条目由目录 §3 的 22 条**通用化**而来
   （去掉设备专属表述后仍成立的通用规则）。
8. **设备上下文与产品化**：目录把 `odin`/`<serial_A>`/`rmnet_aera`/`boot_a/b`/`/sbin`/`/tmp`/
   `/etc/firmware` 作为证据上下文写出；本规格**全部降级**为附录 A 与 `resources/device_example.toml` 的示例，
   逻辑层不硬编码——这是对目录「不得当已知事实」要求的实现化，**冲突时以目录为准**。
9. **本次修订（四项新指示）**：目录**未覆盖**以下四点，全部为本次按用户新指示新增：
   - **四域全覆盖**（§1.1、§1.3.2、§2.9）：新增 `edl` 工具族与 `mode=edl`（§5.1/§5.2），9008/EDL 走
     host 侧 firehose 编程器，独立于 adb/fastboot 传输。
   - **分级审批 L0–L4**（§1.3.1/§1.3.3、§8 闸三）：安全模型由单一 dry-run+令牌改为五级审批；
     L3/L4 **不可经配置文件关闭**。
   - **错误返回增强**（§1.4、§3）：新增 `level`/`actionable` 字段与 `LEVEL_UPGRADE_REQUIRED`/
     `BACKUP_REQUIRED`/`EDL_UNAVAILABLE` 三码；**MCP `annotations` 自带自签、风险反向从严**。
   - **附录 B**（§B.1–B.7）：选型依据（结论 1–7），含 `mike-hawkins/mcp-android` 经核实不存在（404）。
   调研来源见附录 B（brickproof-adb、libertyrights/fastboot-mcp、sahara-mcp、MCP 注解规范、AOSP 安全文档）。
10. **本次修订（跨会话用户决定）**：`sideload` 由「恒 `NOT_IMPLEMENTED`、禁止实现」改为 **Phase 1 实现**
    （`recovery_sideload`，**L2**，标注 **unverified**），并新增**泛化规则**（§1.2 设计原则 6、§12 开头）：
    「未验证」只用于禁止「声称已验证」与「未经审批就执行危险动作」，**不用于永久排除标准且文档完备的
    操作**（后者实现后标注 `unverified` 即可）。**依据**：跨会话用户决定（本会话授权），**非**目录事实。

---

**验收自检**：本文档覆盖验收五大部分（§2 工具清单、§3 错误码表、§4 策略默认值、§5 状态矩阵、
§13 目录结构）与四项核心能力（§9 状态判别、§6 自动重连、§7 超限抛出+业务层不重试、§8 三道闸），
并把目录 §2（32 条签名→§10 通用化拒绝用例）、§4（6 组验证→§11 集成断言，蜂窝专属已移至附录 A）、
§6（未解项→§12 通用 + 附录 A 蜂窝专属）逐条落地。**本次修订新增**：§1.3 分级审批 L0–L4 +
四域归属表、§2.9 `edl` 工具族（7 个工具，L0–L4）、`mode=edl`（§5.1/§5.2）、§1.4 错误返回
`level`/`actionable` + MCP 注解、§3 三新错误码、§8 闸三分级、§11.7 9008 集成断言、附录 B 选型依据；
**`sideload` 从恒 `NOT_IMPLEMENTED` 改为 Phase 1 实现（`recovery_sideload`，L2，标 unverified）**，
并按 §1.2 设计原则 6 / §12 的「未验证」泛化规则处理。**工具总数**：原 43 个 + `edl` 族 7 个 +
**`recovery_screenshot`（system/recovery 域只读截图，Phase 2 已实现）** + **`device_list`（多设备枚举，L0，本次新增）**
+ **`recovery_input`（recovery 域触摸注入，L2，Phase 2 已实现）**
= 53 个（v0.2.1 时点）；v0.2.2–v0.2.11 又新增 7 个（`device_reboot`、`fastboot_backup_partition`、
`recovery_mounts`、`shell_stream_start`/`shell_stream_read`/`shell_stream_stop`、`device_adb_server_restart`；
v0.2.11 无新增工具）
= **60 个**（以源码实际注册为准）。
读者只看本文件即可安装、使用、判断「什么情况下它应当拒绝」。




