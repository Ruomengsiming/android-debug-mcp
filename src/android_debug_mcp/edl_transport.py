"""edl_transport.py —— 9008/EDL USB 传输层（平台分发，零第三方运行时依赖）。

判定依据：docs/PHASE2-EDL-FEASIBILITY.md（结论 (b) 受限可实现，不冲突零第三方 Python 依赖）。

平台路径（用户决策 D1：macOS 不支持，全 7 个 edl_* 工具 TOOL_MISSING + hint）：
- Windows：``ctypes`` + ``setupapi.dll``（SetupDi* 枚举）+ ``winusb.dll``（**必须走 WinUsb_Initialize**
  入口；旧 ``WinUsb_GetDeviceHandle`` 在 Win11 ``winusb.dll`` 已不存在，禁止使用）。
- Linux：``/sys/bus/usb`` 枚举 + ``/dev/bus/usb`` + ``os.ioctl(USBDEVFS_*)``；
  ``USBDEVFS_BULK`` 的 ioctl 编号用 ``_IOC`` 宏 + ``ctypes.sizeof`` **动态计算**（依赖指针宽度），
  禁止硬编码魔数。
- macOS：无 ``/dev/bus/usb``；本实现不引入 libusb、不实现 IOKit（守住全平台零第三方 Python 依赖）→
  ``KIND_PLATFORM``，工具层映射为 ``TOOL_MISSING``。

错误映射（工具层复用 map_error）：
- 无 9008 设备 → ``EDL_UNAVAILABLE``（``actionable=retryable``，§16 文案「adb reboot edl 或厂商组合键
  进入；检查 USB Qualcomm HS-USB QDLoader 9008」）——这是「无依赖缺失」分支（设备不在 EDL 模式）。
- 设备已枚举但驱动/权限/传输不可用 → ``TOOL_MISSING`` + 驱动/权限 hint（「驱动/权限前置缺失」分支，
  SPEC §2.9 明确要求区分）。
- macOS → ``TOOL_MISSING`` + 平台 hint。

协议常量：EDL VID/PID 来自参考实现 ``edlclient/Config/usb_ids.py``（bkerler/edl，GPLv3，行业通行，
非 AOSP 官方文档）；优先做可配置项（``edl.usb_vid_pid``），未配置时回退到本文件默认值。

本层**只负责字节流**（control transfer + bulk IN/OUT），不含 sahara/firehose 协议语义（见
edl_protocol.py）。

**诚实标注**：本层代码已实现，但**本机无 9008 硬件，真机行为未验证**。本机（Windows）验证了
「枚举返回 0 台」（→ EDL_UNAVAILABLE）与 macOS 平台映射（→ TOOL_MISSING）；Windows 枚举/打开与
Linux ioctl 路径为「代码已实现、未经真机验证」（规格 §12 泛化规则：`unverified` 禁止声称已验证，
不禁止实现）。
"""

from __future__ import annotations

import ctypes
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .errors import ErrorCode, MCPError

# ============================================================
# 协议常量（来源标注）
# ============================================================
# EDL VID/PID 表：参考实现 bkerler/edl edlclient/Config/usb_ids.py 首行 [0x05c6, 0x9008, -1]。
# 0x05c6 = Qualcomm 厂商 ID；0x9008 = EDL/9008；0x900e = 内存转储；0x9025 = EDL 变体。
# 属「行业通行认知，非 AOSP 官方文档」（SPEC §5.2）；优先经配置项 edl.usb_vid_pid 覆盖。
_DEFAULT_EDL_IDS: List[List[str]] = [
    ["0x05c6", "0x9008"],
    ["0x05c6", "0x900e"],
    ["0x05c6", "0x9025"],
]

# 传输类型（SPEC §2.9 修订建议：先做驱动/传输探测再报可用，不得假设 WinUSB 可用）。
TRANSPORT_WINUSB = "winusb"
TRANSPORT_USBFS = "usbfs"
TRANSPORT_NONE = "none"

# 平台
PLATFORM_WINDOWS = "win32"
PLATFORM_LINUX = "linux"
PLATFORM_DARWIN = "darwin"

# 默认控制/端点超时（ms）。可配置项 edl.timeout_ms 覆盖（未配置用默认）。
_DEFAULT_TIMEOUT_MS = 2000
# 9008 是 vendor-class bulk 端点设备，传输以 bulk 为主（参考实现缓冲 16384 B）。
_BULK_BUFFER_SIZE = 16384


def platform_name() -> str:
    return sys.platform


def edl_usb_ids(config: Any = None) -> List[Tuple[int, int]]:
    """返回待匹配的 (vid, pid) 列表；优先配置项 edl.usb_vid_pid，未配置回退默认表。"""
    raw: Any = _DEFAULT_EDL_IDS
    if config is not None:
        try:
            value = config.get_policy("edl.usb_vid_pid")
            if value:
                raw = value
        except Exception:
            pass
    ids: List[Tuple[int, int]] = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            try:
                ids.append((int(str(item[0]), 16), int(str(item[1]), 16)))
            except (TypeError, ValueError):
                continue
    return ids or [tuple(int(x, 16) for x in _DEFAULT_EDL_IDS[0])]


def timeout_ms(config: Any = None) -> int:
    if config is not None:
        try:
            value = config.get_policy("edl.timeout_ms")
            if value:
                return int(value)
        except Exception:
            pass
    return _DEFAULT_TIMEOUT_MS


# ============================================================
# 数据结构
# ============================================================
@dataclass
class EdlDeviceInfo:
    """一次枚举得到的 9008 候选设备（路径 + VID/PID + 可选序列号）。"""

    vid: int
    pid: int
    path: str = ""
    serial: str = ""
    bus: Optional[int] = None  # Linux busnum
    dev: Optional[int] = None  # Linux devnum
    extra: Dict[str, Any] = field(default_factory=dict)

    def usb_id(self) -> Dict[str, str]:
        return {"vid": f"0x{self.vid:04x}", "pid": f"0x{self.pid:04x}"}


class EdlTransportError(Exception):
    """传输层错误（带类别，供 map_error 区分映射）。"""

    KIND_NO_DEVICE = "no_device"
    KIND_DRIVER = "driver_missing"
    KIND_PERMISSION = "permission"
    KIND_PLATFORM = "platform_unsupported"
    KIND_OTHER = "other"

    def __init__(self, kind: str, message: str, *, detail: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.detail: Dict[str, Any] = dict(detail) if detail else {}


class EdlDeviceIO:
    """抽象设备 I/O（control transfer + bulk IN/OUT）。

    本类只定义字节流能力；sahara/firehose 语义在 edl_protocol.py。
    """

    def control_transfer(
        self,
        request_type: int,
        request: int,
        value: int,
        index: int,
        data: Any,
        timeout_ms: Optional[int] = None,
    ) -> bytes:
        raise NotImplementedError

    def bulk_read(self, endpoint: int, length: int, timeout_ms: Optional[int] = None) -> bytes:
        raise NotImplementedError

    def bulk_write(self, endpoint: int, data: bytes, timeout_ms: Optional[int] = None) -> int:
        raise NotImplementedError

    def close(self) -> None:
        pass


# ============================================================
# 会话状态（9008 侧的 firehose 前置、备份就位等，跨工具调用共享）
# ============================================================
@dataclass
class EdlSession:
    """一次 MCP 会话的 9008 侧状态（工具层经 ctx.edl_session 复用）。

    - ``firehose_loaded``：firehose 已上传且 configure 成功（**不是**「已发送」）；
      未加载时读分区表/备份/写/擦一律 ``LEVEL_UPGRADE_REQUIRED`` + ``actionable=needs_firehose``。
    - ``backup_done``：整闪存备份已就位（L4 写的前置，§1.3.3 安全底线 2）。
    - ``enumerate_fn`` / ``open_fn`` / ``probe_fn`` 可注入，供单元测试用假传输。
    """

    config: Any = None
    enumerate_fn: Any = None
    open_fn: Any = None
    probe_fn: Any = None
    conn: Any = None  # 已打开的 EdlDeviceIO
    device: Optional[EdlDeviceInfo] = None
    chipinfo: Optional[Dict[str, Any]] = None
    firehose_loaded: bool = False
    programmer: Optional[str] = None
    backup_done: bool = False
    partitions: List[Dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.enumerate_fn is None:
            self.enumerate_fn = enumerate_devices
        if self.open_fn is None:
            self.open_fn = open_device
        if self.probe_fn is None:
            self.probe_fn = probe_transport


# ============================================================
# 错误映射（工具层统一使用）
# ============================================================
def driver_hint(platform: Optional[str] = None) -> str:
    p = platform or platform_name()
    if p == PLATFORM_LINUX:
        return "Linux：添加 udev 规则给 /dev/bus/usb 节点 rw 权限（或 root），确保内核开启 USBDEVFS"
    return "Windows：用 Zadig 安装 WinUSB/libusbK 驱动，或安装 Qualcomm QCUSB 驱动（暴露 COM 口）"


def map_error(exc: EdlTransportError, *, platform: Optional[str] = None) -> MCPError:
    """把 EdlTransportError 映射为规格错误码（§2.9 / §3）。

    - 无设备 → EDL_UNAVAILABLE（retryable；§16 文案）。
    - 驱动/权限/平台 → TOOL_MISSING（blocker；区分驱动/权限前置缺失）。
    """
    p = platform or platform_name()
    kind = getattr(exc, "kind", EdlTransportError.KIND_OTHER)
    detail = dict(getattr(exc, "detail", {}) or {})
    if kind == EdlTransportError.KIND_NO_DEVICE:
        searched = detail.get("searched", "无匹配 USB 设备")
        return MCPError(
            ErrorCode.EDL_UNAVAILABLE,
            f"未检测到 9008/EDL 设备（{searched}）",
            hint="adb reboot edl 或厂商组合键进入；检查 USB Qualcomm HS-USB QDLoader 9008",
            evidence={"present": False, "searched": searched},
            level="L0",
            actionable="retryable",
        )
    if kind == EdlTransportError.KIND_PLATFORM:
        return MCPError(
            ErrorCode.TOOL_MISSING,
            "macOS 不支持 9008/EDL（用户决策 D1）",
            hint="macOS 无 /dev/bus/usb；本项目不实现 IOKit、不引入 libusb。请在 Windows/Linux 主机使用，"
            "或回退到系统 edl.py（需 libusb）",
            evidence={"platform": p, "reason": detail.get("reason", "platform_unsupported")},
            level="L0",
            actionable="blocker",
        )
    if kind == EdlTransportError.KIND_DRIVER:
        return MCPError(
            ErrorCode.TOOL_MISSING,
            "9008 设备已枚举，但驱动/传输不可用（驱动或权限前置缺失）",
            hint=driver_hint(p),
            evidence={"kind": kind, "detail": detail},
            level="L0",
            actionable="blocker",
        )
    if kind == EdlTransportError.KIND_PERMISSION:
        return MCPError(
            ErrorCode.TOOL_MISSING,
            "9008 设备存在，但访问被拒绝（权限不足）",
            hint=driver_hint(p),
            evidence={"kind": kind, "detail": detail},
            level="L0",
            actionable="blocker",
        )
    return MCPError(
        ErrorCode.TOOL_MISSING,
        f"EDL 传输不可用: {exc}",
        hint="检查驱动绑定与设备状态",
        evidence={"kind": kind, "detail": detail},
        level="L0",
        actionable="blocker",
    )


# ============================================================
# 平台分发：枚举 / 打开
# ============================================================
def enumerate_devices(config: Any = None, *, platform: Optional[str] = None) -> List[EdlDeviceInfo]:
    """枚举 9008 候选设备（按平台分发；macOS → KIND_PLATFORM）。"""
    p = platform or platform_name()
    ids = edl_usb_ids(config)
    if p == PLATFORM_DARWIN:
        raise EdlTransportError(
            EdlTransportError.KIND_PLATFORM,
            "macOS 无 /dev/bus/usb，本项目不实现 IOKit",
            detail={"platform": p},
        )
    if p == PLATFORM_WINDOWS:
        return _enumerate_windows(ids)
    if p == PLATFORM_LINUX:
        return _enumerate_linux(ids)
    raise EdlTransportError(
        EdlTransportError.KIND_PLATFORM,
        f"不支持的平台: {p}",
        detail={"platform": p},
    )


def open_device(dev: EdlDeviceInfo, config: Any = None, *, platform: Optional[str] = None) -> EdlDeviceIO:
    """打开 9008 设备并返回可用 I/O（按平台分发；macOS → KIND_PLATFORM）。"""
    p = platform or platform_name()
    if p == PLATFORM_DARWIN:
        raise EdlTransportError(
            EdlTransportError.KIND_PLATFORM,
            "macOS 无 /dev/bus/usb，本项目不实现 IOKit",
            detail={"platform": p},
        )
    if p == PLATFORM_WINDOWS:
        return _open_windows(dev, config)
    if p == PLATFORM_LINUX:
        return _open_linux(dev, config)
    raise EdlTransportError(
        EdlTransportError.KIND_PLATFORM,
        f"不支持的平台: {p}",
        detail={"platform": p},
    )


def probe_transport(dev: EdlDeviceInfo, config: Any = None, *, platform: Optional[str] = None) -> Tuple[str, bool, str]:
    """探测某设备的传输可用性：打开成功即关闭并报告传输类型；失败报告原因。

    返回 (transport, ok, reason)。edl_detect 据此区分「无依赖缺失」与「驱动/权限缺失」。
    """
    p = platform or platform_name()
    try:
        io = open_device(dev, config, platform=p)
    except EdlTransportError as exc:
        return TRANSPORT_NONE, False, f"{exc.kind}: {exc}"
    except Exception as exc:  # 防御：驱动/权限异常统一视为不可用
        return TRANSPORT_NONE, False, f"{type(exc).__name__}: {exc}"
    try:
        io.close()
    except Exception:
        pass
    if p == PLATFORM_WINDOWS:
        return TRANSPORT_WINUSB, True, ""
    if p == PLATFORM_LINUX:
        return TRANSPORT_USBFS, True, ""
    return TRANSPORT_NONE, True, ""


# ============================================================
# Linux 实现（/dev/bus/usb + os.ioctl(USBDEVFS_*)）
# ============================================================
def _ioc(direction: int, type_char: str, nr: int, size: int) -> int:
    """Linux _IOC 宏：_IOC(dir,type,nr,size) = (dir<<30)|(size<<16)|(ord(type)<<8)|nr。

    内核头 include/uapi/linux/usbdevice_fs.h；size 依赖指针宽度，用 ctypes.sizeof 动态算。
    """
    return (direction << 30) | (size << 16) | (ord(type_char) << 8) | nr


_IOC_NONE = 0
_IOC_WRITE = 1
_IOC_READ = 2
_IOC_RDWR = 3


class _UsbdevfsBulktransfer(ctypes.Structure):
    """struct usbdevfs_bulktransfer { u32 ep; u32 len; u32 timeout; void *data; }。

    注意：指针字段按 ctypes 对齐（64 位为 24 B，32 位为 16 B）；绝不用 struct.pack 硬拼。
    """

    _fields_ = [
        ("ep", ctypes.c_uint),
        ("len", ctypes.c_uint),
        ("timeout", ctypes.c_uint),
        ("data", ctypes.c_void_p),
    ]


class _UsbdevfsCtrltransfer(ctypes.Structure):
    """struct usbdevfs_ctrltransfer { u8 bt; u8 bq; u16 wv; u16 wi; u16 wl; u32 to; void *d; }。"""

    _fields_ = [
        ("bRequestType", ctypes.c_ubyte),
        ("bRequest", ctypes.c_ubyte),
        ("wValue", ctypes.c_ushort),
        ("wIndex", ctypes.c_ushort),
        ("wLength", ctypes.c_ushort),
        ("timeout", ctypes.c_uint),
        ("data", ctypes.c_void_p),
    ]


# ioctl 常量：用 _IOC + ctypes.sizeof 动态计算（禁止硬编码魔数，避免跨架构错）。
USBDEVFS_BULK = _ioc(_IOC_RDWR, "U", 2, ctypes.sizeof(_UsbdevfsBulktransfer))
USBDEVFS_CONTROL = _ioc(_IOC_RDWR, "U", 0, ctypes.sizeof(_UsbdevfsCtrltransfer))
USBDEVFS_CLAIMINTERFACE = _ioc(_IOC_READ, "U", 15, ctypes.sizeof(ctypes.c_uint))
USBDEVFS_RELEASEINTERFACE = _ioc(_IOC_READ, "U", 16, ctypes.sizeof(ctypes.c_uint))
USBDEVFS_CLEAR_HALT = _ioc(_IOC_READ, "U", 21, ctypes.sizeof(ctypes.c_uint))


def _enumerate_linux(ids: List[Tuple[int, int]]) -> List[EdlDeviceInfo]:
    """读 /sys/bus/usb/devices/*/{idVendor,idProduct,busnum,devnum,serial} 匹配 VID/PID。"""
    found: List[EdlDeviceInfo] = []
    sys_dir = "/sys/bus/usb/devices"
    if not os.path.isdir(sys_dir):
        raise EdlTransportError(
            EdlTransportError.KIND_DRIVER,
            "/sys/bus/usb 不存在（内核未启用 usbfs/USBDEVFS）",
            detail={"sysfs": sys_dir},
        )
    try:
        entries = sorted(os.listdir(sys_dir))
    except OSError as exc:
        raise EdlTransportError(
            EdlTransportError.KIND_PERMISSION,
            f"无法读取 {sys_dir}: {exc}",
            detail={"sysfs": sys_dir},
        ) from exc
    for entry in entries:
        base = os.path.join(sys_dir, entry)
        try:
            vid = int(_read_sys(os.path.join(base, "idVendor")), 16)
            pid = int(_read_sys(os.path.join(base, "idProduct")), 16)
        except (OSError, ValueError):
            continue
        if (vid, pid) not in ids:
            continue
        bus = _read_sys_opt(os.path.join(base, "busnum"))
        dev = _read_sys_opt(os.path.join(base, "devnum"))
        serial = _read_sys_opt(os.path.join(base, "serial"))
        found.append(
            EdlDeviceInfo(
                vid=vid,
                pid=pid,
                path=base,
                serial=serial,
                bus=int(bus) if bus.isdigit() else None,
                dev=int(dev) if dev.isdigit() else None,
            )
        )
    return found


def _read_sys(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        return handle.read().strip()


def _read_sys_opt(path: str) -> str:
    try:
        return _read_sys(path)
    except OSError:
        return ""


class _UsbfsDeviceIO(EdlDeviceIO):
    def __init__(self, dev: EdlDeviceInfo, config: Any = None) -> None:
        self._dev = dev
        self._fd: Optional[int] = None
        self._timeout = timeout_ms(config)

    def open(self) -> None:
        if self._dev.bus is None or self._dev.dev is None:
            raise EdlTransportError(
                EdlTransportError.KIND_DRIVER,
                "Linux 设备缺少 busnum/devnum（无法构造 /dev/bus/usb 路径）",
                detail={"path": self._dev.path},
            )
        path = f"/dev/bus/usb/{self._dev.bus:03d}/{self._dev.dev:03d}"
        if not os.path.exists(path):
            raise EdlTransportError(
                EdlTransportError.KIND_DRIVER,
                f"usbfs 节点不存在: {path}",
                detail={"node": path},
            )
        try:
            self._fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        except PermissionError as exc:
            raise EdlTransportError(
                EdlTransportError.KIND_PERMISSION,
                f"无权限打开 {path}: {exc}",
                detail={"node": path},
            ) from exc
        except OSError as exc:
            raise EdlTransportError(
                EdlTransportError.KIND_DRIVER,
                f"无法打开 {path}: {exc}",
                detail={"node": path},
            ) from exc
        try:
            os.ioctl(self._fd, USBDEVFS_CLAIMINTERFACE, ctypes.string_at(ctypes.addressof(ctypes.c_uint(0)), ctypes.sizeof(ctypes.c_uint)))
        except OSError as exc:
            self.close()
            raise EdlTransportError(
                EdlTransportError.KIND_DRIVER,
                f"USBDEVFS_CLAIMINTERFACE 失败: {exc}",
                detail={"node": path},
            ) from exc

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.ioctl(self._fd, USBDEVFS_RELEASEINTERFACE, ctypes.string_at(ctypes.addressof(ctypes.c_uint(0)), ctypes.sizeof(ctypes.c_uint)))
            except OSError:
                pass
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def control_transfer(
        self,
        request_type: int,
        request: int,
        value: int,
        index: int,
        data: Any,
        timeout_ms: Optional[int] = None,
    ) -> bytes:
        if isinstance(data, (bytes, bytearray)):
            buf = ctypes.create_string_buffer(bytes(data))
            wlen = len(buf)
        else:
            wlen = int(data)
            buf = ctypes.create_string_buffer(wlen)
        s = _UsbdevfsCtrltransfer(
            request_type & 0xFF,
            request & 0xFF,
            value & 0xFFFF,
            index & 0xFFFF,
            wlen & 0xFFFF,
            int(timeout_ms if timeout_ms is not None else self._timeout),
            ctypes.addressof(buf),
        )
        self._ioctl_struct(USBDEVFS_CONTROL, s)
        return buf.raw[:wlen]

    def bulk_read(self, endpoint: int, length: int, timeout_ms: Optional[int] = None) -> bytes:
        buf = ctypes.create_string_buffer(max(int(length), 1))
        s = _UsbdevfsBulktransfer(
            endpoint & 0xFF,
            len(buf),
            int(timeout_ms if timeout_ms is not None else self._timeout),
            ctypes.addressof(buf),
        )
        transferred = self._ioctl_struct(USBDEVFS_BULK, s)
        n = int(transferred or len(buf))
        return buf.raw[: min(n, len(buf))]

    def bulk_write(self, endpoint: int, data: bytes, timeout_ms: Optional[int] = None) -> int:
        payload = bytes(data)
        buf = ctypes.create_string_buffer(payload)
        s = _UsbdevfsBulktransfer(
            endpoint & 0xFF,
            len(buf),
            int(timeout_ms if timeout_ms is not None else self._timeout),
            ctypes.addressof(buf),
        )
        return int(self._ioctl_struct(USBDEVFS_BULK, s))

    def _ioctl_struct(self, request: int, struct_obj: ctypes.Structure) -> int:
        """发起带指针字段的 ioctl：把结构拷进可写 buffer，ioctl 后回读 len 字段。"""
        if self._fd is None:
            raise EdlTransportError(
                EdlTransportError.KIND_DRIVER,
                "设备未打开",
                detail={"path": self._dev.path},
            )
        blob = ctypes.create_string_buffer(ctypes.sizeof(struct_obj))
        ctypes.memmove(blob, ctypes.addressof(struct_obj), ctypes.sizeof(struct_obj))
        try:
            os.ioctl(self._fd, request, blob)
        except PermissionError as exc:
            raise EdlTransportError(
                EdlTransportError.KIND_PERMISSION,
                f"USBDEVFS ioctl 权限不足: {exc}",
                detail={"request": hex(request)},
            ) from exc
        except OSError as exc:
            raise EdlTransportError(
                EdlTransportError.KIND_DRIVER,
                f"USBDEVFS ioctl 失败: {exc}",
                detail={"request": hex(request)},
            ) from exc
        # 回读 len（偏移 4）以获得实际传输字节数。
        raw_len = bytes(blob[4:8])
        return int.from_bytes(raw_len, "little")


def _open_linux(dev: EdlDeviceInfo, config: Any = None) -> EdlDeviceIO:
    io = _UsbfsDeviceIO(dev, config)
    io.open()
    return io


# ============================================================
# Windows 实现（ctypes + SetupAPI + WinUsb，必须走 WinUsb_Initialize）
# ============================================================
# GUID_DEVINTERFACE_USB_DEVICE（Windows 标准常量，WDK）
_GUID_DEVINTERFACE_USB_DEVICE = "{A5DCBF10-6530-11D2-901F-00C04FB951ED}"

# SetupDi 标志
_DIGCF_PRESENT = 0x00000002
_DIGCF_ALLCLASSES = 0x00000004
_DIGCF_DEVICEINTERFACE = 0x00000010
# SPDRP_HARDWAREID = 1（设备注册表属性）
_SPDRP_HARDWAREID = 1


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("ClassGuid", _GUID),
        ("DevInst", ctypes.c_uint32),
        ("Reserved", ctypes.c_void_p),
    ]


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("InterfaceClassGuid", _GUID),
        ("Flags", ctypes.c_uint32),
        ("Reserved", ctypes.c_void_p),
    ]


class _SP_DEVICE_INTERFACE_DETAIL_DATA_W(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("DevicePath", ctypes.c_wchar * 1),
    ]


class _USB_INTERFACE_DESCRIPTOR(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_ubyte),
        ("bDescriptorType", ctypes.c_ubyte),
        ("bInterfaceNumber", ctypes.c_ubyte),
        ("bAlternateSetting", ctypes.c_ubyte),
        ("bNumEndpoints", ctypes.c_ubyte),
        ("bInterfaceClass", ctypes.c_ubyte),
        ("bInterfaceSubClass", ctypes.c_ubyte),
        ("bInterfaceProtocol", ctypes.c_ubyte),
        ("iInterface", ctypes.c_ubyte),
    ]


class _WINUSB_PIPE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PipeType", ctypes.c_ubyte),
        ("PipeId", ctypes.c_ubyte),
        ("MaximumPacketSize", ctypes.c_uint16),
        ("Interval", ctypes.c_ubyte),
    ]


class _WINUSB_SETUP_PACKET(ctypes.Structure):
    _fields_ = [
        ("RequestType", ctypes.c_ubyte),
        ("Request", ctypes.c_ubyte),
        ("Value", ctypes.c_uint16),
        ("Index", ctypes.c_uint16),
        ("Length", ctypes.c_uint16),
    ]


def _load_lib(name: str) -> Any:
    try:
        return ctypes.WinDLL(name)
    except OSError as exc:
        raise EdlTransportError(
            EdlTransportError.KIND_DRIVER,
            f"无法加载 {name}: {exc}",
            detail={"dll": name},
        ) from exc


def _setupapi() -> Any:
    lib = _load_lib("setupapi.dll")
    lib.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    lib.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(_GUID), ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32,
    ]
    lib.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    lib.SetupDiEnumDeviceInterfaces.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.c_uint32,
        ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
    ]
    lib.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA), ctypes.c_void_p,
        ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
    ]
    lib.SetupDiGetDeviceRegistryPropertyW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    return lib


def _parse_vid_pid_hwid(hwid: str) -> Optional[Tuple[int, int]]:
    """从硬件 ID（如 USB\\VID_05C6&PID_9008）解析 (vid, pid)。"""
    low = hwid.lower()
    vid = None
    pid = None
    if "vid_" in low:
        try:
            vid = int(low.split("vid_", 1)[1].split("&")[0], 16)
        except (ValueError, IndexError):
            vid = None
    if "pid_" in low:
        try:
            pid = int(low.split("pid_", 1)[1].split("&")[0], 16)
        except (ValueError, IndexError):
            pid = None
    if vid is None or pid is None:
        return None
    return (vid, pid)


def _enumerate_windows(ids: List[Tuple[int, int]]) -> List[EdlDeviceInfo]:
    """用 SetupAPI 设备接口集枚举（GUID_DEVINTERFACE_USB_DEVICE），按硬件 ID 匹配 VID/PID。"""
    try:
        setupapi = _setupapi()
    except EdlTransportError:
        raise
    guid = _guid_from_string(_GUID_DEVINTERFACE_USB_DEVICE)
    hdev = setupapi.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, _DIGCF_PRESENT | _DIGCF_DEVICEINTERFACE)
    if not hdev:
        # 无任何 USB 接口设备（系统异常）→ 视为驱动不可用，不当作「无设备」。
        raise EdlTransportError(
            EdlTransportError.KIND_DRIVER,
            "SetupDiGetClassDevsW 无接口设备集（setupapi 调用失败）",
            detail={"flags": hex(_DIGCF_PRESENT | _DIGCF_DEVICEINTERFACE)},
        )
    found: List[EdlDeviceInfo] = []
    try:
        index = 0
        while True:
            iface = _SP_DEVICE_INTERFACE_DATA()
            iface.cbSize = ctypes.sizeof(_SP_DEVICE_INTERFACE_DATA)
            if not setupapi.SetupDiEnumDeviceInterfaces(hdev, None, ctypes.byref(guid), index, ctypes.byref(iface)):
                break
            index += 1
            # 取接口详细路径（CreateFile 用）；先取所需尺寸。
            required = ctypes.c_uint32(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(iface), None, 0, ctypes.byref(required), None)
            size = int(required.value)
            if size <= 0:
                continue
            # 用足够大的缓冲；cbSize 置为 DETAIL_DATA 结构头。
            detail_buf = ctypes.create_string_buffer(size)
            detail = ctypes.cast(detail_buf, ctypes.POINTER(_SP_DEVICE_INTERFACE_DETAIL_DATA_W)).contents
            detail.cbSize = ctypes.sizeof(_SP_DEVICE_INTERFACE_DETAIL_DATA_W)
            devinfo = _SP_DEVINFO_DATA()
            devinfo.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
            ok = setupapi.SetupDiGetDeviceInterfaceDetailW(
                hdev, ctypes.byref(iface), ctypes.cast(detail_buf, ctypes.c_void_p),
                size, ctypes.byref(required), ctypes.byref(devinfo),
            )
            if not ok:
                continue
            # DevicePath 是灵活数组（WCHAR[1]）——须用 c_wchar_p 从 cbSize 偏移读完整路径。
            path_ptr = ctypes.cast(ctypes.addressof(detail_buf) + detail.cbSize, ctypes.c_wchar_p)
            path = path_ptr.value or ""
            # 读硬件 ID → VID/PID。
            hwid = _read_registry_prop(setupapi, hdev, devinfo, _SPDRP_HARDWAREID)
            parsed = _parse_vid_pid_hwid(hwid)
            if parsed is None or parsed not in ids:
                continue
            serial = _serial_from_path(path)
            found.append(EdlDeviceInfo(vid=parsed[0], pid=parsed[1], path=path, serial=serial))
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)
    return found


def _read_registry_prop(setupapi: Any, hdev: Any, devinfo: _SP_DEVINFO_DATA, prop: int) -> str:
    regtype = ctypes.c_uint32(0)
    required = ctypes.c_uint32(0)
    ok = setupapi.SetupDiGetDeviceRegistryPropertyW(
        hdev, ctypes.byref(devinfo), prop, ctypes.byref(regtype), None, 0, ctypes.byref(required),
    )
    size = int(required.value)
    if size <= 0:
        return ""
    buf = ctypes.create_string_buffer(size)
    ok = setupapi.SetupDiGetDeviceRegistryPropertyW(
        hdev, ctypes.byref(devinfo), prop, ctypes.byref(regtype), buf, size, ctypes.byref(required),
    )
    if not ok:
        return ""
    raw = buf.raw[: size]
    # 注册表字符串为 UTF-16LE 多字符串（\0 结尾，可能多条）。
    text = raw.decode("utf-16-le", errors="replace").rstrip("\x00")
    return text.split("\x00")[0] if text else ""


def _serial_from_path(path: str) -> str:
    """从设备路径提取序列号（\\?\\usb#vid_xxxx&pid_xxxx#<serial>#...）。"""
    parts = path.split("#")
    if len(parts) >= 3:
        return parts[2]
    return ""


def _guid_from_string(text: str) -> _GUID:
    """把 "{XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX}" 解析为 _GUID。"""
    import re

    match = re.match(r"\s*\{?([0-9a-fA-F]{8})-([0-9a-fA-F]{4})-([0-9a-fA-F]{4})-([0-9a-fA-F]{4})-([0-9a-fA-F]{12})\}?", text)
    if not match:
        raise EdlTransportError(
            EdlTransportError.KIND_DRIVER,
            f"非法 GUID: {text}",
            detail={"guid": text},
        )
    parts = [int(x, 16) for x in match.groups()]
    data4 = (ctypes.c_ubyte * 8)()
    for i in range(8):
        data4[i] = (parts[4] >> (8 * (7 - i))) & 0xFF
    return _GUID(parts[0], parts[1], parts[2], data4)


def _winusb() -> Any:
    lib = _load_lib("winusb.dll")
    lib.WinUsb_Initialize.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.WinUsb_Initialize.restype = ctypes.c_int
    lib.WinUsb_Free.argtypes = [ctypes.c_void_p]
    lib.WinUsb_Free.restype = ctypes.c_int
    lib.WinUsb_QueryInterfaceSettings.argtypes = [
        ctypes.c_void_p, ctypes.c_ubyte, ctypes.POINTER(_USB_INTERFACE_DESCRIPTOR),
    ]
    lib.WinUsb_QueryInterfaceSettings.restype = ctypes.c_int
    lib.WinUsb_QueryPipe.argtypes = [
        ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_ubyte, ctypes.POINTER(_WINUSB_PIPE_INFORMATION),
    ]
    lib.WinUsb_QueryPipe.restype = ctypes.c_int
    lib.WinUsb_ReadPipe.argtypes = [
        ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
    ]
    lib.WinUsb_ReadPipe.restype = ctypes.c_int
    lib.WinUsb_WritePipe.argtypes = [
        ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
    ]
    lib.WinUsb_WritePipe.restype = ctypes.c_int
    lib.WinUsb_ControlTransfer.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_WINUSB_SETUP_PACKET), ctypes.c_void_p,
        ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
    ]
    lib.WinUsb_ControlTransfer.restype = ctypes.c_int
    return lib


def _kernel32() -> Any:
    lib = _load_lib("kernel32.dll")
    lib.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    lib.CreateFileW.restype = ctypes.c_void_p
    lib.CloseHandle.argtypes = [ctypes.c_void_p]
    lib.CloseHandle.restype = ctypes.c_int
    return lib


class _WinUsbDeviceIO(EdlDeviceIO):
    """WinUSB 绑定设备的 I/O（必须走 WinUsb_Initialize；旧 WinUsb_GetDeviceHandle 已弃用）。"""

    def __init__(self, dev: EdlDeviceInfo, config: Any = None) -> None:
        self._dev = dev
        self._timeout = timeout_ms(config)
        self._hdev: Optional[int] = None
        self._hwinusb: Optional[int] = None
        self._bulk_in: int = 0x81
        self._bulk_out: int = 0x01

    def open(self) -> None:
        if not self._dev.path:
            raise EdlTransportError(
                EdlTransportError.KIND_DRIVER,
                "Windows 设备缺少接口路径",
                detail={"vid": hex(self._dev.vid), "pid": hex(self._dev.pid)},
            )
        kernel32 = _kernel32()
        winusb = _winusb()
        # CreateFile：FILE_SHARE_READ|WRITE，OPEN_EXISTING，FILE_FLAG_OVERLAPPED。
        handle = kernel32.CreateFileW(
            self._dev.path,
            0xC0000000,  # GENERIC_READ|GENERIC_WRITE
            0x3,  # FILE_SHARE_READ|FILE_SHARE_WRITE
            None,
            3,  # OPEN_EXISTING
            0x40000000,  # FILE_FLAG_OVERLAPPED
            None,
        )
        if handle is None or handle == ctypes.c_void_p(-1).value:
            raise EdlTransportError(
                EdlTransportError.KIND_DRIVER,
                "CreateFileW 打开 WinUSB 设备失败（可能未绑定 WinUSB 驱动）",
                detail={"path": self._dev.path},
            )
        self._hdev = handle
        winusb_handle = ctypes.c_void_p()
        if not winusb.WinUsb_Initialize(handle, ctypes.byref(winusb_handle)):
            err = ctypes.GetLastError()
            kernel32.CloseHandle(handle)
            self._hdev = None
            raise EdlTransportError(
                EdlTransportError.KIND_DRIVER,
                "WinUsb_Initialize 失败（设备未绑定 WinUSB/libusbK 驱动）",
                detail={"path": self._dev.path, "win32Error": err},
            )
        self._hwinusb = winusb_handle.value
        # 查询接口 0 的端点，取 bulk IN/OUT。
        self._query_pipes(winusb)

    def _query_pipes(self, winusb: Any) -> None:
        iface = _USB_INTERFACE_DESCRIPTOR()
        if not winusb.WinUsb_QueryInterfaceSettings(self._hwinusb, 0, ctypes.byref(iface)):
            return
        for idx in range(iface.bNumEndpoints):
            pipe = _WINUSB_PIPE_INFORMATION()
            if not winusb.WinUsb_QueryPipe(self._hwinusb, 0, idx, ctypes.byref(pipe)):
                continue
            if pipe.PipeId & 0x80:
                self._bulk_in = pipe.PipeId
            else:
                self._bulk_out = pipe.PipeId

    def close(self) -> None:
        if self._hwinusb is not None:
            try:
                _winusb().WinUsb_Free(self._hwinusb)
            except Exception:
                pass
            self._hwinusb = None
        if self._hdev is not None:
            try:
                _kernel32().CloseHandle(self._hdev)
            except Exception:
                pass
            self._hdev = None

    def control_transfer(
        self,
        request_type: int,
        request: int,
        value: int,
        index: int,
        data: Any,
        timeout_ms: Optional[int] = None,
    ) -> bytes:
        if isinstance(data, (bytes, bytearray)):
            payload = bytes(data)
            wlen = len(payload)
            buf = ctypes.create_string_buffer(payload) if wlen else ctypes.create_string_buffer(1)
        else:
            wlen = int(data)
            buf = ctypes.create_string_buffer(max(wlen, 1))
        pkt = _WINUSB_SETUP_PACKET(request_type & 0xFF, request & 0xFF, value & 0xFFFF, index & 0xFFFF, wlen & 0xFFFF)
        transferred = ctypes.c_uint32(0)
        winusb = _winusb()
        ok = winusb.WinUsb_ControlTransfer(
            self._hwinusb, ctypes.byref(pkt), ctypes.cast(buf, ctypes.c_void_p),
            wlen, ctypes.byref(transferred), None,
        )
        if not ok:
            raise EdlTransportError(
                EdlTransportError.KIND_OTHER,
                "WinUsb_ControlTransfer 失败",
                detail={"win32Error": ctypes.GetLastError(), "requestType": request_type, "request": request},
            )
        return buf.raw[: transferred.value]

    def bulk_read(self, endpoint: int, length: int, timeout_ms: Optional[int] = None) -> bytes:
        length = max(int(length), 1)
        buf = ctypes.create_string_buffer(length)
        transferred = ctypes.c_uint32(0)
        winusb = _winusb()
        ok = winusb.WinUsb_ReadPipe(
            self._hwinusb, endpoint & 0xFF, ctypes.cast(buf, ctypes.c_void_p),
            length, ctypes.byref(transferred), None,
        )
        if not ok:
            raise EdlTransportError(
                EdlTransportError.KIND_OTHER,
                "WinUsb_ReadPipe 失败",
                detail={"win32Error": ctypes.GetLastError(), "endpoint": endpoint & 0xFF},
            )
        return buf.raw[: transferred.value]

    def bulk_write(self, endpoint: int, data: bytes, timeout_ms: Optional[int] = None) -> int:
        payload = bytes(data)
        if not payload:
            return 0
        buf = ctypes.create_string_buffer(payload)
        transferred = ctypes.c_uint32(0)
        winusb = _winusb()
        ok = winusb.WinUsb_WritePipe(
            self._hwinusb, endpoint & 0xFF, ctypes.cast(buf, ctypes.c_void_p),
            len(payload), ctypes.byref(transferred), None,
        )
        if not ok:
            raise EdlTransportError(
                EdlTransportError.KIND_OTHER,
                "WinUsb_WritePipe 失败",
                detail={"win32Error": ctypes.GetLastError(), "endpoint": endpoint & 0xFF},
            )
        return transferred.value


def _open_windows(dev: EdlDeviceInfo, config: Any = None) -> EdlDeviceIO:
    io = _WinUsbDeviceIO(dev, config)
    io.open()
    return io
