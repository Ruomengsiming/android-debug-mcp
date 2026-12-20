# PHASE2-EDL-FEASIBILITY — EDL/9008 域技术可行性判定

> **判定对象**：在「零第三方运行时依赖（仅 Python 标准库）」硬约束下，本 MCP 能否实现 EDL/9008 域
> （USB 枚举 9008 设备 + sahara handshake + firehose 加载 + 分区读写）。
> **判定基准**：`docs/SPEC.md`（定稿，§1.5 / §2.9 / §4.3 / §5.2 / §12 U7）。
> **产出**：本文件 = 判定结论 + 跨平台路径 + 最小协议流程 + 零依赖冲突说明 + §2.9 逐条修订建议 + 需用户决策点。
> **事实纪律**：协议字段/魔数均引自可核查源码与内核头文件（见附录 A 证据来源）；**凡不确定者一律标 `unknown`/`verify`，不编造**。

---

## 0. 判定结论（一句话）

> ### 结论：(b) **受限可实现** —— **不冲突**。
>
> **EDL/9008 的 USB 传输层（枚举 + sahara/firehose 字节流）可在「零第三方 Python 包」约束下实现**，
> 且**不需要 libusb**：Windows 走 `ctypes` + `SetupAPI`/`WinUsb`/`CreateFile`；Linux 走
> `/dev/bus/usb` + `os.ioctl(USBDEVFS_*)`；macOS 原则上走 `ctypes` + IOKit。
> **但**：Windows/Linux 是**已验证可行路径**；**macOS 是「原则可行、复杂度/风险显著更高、未验证」**，
> 且**全部平台都依赖一个「非 Python 的宿主前置」**（驱动绑定/内核 usbfs/权限），该前置**不属于**「第三方 Python
> 依赖」，但**必须显式写清**，否则会把「零 Python 依赖」误读成「零环境前提」。
> 因此判定为 **(b) 受限可实现**，而非 (a) 全平台无约束可实现，也不是 (c) 与零依赖冲突。

**证据链（详见 §1、§3、附录 A）**：

| # | 关键事实 | 证据强度 | 来源 |
|---|---|---|---|
| 1 | EDL 设备 `VID:0x05C6 PID:0x9008`（另有 `0x900e` 内存转储、`0x9025`）；`0x05c6` 是 Qualcomm 厂商 ID | 高（参考实现硬编码表） | `edlclient/Config/usb_ids.py` |
| 2 | 9008 是 **vendor-class（`bInterfaceClass=0xFF`）bulk 端点**设备，传输以 bulk IN/OUT 为主（缓冲 16384 B） | 高 | `edlclient/.../usblib.py` |
| 3 | 参考实现 `edl.py` **用 libusb**（Linux/mac=`libusb1`，Windows=`libusb-win32`），**并依赖 pyserial** 走 COM/串口备选 | 高 | `edl.py` / `usblib.py` 源码 |
| 4 | **Windows 纯 stdlib 可行**：本机实测 `ctypes` 可解析 `CreateFileW/ReadFile/WriteFile/SetCommState/SetCommTimeouts`、`SetupDiGetClassDevsA/SetupDiEnumDeviceInterfaces/SetupDiGetDeviceRegistryPropertyA`、`WinUsb_Initialize/WinUsb_ReadPipe/WinUsb_WritePipe/WinUsb_ControlTransfer/WinUsb_QueryPipe` | **实测（Win11 + Py3.14）** | 附录 A.4 探针 |
| 5 | **Linux 纯 stdlib 可行**：`os.ioctl` 可对 `/dev/bus/usb/*` 发起 `USBDEVFS_*`（内核头文件给出常量公式） | 高（内核 UAPI） | `include/uapi/linux/usbdevice_fs.h` |
| 6 | **macOS 无 `/dev/bus/usb`**，需 `ctypes` + IOKit（`IOServiceGetMatchingServices`/`IOUSBDeviceInterface` 等），无 usbfs 兜底 | 中（复杂 + 权限/entitlement 风险，未验证） | 平台事实 |
| 7 | sahara/firehose 协议字段（命令号、握手包结构、加载/读写帧）全部可从源码核对 | 高 | `sahara.py` / `sahara_defs.py` |
| 8 | firehose 的**精确 XML 元素名**是 loader 厂商自定义（`firehose.py` 内），本文件标 `verify`，不逐字断音 | 中（方法名可证，XML 元素名未核） | `firehose_client.py` |

---

## 1. 判定结论（三选一，明确）

| 选项 | 判定 | 理由 |
|---|---|---|
| (a) 可实现（零依赖、跨平台） | **否** | macOS 全功能纯 stdlib 路径虽原则可行但**未验证、复杂度/风险显著更高**；全平台「开箱即用」不成立 |
| **(b) 受限可实现（仅部分平台/部分前置）** | **是 ← 最终结论** | Windows/Linux 已验证可行；macOS 原则可行但受限；全部平台有「非 Python 驱动/权限前置」 |
| (c) 无法实现（与零依赖冲突，需 libusb） | **否** | **不冲突**：USB 字节流不依赖 libusb；libusb 只是参考实现的选择，非唯一途径 |

**一句话给用户的判断**：EDL 域**不因「零第三方 Python 依赖」而被排除**；但也不能承诺「零环境前提」。
Windows/Linux 可做，macOS 要专门做（IOKit）或回退到系统工具（`edl.py`，需 libusb）。

---

## 2. 与「零第三方运行时依赖」约束的冲突说明（问题 3 的细化）

**结论：不存在「必须引入 libusb」的硬冲突。**

- 约束的真实含义是「**第三方 Python 包为零**」（`pyproject.toml` `dependencies=[]`，注释「决策 1：零第三方运行时依赖」）。
  **libusb 不是 Python 包**——它是 C 动态库（`libusb-1.0.so`/`libusb-1.0.dll`）。所以「依赖 libusb」严格说
  **不违反**「零第三方 Python 包」。
- 但**更准确**地看，参考实现之所以用 libusb，是因为它**图省事**，不是**必须**。底层 USB 原语可由：
  - **Windows**：`winusb.dll`（微软系统组件）+ `setupapi.dll` + `kernel32.dll`（全是 OS 自带，`ctypes` 可直调）；
  - **Linux**：内核 `usbfs`（`/dev/bus/usb`）+ `ioctl`；
  - **macOS**：`IOKit.framework` + `CoreFoundation.framework`。
  全部实现。**所以「零第三方 Python 依赖」与 EDL 域兼容。**

**真正需要写清的「非 Python 前置」（这是冲突/风险的真实来源，不是 Python 依赖）**：

| 平台 | 非 Python 前置 | 性质 | 能否用 Python 代码规避 |
|---|---|---|---|
| Windows | 设备必须绑定 **WinUSB 兼容驱动**（微软 `WinUSB.sys` 或 `libusbK`/`libusb-win32`），**或** 绑定 Qualcomm `QCUSB` 驱动暴露 COM 口 | 驱动级（需管理员 + 设备安装） | 否（但可用 `CreateFile` 检测当前驱动并给出明确 `hint`） |
| Linux | 内核开启 `USBDEVFS`（通常有 `/dev/bus/usb`）+ 进程对该节点有 rw 权限 | 内核配置 + 权限（`udev` 规则或 root） | 部分（可枚举 `/sys` 检测并给 udev 提示，参考 `usblib.py` 的提示文案） |
| macOS | 无 usbfs；需 IOKit 访问 + 可能的 entitlement/审批 | 框架 + 权限 | 否 |

> **必须避免的误导**：不要把「零第三方 Python 依赖」宣传成「零环境前提」。EDL 域在任何平台都需要
> **宿主驱动/权限**，这些不是 Python 依赖，但会在 `edl_detect` 的 `hint` 里作为「环境前置」给出。

---

## 3. 跨平台路径分析（问题 1 / 问题 2）

### 3.1 Windows —— **可行（已验证 API 可解析）**

**枚举**（`edl_detect`）：
- `SetupDiGetClassDevsA(NULL, NULL, NULL, DIGCF_PRESENT|DIGCF_ALLCLASSES|DIGCF_DEVICEINTERFACE)` → 设备接口集；
- 对每个接口 `SetupDiEnumDeviceInterfaces` → `SetupDiGetDeviceInterfaceDetail` → 设备路径 `\\?\usb#vid_05c6&pid_9008&...`;
- 用 `SetupDiGetDeviceRegistryPropertyA(SPDRP_HARDWAREID)` 读 `USB\VID_05C6&PID_9008` 判匹配。
- 全部经 `ctypes` 直调 `setupapi.dll`（**本机实测可解析**：`SetupDiGetClassDevsA/SetupDiEnumDeviceInterfaces/SetupDiGetDeviceRegistryPropertyA` OK）。

**传输（sahara/firehose 字节流）**，两条互斥路径，按设备当前绑定驱动二选一：

- **路径 A（WinUSB 绑定设备）**：
  `CreateFile(device_path)` → `WinUsb_Initialize(devHandle,&winusbHandle)` →
  `WinUsb_QueryInterfaceSettings`/`WinUsb_SelectConfiguration`（选定接口/配置）→
  `WinUsb_QueryPipe`（取 bulk EP 地址）→ `WinUsb_ReadPipe/WritePipe`（bulk 收发）→ `WinUsb_ControlTransfer`（如需要）。
  - **本机实测**：`WinUsb_Initialize/WinUsb_ReadPipe/WinUsb_WritePipe/WinUsb_ControlTransfer/WinUsb_QueryPipe` 在
    `winusb.dll` **均可解析**；注意 **`WinUsb_GetDeviceHandle/WinUsb_GetInterface/WinUsb_GetNumInterfaces/
    WinUsb_SelectConfiguration` 在本机 Win11 上为 MISSING**（现代入口已迁移到 `WinUsb_Initialize`，旧 XP 风格
    `WinUsb_GetAPIHandle/GetDeviceHandle` 已弃用）→ **实现必须用 `WinUsb_Initialize` 入口，不得用旧 API**。
- **路径 B（QCUSB 串口暴露）**：
  `CreateFile("\\\\.\\COMx", GENERIC_READ|GENERIC_WRITE, ...)` → `GetCommState`/`SetCommState`（115200 8N1 等）→
  `SetCommTimeouts` → `ReadFile/WriteFile`。
  - **本机实测**：`CreateFileW/GetCommState/SetCommState/SetCommTimeouts/ReadFile/WriteFile` **均可解析**。
  - 参考实现即检测 `HKLM\HARDWARE\DEVICEMAP\SERIALCOMM` 中的 `QCUSB` 条目来发现该 COM 口（`edl.py::run`）。

**判定**：Windows **可行**；实现需 `ctypes` + 三个系统 DLL，**零第三方 Python 包**。风险集中在「驱动绑定」——
`WinUsb_*` 只对 WinUSB 兼容驱动有效，否则需用路径 B（QCUSB 串口）或引导用户装 `WinUSB/libusbK`（Zadig，**非 Python 依赖**）。

### 3.2 Linux —— **可行（内核 usbfs + os.ioctl）**

**枚举**（`edl_detect`）：纯 stdlib 读 `/sys/bus/usb/devices/*/{idVendor,idProduct,manufacturer,product}`，匹配
`05c6:9008`。无需 ioctl。→ 得到 `busnum/devnum`。

**传输**：
- `os.open("/dev/bus/usb/%03d/%03d" % (bus,dev), os.O_RDWR | os.O_NONBLOCK)`；
- `os.ioctl(fd, USBDEVFS_CLAIMINTERFACE, pack("I", 0))`；
- bulk 收发：`os.ioctl(fd, USBDEVFS_BULK, pack("IIIP", ep, len, timeout, addr(buffer)))`，
  其中 `ep` 为 bulk 端点地址（IN=0x80|n，OUT=n），`addr` 为 `ctypes.create_string_buffer` 地址；
- 结束：`USBDEVFS_RELEASEINTERFACE`；必要时 `USBDEVFS_RESET`/`USBDEVFS_CLEAR_HALT`。

**ioctl 常量（内核 UAPI，`include/uapi/linux/usbdevice_fs.h`）** —— 用 `_IOC` 宏公式计算，**不硬编码魔数**：
```
_IOC(dir,type,nr,size) = (dir<<30)|(size<<16)|(ord(type)<<8)|nr    # Linux, dir: READ=2,WRITE=1,RDWR=3
USBDEVFS_BULK           = _IOWR('U', 2, struct usbdevfs_bulktransfer)    # {u32 ep;u32 len;u32 timeout;void*data}
USBDEVFS_CONTROL        = _IOWR('U', 0, struct usbdevfs_ctrltransfer)    # {u8 bt;u8 bq;u16 wv;u16 wi;u16 wl;u32 to;void*d}
USBDEVFS_CLAIMINTERFACE = _IOR('U',15, unsigned int)
USBDEVFS_RELEASEINTERFACE=_IOR('U',16, unsigned int)
USBDEVFS_RESETEP        = _IOR('U', 3, unsigned int)
USBDEVFS_CLEAR_HALT     = _IOR('U',21, unsigned int)
```
- `size` 字段**依赖指针宽度**（`ctypes.sizeof(c_void_p)`）：x86_64 上 `USBDEVFS_BULK=0xC0145502`、
  `USBDEVFS_CONTROL=0xC0145500`、`USBDEVFS_CLAIMINTERFACE=0x804550F`；ILP32 上 `BULK=0xC00C5502`。
  → 实现用 `_IOC()` + `ctypes` 算，**不要写死**（避免跨架构错）。这是「可核查但不编造」的落点。
- **确认**：`os.ioctl`/`fcntl.ioctl` 是 stdlib 内建（Unix），`termios` 也是 stdlib（串口备选同样可行）。
  **本机 Windows 无 `os.ioctl`/`fcntl`**（实测），印证 Windows 必须走 ctypes DLL，Linux 走 ioctl——平台分岔正确。

**前置**：`/dev/bus/usb` 存在（内核 `USBDEVFS`/`CONFIG_USB_DEVICEFS`）+ 对该节点 rw 权限（root 或 udev 规则）。
若 9008 被内核驱动抢占，需 `USBDEVFS_DISCONNECT`/`USBDEVFS_DISCONNECT_CLAIM` 或先 detach（参考 `usblib.py`
对 `Permission denied` 的处理与 udev 提示）。

### 3.3 macOS —— **受限可行（原则），复杂度/风险显著更高，未验证**

- **无 `/dev/bus/usb`**（usbfs 仅 Linux），枚举与传输都走 **IOKit**：
  `IOServiceGetMatchingServices`（按 `idVendor`/`idProduct` 匹配）→ `IOCreatePlugInInterfaceForService` →
  `IOUSBDeviceInterface`（`DeviceOpen`/`DeviceRequest`/`ReadPipe`/`WritePipe`/`DeviceClose`），
  经 `ctypes` 直调 `IOKit.framework`/`CoreFoundation.framework`。
- **风险**：USB 权限/entitlement、驱动抢占、API 版本漂移（`IOUSBDeviceInterface` 版本化），且**本项目无 mac 实测**。
- **回退**：macOS 可回退到调用系统安装的 `edl.py`（需 libusb1），或标 `TOOL_MISSING` + `hint`。参考实现在 mac 也
  用 `libusb1`（`usblib.py`），故 mac 上「纯 stdlib」无现成参照，**不能声称已验证**。

### 3.4 平台矩阵

| 平台 | 枚举 | 传输 | 零 Python 包 | 非 Python 前置 | 判定 |
|---|---|---|---|---|---|
| Windows x64 | `SetupAPI` ctypes | `WinUsb_*` 或 `CreateFile`+COM | ✅ | WinUSB 或 QCUSB 驱动绑定 | **可行（本机验证 API 可解析）** |
| Linux x86_64/aarch64 | `/sys/bus/usb` | `/dev/bus/usb` + `os.ioctl` | ✅ | `USBDEVFS` + 权限（root/udev） | **可行（内核头文件核对）** |
| macOS arm64/x64 | IOKit ctypes | IOKit ctypes | ✅ | IOKit 权限/entitlement | **受限（原则可行，未验证，复杂度高）** |

> 结论对应 §1 的 (b)：**Windows/Linux 明确可行；macOS 受限**。

---

## 4. 最小协议流程（问题 5，可核查步骤；`unknown`/`verify` 已标）

> 帧头统一：**`<II`** 即 `struct.pack("<II", cmd, length)`（`cmd`=命令号，`length`=后续字节数）。
> 命令号、模式、exec 命令、image id 全部取自 `sahara_defs.py`（附录 A.2），**非编造**。

### 4.1 sahara handshake（`edl_detect` / `edl_chipinfo` 前置）

1. 设备上电/进入 9008 后，host 读到首包：
   - `v[0]==0x01` → HELLO_REQ（`cmd=0x1`），结构 `<II 8×I>`：`cmd,length(=0x30), version, version_supported,
     cmd_packet_length, mode, reserved1..6`（`pkt_hello_req`，共 12 个 dword）。
   - 或 `v` 含 `<?xml` → 直接 firehose（跳过 sahara）；或 `v[0]==0x7E` → NAND 编程器（`nandprg`）。
2. host 回 **HELLO_RSP（`cmd=0x2`）**：`pack("<IIIIIIIIIIII", 0x2, 0x30, version=2, version_min=1, max_cmd_len=0,
   mode, 1,2,3,4,5,6)`（48 B；`cmd_hello`）。
   - 记录 `protocol_version = rsp.version`、`version_supported`、`cmd_packet_length`（`=self.pktsize`）。
   - `mode` ∈ `{0=IMAGE_TX_PENDING, 1=IMAGE_TX_COMPLETE, 2=MEMORY_DEBUG, 3=COMMAND}`（`sahara_mode_t`）。
3. **进入 COMMAND 模式**（读 chipinfo 前）：`SWITCH_MODE（cmd=0xC）`：`pack("<III", 0xC, 0xC, 0x3)`。
   - **verify**：有些设备在收到 `SWITCH_MODE` 后回 `CMD_READY(0xB)` 或 `END_TRANSFER(0x4)`；以设备实际行为为准。

### 4.2 chipinfo / 序列号（`edl_chipinfo`）

在 COMMAND 模式下发 **EXECUTE_REQ（cmd=0xD）**：`pack("<III", 0xD, 0xC, exec_cmd)`；
读 **EXECUTE_RSP（0xE）**：`<IIII` cmd,len,client_cmd,data_len`；再发 **EXECUTE_DATA（0xF）**：`pack("<III", 0xF, 0xC, exec_cmd)`；
再读 `data_len` 字节返回体。`exec_cmd`（`exec_cmd_t`）：
- `0x01` serial_num、`0x02` msm_hw_id（`<8` 字节）、`0x03` oem_pk_hash、`0x07` sbl_version、`0x0A` chip_id_v3（V3 扩展：`msm_id@36, oem_id@40, model_id@42`）。
- **verify**：`oem_pk_hash` 的解析（找 `res[4:].find(res[:4])` 截断）为参考实现启发式，字段精确布局**依设备/协议版本**，标 `verify`。

### 4.3 加载 firehose 编程器（`edl_upload_firehose`，L4）

1. `HELLO_RSP(mode=SAHARA_MODE_IMAGE_TX_PENDING=0)`。
2. 循环读 **READ_DATA（cmd=0x3，或 0x12=64位）**：`<II 3×dword>` → `image_id, data_offset, data_len`（64 位为 `<II 3×qword>`）。
   - host 发送编程器文件 `prog[data_offset : data_offset+data_len]`（不足则 `\xFF` 补齐）——**按 device 请求切片发送**。
   - `image_id` 语义：`0x7`=nandprg、`0xB`=enandprg、`>=0xC`=firehose（`upload_loader`）。
3. device 发 **END_TRANSFER（cmd=0x4）**：`<IIII` cmd,len,image_id,image_tx_status`；
   `image_tx_status==0x00`(SUCCESS) → host 发 **DONE_REQ（cmd=0x5）** `pack("<II",0x5,0x8)` → device 回 **DONE_RSP（0x6）**。
   - `image_tx_status` 非 0 = 加载失败（NAK 表见 `status_t`，**注意**源码注释相对枚举**错位 1**，语义以 `ErrorDesc` 实测为准，标 `verify`）。
4. 之后 device 开始发 **`<?xml ...>`**（firehose 就绪）或 host 主动发 `<data><nop/></data>` 探测（`connect()`）。

### 4.4 firehose 就绪 / configure（读分区表前必需）

- host 发 `<data><configure .../></data>`，device 回 `<data><configure .../></data>`（含 `supported_functions` 列表、
  `target_name`、`max_payload_size` 等）。
- **字段**：configure 的**精确属性集是 loader 厂商自定义**（`firehose.py::Cfg`/`configure`），本文件**不逐字断音**，标 **`verify`**；
  常用能力名（方法名可证）：`configure / read / program / erase / nop / reset / power / peek / poke / getstorageinfo /
  setbootablestoragedrive / setactiveslot / firmwarewrite` 等（`firehose_client.py` 引用的方法），**XML 元素名在 `firehose.py`，厂商定义**。

### 4.5 读分区表（`edl_partition_list`，L0）

- firehose 读 GPT：`get_gpt(lun, num_part_entries, entry_size, entry_start_lba)` —— 内部先 `read` 头部扇区再解析 GPT 头/项。
- **verify**：`gpt-num-part-entries / gpt-part-entry-size / gpt-part-entry-start-lba` 默认 `0`（参考实现自动），若 `0` 需从 device 存储信息或
  `storage_info` 推断；**不同 loader/设备可能需显式给**，标 `verify`。

### 4.6 读/写/擦分区（`edl_partition_write`/`edl_erase_partition`/`edl_backup_full`）

- 写：`<data><program .../></data>`（按分区 `sector`/`sectors`，`lun`，`SECTOR_SIZE_IN_BYTES` 分块）→ `cmd_program`。
- 读：`<data><read .../></data>`（`start_sector`/`num_partition_sectors`/`lun`/`sector_size`）→ `cmd_read`。
- 擦：`<data><erase .../></data>`（`start_sector`/`num_partition_sectors`/`lun`）→ `cmd_erase`。
- **verify**：`<program>/<read>/<erase>` 的**属性名与字节序是 loader/厂商定义**，且 eMMC 用 `lun=0`、UFS 可能多 LUN
  （`getluns`：UFS `0..maxlun`，eMMC `[0]`）——**务必按 `edl_chipinfo` 的 emmc/ufs 与 device `storage_info` 决策**。
- 每个 firehose 命令的**响应也是 XML**（`<data>...</data>`），需解析 `response`/`status`/`error` 字段判断成败；
  **`skipresponse` 设备**（部分 Qualcomm）不响应，需按参考实现选项处理，标 `verify`。

---

## 5. §2.9 条款逐条修订建议（问题 6）

> 修订目标：**把「零依赖可实现」的事实与「驱动/权限前置」的边界写进规格**，避免「验收只看代码不看环境」的歧义。
> 只给**文字修订建议**，不改 `SPEC.md` 正文（本任务只产出文档）。

### 5.1 `edl_detect`（L0）
- **现状**：`{present, devices:[{serial,transport,usbId}]}`；`TOOL_MISSING`=「host 侧 edl 工具/火线协议缺」。
- **修订建议**：
  1. `usbId` 明确为 `{vid:"0x05c6", pid:"0x9008"|"0x900e"|"0x9025", serial?}`（枚举自 `SetupAPI`/`/sys`/IOKit），
     并**注明 VID 来自参考实现 `usb_ids.py`**（不写死、允许配置 `edl.usb_vid_pid` 扩展）。
  2. 新增返回 `transport` ∈ `{"winusb","comport","usbfs","iokit","none"}`——**先做驱动/传输探测再报可用**；
     `edl_detect` 不得假设 WinUSB 可用。
  3. `TOOL_MISSING` 的 `hint` 必须区分「无 Python 依赖缺失」与「**驱动/权限前置缺失**」：
     驱动缺失给「安装 WinUSB/libusbK（Zadig）或 Qualcomm QCUSB 驱动」；Linux 给「udev 规则 / root」。
  4. 明确 `edl_detect` **只读、不绑定驱动、不改设备状态**（与 L0 一致），仅枚举 + 探测传输可用性。

### 5.2 `edl_chipinfo`（L0）
- **现状**：`{chipId,elementId,swVersion,emmcOrUfs,serial}`；前置 `edl_detect`。
- **修订建议**：
  1. `chipId` 语义对齐：`msm_hw_id`（`0x02`）或 V3 `chip_id_v3`（`0x0A`）；`elementId`/`swVersion` 对应
     `model_id`/`sbl_version`；**字段命名可保留，但注明「依 sahara 版本取不同 exec_cmd」**。
  2. `emmcOrUfs` 由 `edl_chipinfo` **无法直接判**（需 `storage_info`/configure 的 `target_name`）→ 改为
     `"unknown"` 时要求后续 `edl_upload_firehose` 后从 `supported_functions`/`storage_info` 决策；
     **不要把 emmc/ufs 硬编码**。
  3. 注明 `serial` 来自 `SAHARA_EXEC_CMD_SERIAL_NUM_READ`（`0x01`）；`swVersion` 来自
     `GET_SOFTWARE_VERSION_SBL`（`0x07`）；**非 AOSP 官方字段**（U7 一致性）。

### 5.3 `edl_partition_list`（L0）
- **现状**：`{partitions:[{name,startSector,sizeSectors,type}]}`；部分读取需先 `edl_upload_firehose`。
- **修订建议**：
  1. **明确本工具依赖 firehose**（读 GPT 必须已上传 firehose），故前置改「`edl_upload_firehose` 成功」而非仅
     `edl_detect`；否则 GPT 读不了。→ 现有「部分读取需先上传」**升级为硬前置**（L0 但依赖 L4 工具成功，属「读前置」）。
  2. `startSector/sizeSectors` 单位 = `SECTOR_SIZE_IN_BYTES`（默认 512，**verify**），`type` 为 GPT 分区类型 GUID/字符串（`verify`）。

### 5.4 `edl_upload_firehose`（L4）
- **现状**：`{uploaded,programmer,chipId,swVersion}`；前置 `edl_detect` + L4 硬开关 + 物理授权 + `confirmToken`。
- **修订建议**：
  1. 前置补一条：**`firehosePath` 需与 `edl_chipinfo` 的 emmc/ufs 匹配**（`prog_emmc_firehose_ddr.elf` vs
     `prog_ufs_firehose_ddr.elf`），否则 `INVALID_ARG`；且**部分设备需「免授权/签名」编程器**（U7 提示，`verify`）。
  2. 明确 `uploaded` 的判定 = 收到 `<?xml` 且 `configure` 成功，**不是**「发送完成」；发送完成≠可用。
  3. 注明 firehose 上传后 device 进入可写状态；**L4 边界不因上传成功而放宽**（写分区仍需单独审批）。

### 5.5 `edl_partition_write` / `edl_erase_partition`（L4）
- **现状**：前置 = `edl_upload_firehose` 成功 + L4 硬开关 + 物理授权 + 备份 + `confirmToken`。
- **修订建议**：
  1. 前置补：`partition` 必须在 `edl_partition_list` 返回的集合中（现已有）；且 `image` 大小 ≤ 分区大小
     （参考实现校验 sectors 不超分区），否则 `INVALID_ARG`。
  2. `verifyAfter` 读回校验：依赖 firehose `read`；**部分 loader 不支持读回** → 需先查 `supported_functions`，
     缺失时 `verifyAfter=true` 应 `UNSUPPORTED` 而非静默跳过（「绝不冒充成功」原则，与 U8 一致）。
  3. 擦除 GPT 引导分区属 L4（已列）；**`secureErase` 语义为 loader/厂商定义**，`verify`；默认 false。

### 5.6 `edl_backup_full`（L3）
- **现状**：`{localPath, partitions:[{name,bytes,sha256}], totalBytes}`；前置 `edl_detect`；L3 默认关、需二次确认；`dry-run`。
- **修订建议**：
  1. **L3 前置改为 `edl_upload_firehose` 成功**（备份要读 flash，必须已加载 firehose），否则 `LEVEL_UPGRADE_REQUIRED`/
     `actionable=needs_firehose`——这是「L3 前置」的**关键补充**，否则规格自相矛盾（`edl_detect` 不可能读到分区数据）。
  2. `localPath` 必须可写（`DATA_NOT_WRITABLE` 已有）；备份写满前**校验磁盘空间**（`verify`），防中途失败。
  3. **备份完整性**：逐分区 `sha256` + `totalBytes`；`verify` 读回或依赖 firehose 校验；**建议备份后立即
     `sha256sum` 本地校验**。
  4. 注明：`edl_backup_full` 是 L3/L4 写操作的**强制前置**（§1.3.3 安全底线 2），**不可经配置关闭**。

### 5.7 全局/策略键（§4.3 相关）
- `edl.firehose_path`（默认 `""`）→ 已有；补说明「缺失 → `EDL_UNAVAILABLE`，**且 `edl_upload_firehose` 必须给
  `firehosePath` 或已配置**」。
- `edl.auth_file`（物理授权）→ 已有；注明与 `security.l4_hard_switch` 均为**不可经配置关闭**。
- **建议新增键**：`edl.usb_vid_pid`（默认 `[["0x05c6","0x9008"],["0x05c6","0x900e"],["0x05c6","0x9025"]]`，
  允许扩展非高通 EDL 如 Sony `0x0fce:*`）；`edl.transport`（`auto/winusb/comport/usbfs/iokit`，默认 `auto`）。
- **建议错误码复用**：驱动/权限前置缺失 → `TOOL_MISSING` + `hint`（§3 已有）；firehose 未加载时读/写 →
  `LEVEL_UPGRADE_REQUIRED` + `actionable=needs_firehose`；备份未做 → `BACKUP_REQUIRED`（已有）。

---

## 6. 需用户决策点（问题 4 / 决策项）

> 由于判定为 (b) 而非 (c)，「允许引入 libusb」并非必需；但为 mac 与极端兼容，列出两个**可选**决策点。

| # | 决策点 | 选项 | 代价（若选） | 建议 |
|---|---|---|---|---|
| D1 | macOS 全功能实现 | (A) 纯 stdlib IOKit 实现；(B) **mac 允许可选 libusb**（仅 mac，`[project.optional-dependencies]`）；(C) mac 标 `TOOL_MISSING` + `hint` | (A) 复杂度高、未验证、需 entitlement；(B) 打破「零 Python 包」于 mac，但仅 mac；(C) mac 缺 9008 能力 | **建议 (B) 或 (C)**：mac 非本机/无实测，纯 stdlib IOKit 风险高；(B) 用 optional-deps 保持 Windows/Linux 零依赖 |
| D2 | Windows 驱动前置接受度 | (A) 要求用户装 `WinUSB`/`QCUSB`（非 Python，驱动级）；(B) 打包时附 `inf` 驱动安装脚本；(C) 仅提示 | (A) 用户自助；(B) 增分发体积与签名/维护负担；(C) 用户可能卡在驱动 | **建议 (A)**，`edl_detect` 给清晰 `hint` |
| D3 | firehose 编程器来源 | (A) 用户提供路径（`edl.firehose_path`/`firehosePath`）；(B) 内置常见 loader | (A) 无维护；(B) 需持续维护 + 版权/授权（U7 提示「免授权」变数） | **建议 (A)**（与规格一致），(B) 不做 |
| D4 | 读回校验缺失时行为 | (A) `UNSUPPORTED`（推荐）；(B) 降级为「不校验 + warning」 | (A) 部分设备无法 `verifyAfter`；(B) 有「冒充成功」风险（违反 §1.3.3） | **建议 (A)**，守住「绝不冒充成功」 |
| D5 | mac 的 `edl_*` 能力面 | (A) 全 7 工具；(B) 仅 `edl_detect/chipinfo` 只读，写类标 `UNSUPPORTED` | (A) 高；(B) 功能残缺但安全 | **建议 (B)**（在无 mac 实测前不给写承诺） |

> **若最终判定为 (c)**（即若用户接受「mac/Windows 也绝不引入任何驱动/框架前置」，则需 libusb）——
> 那时两项选择与代价为：**(1) 允许 libusb 作为可选依赖**：维护负担 = 多一个 C 动态库依赖与 per-platform 安装
> （`libusb-1.0.so/dll/dylib`）+ 驱动（Windows libusbK/WinUSB、mac 无额外、Linux udev）；跨平台矩阵 = 三平台
> 一致但依赖 libusb 版本/签名；安全面 = 引入原生代码（与「零第三方」承诺冲突，需 SBOM/信任）。**(2) Phase 2
> 明确标注 EDL 无法实现**：9008 救砖通道缺失、四域覆盖降为三域，用户需自行用 `edl.py`/QFIL/MiFlash。

---

## 附录 A：证据来源与实测探针

### A.1 参考实现（业界先例，非产品逻辑）
- `bkerler/edl`（GPLv3）`edl.py` + `edlclient/`：`usb_ids.py`、`Connection/usblib.py`、`Library/sahara.py`、
  `Library/sahara_defs.py`、`Library/firehose_client.py`。
- 依赖事实（源码）：Linux/mac `usb.backend.libusb1`；Windows 默认 `libusb-win32`（`run()` 警告「install libusb_win32 driver from Zadig」）；
  serial 走 `pyserial`；`usb_ids.py` 首行 `[0x05c6, 0x9008, -1]`。
- `libertyrights/sahara-mcp`（附录 B.4）：pyusb 依赖，**无 confirm/dry-run**——本 MCP 差异化 = 全审批。

### A.2 sahara/firehose 数值（`sahara_defs.py`，可直接核对）
```
cmd_t:    HELLO_REQ=0x1 HELLO_RSP=0x2 READ_DATA=0x3 END_TRANSFER=0x4 DONE_REQ=0x5 DONE_RSP=0x6
          RESET_REQ=0x7 RESET_RSP=0x8 MEMORY_DEBUG=0x9 MEMORY_READ=0xA CMD_READY=0xB SWITCH_MODE=0xC
          EXECUTE_REQ=0xD EXECUTE_RSP=0xE EXECUTE_DATA=0xF 64BIT_MEMORY_DEBUG=0x10 64BIT_MEMORY_READ=0x11
          64BIT_MEMORY_READ_DATA=0x12 RESET_STATE_MACHINE_ID=0x13
exec_cmd_t: NOP=0x00 SERIAL_NUM_READ=0x01 MSM_HW_ID_READ=0x02 OEM_PK_HASH_READ=0x03 SWITCH_TO_DMSS_DLOAD=0x04
          SWITCH_TO_STREAM_DLOAD=0x05 READ_DEBUG_DATA=0x06 GET_SOFTWARE_VERSION_SBL=0x07 GET_COMMAND_ID_LIST=0x08
          GET_TRAINING_DATA=0x09 READ_CHIP_ID_V3=0x0A
sahara_mode_t: IMAGE_TX_PENDING=0x0 IMAGE_TX_COMPLETE=0x1 MEMORY_DEBUG=0x2 COMMAND=0x3
image_id: 0x7=nandprg 0xB=enandprg >=0xC=firehose
```

### A.3 Linux 内核 UAPI（`include/uapi/linux/usbdevice_fs.h`，官方）
- 常量宏 `USBDEVFS_CONTROL/BULK/RESETEP/SETINTERFACE/SETCONFIGURATION/GETDRIVER/SUBMITURB/CLAIMINTERFACE/...`
  （见 §3.2）；`usbdevfs_bulktransfer`/`usbdevfs_ctrltransfer` 结构字段与 §3.2 一致。

### A.4 Windows 实测探针（只读，本机 Win11 + Python 3.14.6）
- 位置：`%TEMP%\edl_probe.py`（**未写入仓库**，只读探针）。
- `kernel32.dll`：`CreateFileW/CloseHandle/ReadFile/WriteFile/GetOverlappedResult/SetCommState/GetCommState/SetCommTimeouts` **可解析**。
- `setupapi.dll`：`SetupDiGetClassDevsA/SetupDiEnumDeviceInterfaces/SetupDiGetDeviceRegistryPropertyA/SetupDiGetClassDevsW` **可解析**
  （`SetupDiGetDeviceInterfaceDetail`/`SetupDiGetDeviceInstanceId` 以 **A/W 后缀**形式导出，探针未带后缀故报 MISSING——属探针命名差异，非缺库）。
- `winusb.dll`：`WinUsb_Initialize/WinUsb_ControlTransfer/WinUsb_ReadPipe/WinUsb_WritePipe/WinUsb_QueryPipe/WinUsb_GetDescriptor/WinUsb_GetAssociatedInterface` **可解析**；
  `WinUsb_GetDeviceHandle/WinUsb_GetInterface/WinUsb_GetNumInterfaces/WinUsb_SelectConfiguration/WinUsb_GetAPIHandle/WinUsb_GetAPIHandleByGuid` **本机 MISSING**（现代 WinUSB 用 `Initialize` 入口，旧 XP 风格已弃用——**实现必须用 `WinUsb_Initialize`**）。
- `ole32.dll`：`StringFromGUID2/CLSIDFromString` 可解析（构建 WinUSB 设备路径/接口 GUID 用）。
- `os.ioctl`/`fcntl`/`termios`：**本机（Windows）无**——印证「Windows 走 ctypes DLL、Linux 走 ioctl」的平台分岔。
- `ctypes.sizeof(c_void_p)=8` → 确认 `_IOC` 的 `size` 字段需按指针宽度计算。

### A.5 未验证/需实现期核实项（诚实清单）
- 9008 设备**当前是否绑定 WinUSB 或 QCUSB**（依主机驱动而定，`edl_detect` 需运行时探测）。
- Windows `SetupDiGetDeviceInterfaceDetail` 的 A/W 后缀调用约定（本机探针未测到；实现期核对 WDK 头）。
- macOS IOKit USB 的**具体权限/entitlement**（无 mac 实测，标 `unknown`）。
- firehose 的**精确 XML 元素/属性**与 `supported_functions` 内容（loader 厂商定义，`verify`）。
- `status_t` 源码注释与枚举**错位 1**（语义以 `ErrorDesc`/实测为准，`verify`）。
- GPT 解析参数默认 `0` 时的自动推断（`verify`）。

---

## 结论摘要（给父智能体）
- **判定**：(b) 受限可实现，**与「零第三方 Python 依赖」不冲突**；无需 libusb。
- **Windows/Linux：零 Python 包可行**；macOS：原则可行（IOKit）但未验证、复杂度高。
- **真实约束**：全部平台需**非 Python 宿主前置**（WinUSB/QCUSB 驱动绑定、Linux `usbfs`+权限、mac IOKit 权限），
  必须在 `edl_detect` 的 `hint` 中显式给出，不得宣传成「零环境前提」。
- **§2.9 关键修订**：`edl_partition_list`/`edl_backup_full` 前置应补「firehose 已加载」；`edl_chipinfo` 的
  `emmcOrUfs` 需 firehose 后判定；写/擦的 `verifyAfter` 读回缺失 → `UNSUPPORTED`（不冒充成功）。
- **需用户决策**：D1–D5（mac 能力面、Windows 驱动前置、firehose 来源、读回校验行为、mac 工具集范围）。
