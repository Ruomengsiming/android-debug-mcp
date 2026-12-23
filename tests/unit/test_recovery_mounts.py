"""test_recovery_mounts.py —— 功能③ recovery_mounts（L0 只读）单测。

覆盖：
- 注册：L0、readOnlyHint、无确认令牌（仅 serial 参数）、紧邻 device_mounts。
- 域闸：仅 recovery 可用；system 域 → WRONG_MODE + 明确 hint「system 域用 device_mounts」；
  设备不在 adb 域（fastboot/edl/未连接）→ WRONG_MODE（不假装成功）。
- 解析 /proc/self/mountinfo（复用 device_mounts 的 _parse_mountinfo）→ 挂载表 + known 视图。
- known 含 data/cache/system/vendor/boot/recovery/persist，每项 {mounted, fstype}；
  未出现在 mountinfo → mounted:false + fstype:null（如实）。
- data.decrypted = data.mounted（派生判定，非独立探针；挂真文件系统即视为可用/已解密）。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.exec import ExecResult
from android_debug_mcp.registry import ToolContext
from android_debug_mcp.server import build_context
from android_debug_mcp.tools import device

_MOUNTINFO_DECRYPTED = """\
1 0 0:1 / / rw,seclabel - tmpfs tmpfs rw
2 1 0:23 / /system ro,seclabel - ext4 /dev/block/sda14 ro
3 1 0:24 / /vendor ro,seclabel - ext4 /dev/block/sda15 ro
4 1 0:25 / /cache rw,seclabel - ext4 /dev/block/sda16 rw
5 1 0:26 / /data rw,seclabel - f2fs /dev/block/sda17 rw
"""

_MOUNTINFO_NO_DATA = """\
1 0 0:1 / / rw,seclabel - tmpfs tmpfs rw
2 1 0:23 / /system ro,seclabel - ext4 /dev/block/sda14 ro
"""


class FakeCfg:
    def get_policy(self, key):
        return 2000


class FakeTransport:
    def __init__(self, mode="recovery", mountinfo=_MOUNTINFO_DECRYPTED, exit_code=0, status_error=None):
        self._mode = mode
        self._mountinfo = mountinfo
        self._exit_code = exit_code
        self._status_error = status_error
        self.adb_calls = []

    def device_status(self, serial=None):
        if self._status_error is not None:
            raise self._status_error
        return {"serial": serial or "S1", "mode": self._mode,
                "modeEvidence": {"adbTransport": self._mode}}

    def run_adb(self, args, *, timeout_ms=None):
        self.adb_calls.append(list(args))
        if self._exit_code != 0:
            return ExecResult(self._exit_code, "", "Permission denied")
        return ExecResult(0, self._mountinfo, "")


def _ctx(transport=None):
    return ToolContext(config=FakeCfg(), transport=transport or FakeTransport(),
                       exec=None, state=None, policy=None)


class TestRecoveryMountsRegister(unittest.TestCase):
    def test_registered_l0_readonly(self):
        registry, _ = build_context()
        tool = registry.get("recovery_mounts")
        self.assertIsNotNone(tool)
        self.assertEqual(tool.risk_level, "L0")
        self.assertTrue(tool.annotations.get("readOnlyHint"))
        self.assertFalse(tool.annotations.get("destructiveHint"))
        # L0 只读，无确认令牌；仅 serial 参数。
        self.assertEqual(set(tool.input_schema["properties"]), {"serial"})
        self.assertNotIn("confirmToken", tool.input_schema["properties"])

    def test_domain_gate_system_hint_points_to_device_mounts(self):
        t = FakeTransport(mode="system")
        with self.assertRaises(MCPError) as cm:
            device.recovery_mounts({}, _ctx(t))
        self.assertEqual(cm.exception.code, ErrorCode.WRONG_MODE)
        self.assertIn("device_mounts", cm.exception.hint)


class TestRecoveryMountsDomain(unittest.TestCase):
    def test_device_not_in_adb_domain_wrong_mode(self):
        gone = MCPError(ErrorCode.DEVICE_GONE, "不在可连接状态", hint="h",
                        evidence={}, level="L0", actionable="retryable")
        t = FakeTransport(status_error=gone)
        with self.assertRaises(MCPError) as cm:
            device.recovery_mounts({}, _ctx(t))
        self.assertEqual(cm.exception.code, ErrorCode.WRONG_MODE)

    def test_read_failure_raises_not_silent(self):
        t = FakeTransport(exit_code=1)
        with self.assertRaises(MCPError) as cm:
            device.recovery_mounts({}, _ctx(t))
        self.assertEqual(cm.exception.code, ErrorCode.BUSINESS_FAILURE)


class TestRecoveryMountsParse(unittest.TestCase):
    def test_data_decrypted_derived_from_mount(self):
        t = FakeTransport(mountinfo=_MOUNTINFO_DECRYPTED)
        out = device.recovery_mounts({}, _ctx(t))
        self.assertTrue(out["data"]["mounted"])
        self.assertEqual(out["data"]["fstype"], "f2fs")
        self.assertEqual(out["data"]["source"], "/dev/block/sda17")
        self.assertEqual(out["data"]["opts"], "rw,seclabel")
        # 派生判定：挂在真文件系统即视为已解密。
        self.assertTrue(out["data"]["decrypted"])
        self.assertEqual(out["data"]["decrypted"], out["data"]["mounted"])

    def test_no_data_mount_honest_false(self):
        t = FakeTransport(mountinfo=_MOUNTINFO_NO_DATA)
        out = device.recovery_mounts({}, _ctx(t))
        self.assertFalse(out["data"]["mounted"])
        self.assertIsNone(out["data"]["fstype"])
        self.assertIsNone(out["data"]["source"])
        self.assertIsNone(out["data"]["opts"])
        self.assertFalse(out["data"]["decrypted"])

    def test_known_partitions_view(self):
        t = FakeTransport(mountinfo=_MOUNTINFO_DECRYPTED)
        out = device.recovery_mounts({}, _ctx(t))
        self.assertEqual(out["known"]["data"], {"mounted": True, "fstype": "f2fs"})
        self.assertEqual(out["known"]["cache"], {"mounted": True, "fstype": "ext4"})
        self.assertEqual(out["known"]["system"], {"mounted": True, "fstype": "ext4"})
        self.assertEqual(out["known"]["vendor"], {"mounted": True, "fstype": "ext4"})
        # 未出现在 mountinfo → mounted:false + fstype:null（如实，绝不编造）。
        self.assertEqual(out["known"]["boot"], {"mounted": False, "fstype": None})
        self.assertEqual(out["known"]["recovery"], {"mounted": False, "fstype": None})
        self.assertEqual(out["known"]["persist"], {"mounted": False, "fstype": None})
        # 挂载表完整返回（供模型进一步查看）。
        self.assertEqual(len(out["mounts"]), 5)
        self.assertTrue(all(m["isMountPoint"] for m in out["mounts"]))

    def test_reads_mountinfo_via_adb(self):
        t = FakeTransport(mountinfo=_MOUNTINFO_DECRYPTED)
        device.recovery_mounts({}, _ctx(t))
        self.assertEqual(t.adb_calls, [["-s", "S1", "shell", "cat", "/proc/self/mountinfo"]])


if __name__ == "__main__":
    unittest.main()
