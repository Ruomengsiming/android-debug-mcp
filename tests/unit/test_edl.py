"""test_edl.py —— EDL/9008 工具族（§2.9）门控/错误码路径单测（无 9008 硬件，本机直跑）。

覆盖（任务要求）：
- L4 默认零执行（硬开关未开 → NOT_AUTHORIZED，且不触发任何设备 I/O）。
- firehose 未加载 → LEVEL_UPGRADE_REQUIRED + actionable=needs_firehose。
- macOS → TOOL_MISSING（用户决策 D1）。
- confirmToken 缺失（无令牌仅返回 plan，不执行）/ 过期 / 无效 → NOT_AUTHORIZED。
- firehose 与 emmc/ufs 不匹配 → INVALID_ARG。
- edl_detect 无设备 → EDL_UNAVAILABLE（present=false，retryable，§16 文案）。
- sahara chipinfo 解析（注入假传输的字节流）+ emmcOrUfs="unknown"。
- Linux USBDEVFS_BULK 用 _IOC + ctypes.sizeof 动态计算（不硬编码魔数）。
"""

import atexit
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config as configmod
from android_debug_mcp import edl_transport as et
from android_debug_mcp.edl_protocol import sahara_read_chipinfo
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.policy import PolicyEngine
from android_debug_mcp.tools.edl import (
    edl_backup_full,
    edl_chipinfo,
    edl_detect,
    edl_erase_partition,
    edl_partition_list,
    edl_partition_write,
    edl_upload_firehose,
)


class StubConfig:
    """测试配置桩：覆盖指定键，其余回退 config 模块默认值。"""

    def __init__(self, **overrides):
        self._o = overrides

    def get_policy(self, key):
        if key in self._o:
            return self._o[key]
        bare = key.split(".")[-1]
        if bare in self._o:
            return self._o[bare]
        return configmod.get_policy(key)


_AUTH_FILES: list = []


def _tmp_auth() -> str:
    f = tempfile.NamedTemporaryFile(delete=False, suffix=".auth")
    f.write(b"auth")
    f.close()
    _AUTH_FILES.append(f.name)
    return f.name


class FakeIO:
    """假设备 I/O：bulk_read 从队列取字节；空则返回 default_read（供 firehose 响应）。"""

    def __init__(self, read_queue=b"", default_read=b""):
        self._read = bytearray(read_queue)
        self._default = bytes(default_read)
        self.sent = []

    def bulk_read(self, endpoint, length, timeout_ms=None):
        if self._read:
            chunk = bytes(self._read[:length])
            del self._read[:length]
            return chunk
        return self._default[:length]

    def bulk_write(self, endpoint, data, timeout_ms=None):
        self.sent.append(bytes(data))
        return len(data)

    def control_transfer(self, *a, **k):
        return b""

    def close(self):
        pass


class FakeCtx:
    def __init__(self, cfg, policy=None, session=None):
        self.config = cfg
        self.policy = policy
        self.edl_session = session


def make_dev(vid=0x05C6, pid=0x9008, serial="S1"):
    return et.EdlDeviceInfo(vid=vid, pid=pid, serial=serial, path="//?/usb#fake")


class TestDetect(unittest.TestCase):
    def test_no_device_edl_unavailable(self):
        cfg = StubConfig()
        session = et.EdlSession(config=cfg, enumerate_fn=lambda config=None: [])
        ctx = FakeCtx(cfg, None, session)
        with self.assertRaises(MCPError) as cm:
            edl_detect({}, ctx)
        e = cm.exception
        self.assertEqual(e.code, ErrorCode.EDL_UNAVAILABLE)
        self.assertEqual(e.actionable, "retryable")
        self.assertEqual(e.evidence.get("present"), False)
        self.assertIn("adb reboot edl", e.hint)
        self.assertIn("QDLoader 9008", e.hint)

    def test_present_winusb(self):
        cfg = StubConfig()
        dev = make_dev()
        session = et.EdlSession(
            config=cfg,
            enumerate_fn=lambda config=None: [dev],
            probe_fn=lambda dev, config=None: (et.TRANSPORT_WINUSB, True, ""),
        )
        ctx = FakeCtx(cfg, None, session)
        res = edl_detect({}, ctx)
        self.assertIs(res["present"], True)
        self.assertEqual(res["devices"][0]["transport"], "winusb")
        self.assertEqual(res["devices"][0]["usbId"], {"vid": "0x05c6", "pid": "0x9008"})

    def test_driver_missing_tool_missing(self):
        cfg = StubConfig()
        dev = make_dev()
        session = et.EdlSession(
            config=cfg,
            enumerate_fn=lambda config=None: [dev],
            probe_fn=lambda dev, config=None: (et.TRANSPORT_NONE, False, "WinUsb_Initialize failed"),
        )
        ctx = FakeCtx(cfg, None, session)
        with self.assertRaises(MCPError) as cm:
            edl_detect({}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.TOOL_MISSING)
        # 驱动/权限前置缺失（区别于「无依赖缺失」）。
        self.assertIn("驱动", cm.exception.message)
        # hint 按平台给出安装/权限指引（Windows→Zadig，POSIX→udev 规则）。
        if sys.platform.startswith("win"):
            self.assertIn("Zadig", cm.exception.hint)
        else:
            self.assertIn("udev", cm.exception.hint)

    def test_macos_tool_missing(self):
        cfg = StubConfig()
        session = et.EdlSession(
            config=cfg,
            enumerate_fn=lambda config=None: (_ for _ in ()).throw(
                et.EdlTransportError(et.EdlTransportError.KIND_PLATFORM, "mac 无 /dev/bus/usb")
            ),
        )
        ctx = FakeCtx(cfg, None, session)
        with self.assertRaises(MCPError) as cm:
            edl_detect({}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.TOOL_MISSING)
        self.assertIn("macOS", cm.exception.hint)
        self.assertEqual(cm.exception.actionable, "blocker")


class TestChipinfo(unittest.TestCase):
    def test_no_device_edl_unavailable(self):
        cfg = StubConfig()
        session = et.EdlSession(config=cfg, enumerate_fn=lambda config=None: [])
        ctx = FakeCtx(cfg, None, session)
        with self.assertRaises(MCPError) as cm:
            edl_chipinfo({}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.EDL_UNAVAILABLE)

    def test_sahara_chipinfo_parsed_emmc_unknown(self):
        cfg = StubConfig()
        dev = make_dev()
        io = FakeIO(read_queue=_chipinfo_stream())
        session = et.EdlSession(
            config=cfg,
            enumerate_fn=lambda config=None: [dev],
            open_fn=lambda dev, config=None: io,
        )
        ctx = FakeCtx(cfg, None, session)
        res = edl_chipinfo({}, ctx)
        self.assertEqual(res["chipId"], 0xABCDE)
        self.assertEqual(res["elementId"], 0x1234)
        self.assertEqual(res["serial"], "SERIAL1234")
        self.assertEqual(res["swVersion"], "SBL1.0")
        # sahara 无法判定 emmc/ufs → unknown（不硬编码）。
        self.assertEqual(res["emmcOrUfs"], "unknown")


class TestPartitionList(unittest.TestCase):
    def test_needs_firehose(self):
        cfg = StubConfig()
        session = et.EdlSession(config=cfg, enumerate_fn=lambda config=None: [])
        ctx = FakeCtx(cfg, None, session)
        with self.assertRaises(MCPError) as cm:
            edl_partition_list({}, ctx)
        e = cm.exception
        self.assertEqual(e.code, ErrorCode.LEVEL_UPGRADE_REQUIRED)
        self.assertEqual(e.actionable, "needs_firehose")
        self.assertEqual(e.evidence.get("reason"), "firehose_not_loaded")


class TestBackupFull(unittest.TestCase):
    def test_needs_firehose(self):
        cfg = StubConfig()
        session = et.EdlSession(config=cfg, enumerate_fn=lambda config=None: [])
        ctx = FakeCtx(cfg, None, session)
        with self.assertRaises(MCPError) as cm:
            edl_backup_full({"localPath": "."}, ctx)
        e = cm.exception
        self.assertEqual(e.code, ErrorCode.LEVEL_UPGRADE_REQUIRED)
        self.assertEqual(e.actionable, "needs_firehose")


class TestL4ZeroExecution(unittest.TestCase):
    """硬开关未开 → NOT_AUTHORIZED，且零执行（open_fn 不被调用、无设备 I/O）。"""

    def _write_ctx(self, *, hard_switch=False, backup_done=True, auth_file=""):
        cfg = StubConfig(l4_hard_switch=hard_switch, auth_file=auth_file)
        policy = PolicyEngine(cfg)
        opened = {"called": False}

        def open_fn(dev, config=None):
            opened["called"] = True
            return FakeIO()

        session = et.EdlSession(
            config=cfg,
            enumerate_fn=lambda config=None: [make_dev()],
            open_fn=open_fn,
        )
        session.firehose_loaded = True
        session.backup_done = backup_done
        session.partitions = [{"name": "boot", "startSector": 0, "sizeSectors": 100, "type": "x"}]
        session.chipinfo = {"emmcOrUfs": "emmc", "chipId": 1}
        ctx = FakeCtx(cfg, policy, session)
        return ctx, opened

    def test_upload_firehose_not_authorized_zero_io(self):
        ctx, opened = self._write_ctx(hard_switch=False)
        with tempfile.NamedTemporaryFile(suffix=".elf", delete=False) as f:
            f.write(b"fake-loader")
            path = f.name
        try:
            with self.assertRaises(MCPError) as cm:
                edl_upload_firehose({"firehosePath": path, "confirmToken": "tok"}, ctx)
            self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)
            self.assertEqual(cm.exception.level, "L4")
            self.assertFalse(opened["called"])  # 零执行：未打开设备
        finally:
            os.unlink(path)

    def test_partition_write_not_authorized_zero_io(self):
        ctx, opened = self._write_ctx(hard_switch=False)
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            f.write(b"0123456789")
            path = f.name
        try:
            with self.assertRaises(MCPError) as cm:
                edl_partition_write({"partition": "boot", "image": path, "verifyAfter": False}, ctx)
            self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)
            self.assertFalse(opened["called"])
        finally:
            os.unlink(path)

    def test_erase_partition_not_authorized_zero_io(self):
        ctx, opened = self._write_ctx(hard_switch=False)
        with self.assertRaises(MCPError) as cm:
            edl_erase_partition({"partition": "boot"}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)
        self.assertFalse(opened["called"])

    def test_l4_backup_missing_backup_required(self):
        ctx, opened = self._write_ctx(hard_switch=True, backup_done=False, auth_file=_tmp_auth())
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            f.write(b"0123456789")
            path = f.name
        try:
            with self.assertRaises(MCPError) as cm:
                edl_partition_write({"partition": "boot", "image": path, "verifyAfter": False}, ctx)
            self.assertEqual(cm.exception.code, ErrorCode.BACKUP_REQUIRED)
            self.assertFalse(opened["called"])
        finally:
            os.unlink(path)


class TestConfirmToken(unittest.TestCase):
    def _write_ctx(self, now_holder):
        cfg = StubConfig(l4_hard_switch=True, auth_file=_tmp_auth())
        policy = PolicyEngine(cfg, now=lambda: now_holder[0])
        session = et.EdlSession(
            config=cfg,
            enumerate_fn=lambda config=None: [make_dev()],
            open_fn=lambda dev, config=None: FakeIO(default_read=b'<data><response status="ok"/></data>'),
        )
        session.firehose_loaded = True
        session.backup_done = True
        session.partitions = [{"name": "boot", "startSector": 0, "sizeSectors": 100, "type": "x"}]
        ctx = FakeCtx(cfg, policy, session)
        return ctx

    def test_missing_token_returns_plan_only(self):
        ctx = self._write_ctx([1000.0])
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            f.write(b"0123456789")
            path = f.name
        try:
            res = edl_partition_write({"partition": "boot", "image": path, "verifyAfter": False}, ctx)
            self.assertEqual(res.get("executed"), False)
            self.assertTrue(res.get("confirm_required"))
            self.assertIn("confirmToken", res)
            self.assertEqual(res.get("level"), "L4")
        finally:
            os.unlink(path)

    def test_invalid_token_not_authorized(self):
        ctx = self._write_ctx([1000.0])
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            f.write(b"0123456789")
            path = f.name
        try:
            with self.assertRaises(MCPError) as cm:
                edl_partition_write(
                    {"partition": "boot", "image": path, "verifyAfter": False, "confirmToken": "deadbeef"}, ctx
                )
            self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)
        finally:
            os.unlink(path)

    def test_expired_token_not_authorized(self):
        now = [1000.0]
        ctx = self._write_ctx(now)
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            f.write(b"0123456789")
            path = f.name
        try:
            # 先发一个有效令牌（plan 路径）。
            plan = edl_partition_write({"partition": "boot", "image": path, "verifyAfter": False}, ctx)
            token = plan["confirmToken"]
            now[0] += 61.0  # TTL=60s，已过期
            with self.assertRaises(MCPError) as cm:
                edl_partition_write(
                    {"partition": "boot", "image": path, "verifyAfter": False, "confirmToken": token}, ctx
                )
            self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)
            self.assertIn("过期", cm.exception.message)
        finally:
            os.unlink(path)

    def test_valid_token_executes(self):
        ctx = self._write_ctx([1000.0])
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            f.write(b"0123456789")
            path = f.name
        try:
            plan = edl_partition_write({"partition": "boot", "image": path, "verifyAfter": False}, ctx)
            token = plan["confirmToken"]
            res = edl_partition_write(
                {"partition": "boot", "image": path, "verifyAfter": False, "confirmToken": token}, ctx
            )
            self.assertEqual(res["partition"], "boot")
            self.assertEqual(res["bytes"], 10)
            self.assertEqual(res["verified"], False)  # verifyAfter 未支持，不冒充已验证
        finally:
            os.unlink(path)


class TestMismatch(unittest.TestCase):
    def test_firehose_emmc_ufs_mismatch_invalid_arg(self):
        cfg = StubConfig()
        session = et.EdlSession(config=cfg, enumerate_fn=lambda config=None: [make_dev()])
        session.chipinfo = {"emmcOrUfs": "emmc", "chipId": 1}
        ctx = FakeCtx(cfg, None, session)
        with tempfile.NamedTemporaryFile(prefix="prog_ufs_firehose_ddr", suffix=".elf", delete=False) as f:
            f.write(b"fake")
            path = f.name
        try:
            with self.assertRaises(MCPError) as cm:
                edl_upload_firehose({"firehosePath": path}, ctx)
            self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)
            self.assertIn("不匹配", cm.exception.message)
        finally:
            os.unlink(path)

    def test_cannot_determine_programmer_invalid_arg(self):
        cfg = StubConfig()
        session = et.EdlSession(config=cfg, enumerate_fn=lambda config=None: [make_dev()])
        session.chipinfo = {"emmcOrUfs": "unknown"}
        ctx = FakeCtx(cfg, None, session)
        with tempfile.NamedTemporaryFile(prefix="firehose", suffix=".elf", delete=False) as f:
            f.write(b"fake")
            path = f.name
        try:
            with self.assertRaises(MCPError) as cm:
                edl_upload_firehose({"firehosePath": path}, ctx)
            self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)
        finally:
            os.unlink(path)


class TestVerifyAfterUnsupported(unittest.TestCase):
    def test_write_verify_after_unsupported(self):
        cfg = StubConfig()
        session = et.EdlSession(config=cfg, enumerate_fn=lambda config=None: [make_dev()])
        session.firehose_loaded = True
        session.partitions = [{"name": "boot", "startSector": 0, "sizeSectors": 100, "type": "x"}]
        ctx = FakeCtx(cfg, None, session)
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            f.write(b"0123456789")
            path = f.name
        try:
            with self.assertRaises(MCPError) as cm:
                edl_partition_write({"partition": "boot", "image": path, "verifyAfter": True}, ctx)
            self.assertEqual(cm.exception.code, ErrorCode.UNSUPPORTED)
        finally:
            os.unlink(path)


class TestLinuxIoctlSizing(unittest.TestCase):
    def test_bulk_uses_ioc_and_ctypes_sizeof(self):
        # 不硬编码魔数：_IOC + ctypes.sizeof 动态算。
        expected = et._ioc(et._IOC_RDWR, "U", 2, et.ctypes.sizeof(et._UsbdevfsBulktransfer))
        self.assertEqual(et.USBDEVFS_BULK, expected)
        self.assertEqual(et.USBDEVFS_CONTROL, et._ioc(et._IOC_RDWR, "U", 0, et.ctypes.sizeof(et._UsbdevfsCtrltransfer)))
        self.assertEqual(et.USBDEVFS_CLAIMINTERFACE, et._ioc(et._IOC_READ, "U", 15, et.ctypes.sizeof(et.ctypes.c_uint)))
        # x86_64 上 bulktransfer 因指针对齐为 24 字节（不是 20——硬编码会跨架构错）。
        if et.ctypes.sizeof(et.ctypes.c_void_p) == 8:
            self.assertEqual(et.ctypes.sizeof(et._UsbdevfsBulktransfer), 24)
            self.assertEqual(et.USBDEVFS_BULK, 0xC0185502)
        else:
            self.assertEqual(et.ctypes.sizeof(et._UsbdevfsBulktransfer), 16)


class TestEraseNeedsFirehose(unittest.TestCase):
    def test_erase_without_firehose(self):
        cfg = StubConfig()
        session = et.EdlSession(config=cfg, enumerate_fn=lambda config=None: [])
        ctx = FakeCtx(cfg, None, session)
        with self.assertRaises(MCPError) as cm:
            edl_erase_partition({"partition": "boot"}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.LEVEL_UPGRADE_REQUIRED)
        self.assertEqual(cm.exception.actionable, "needs_firehose")
        self.assertEqual(cm.exception.level, "L4")


class TestPartitionValidation(unittest.TestCase):
    def test_image_larger_than_partition(self):
        cfg = StubConfig()
        session = et.EdlSession(config=cfg, enumerate_fn=lambda config=None: [make_dev()])
        session.firehose_loaded = True
        session.partitions = [{"name": "boot", "startSector": 0, "sizeSectors": 1, "type": "x"}]
        ctx = FakeCtx(cfg, None, session)
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            f.write(b"\x00" * 1024)  # 1KiB > 1 扇区（512B）
            path = f.name
        try:
            with self.assertRaises(MCPError) as cm:
                edl_partition_write({"partition": "boot", "image": path, "verifyAfter": False}, ctx)
            self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)
        finally:
            os.unlink(path)


def _chipinfo_stream() -> bytes:
    """构造 sahara chipinfo 读取序列（HELLO_REQ + 3×EXECUTE_RSP+data）。"""
    hello = struct.pack("<II10I", 0x1, 0x30, 2, 1, 0x40, 0, 0, 0, 0, 0, 0, 0)
    serial = b"SERIAL1234"
    hw = struct.pack("<II", 0xABCDE, 0x1234)
    sbl = b"SBL1.0\x00"

    def exec_rsp(data_len):
        return struct.pack("<IIII", 0xE, 0x10, 0, data_len)

    return hello + exec_rsp(len(serial)) + serial + exec_rsp(len(hw)) + hw + exec_rsp(len(sbl)) + sbl


if __name__ == "__main__":
    unittest.main()


def _cleanup_auth() -> None:
    for path in _AUTH_FILES:
        try:
            os.unlink(path)
        except OSError:
            pass
    _AUTH_FILES.clear()


atexit.register(_cleanup_auth)
