"""test_device_reboot.py —— device_reboot（system 域 adb reboot）单测。

覆盖：
- input_schema：target 枚举 recovery/system/bootloader、confirmToken、serial。
- L2 闸门：无令牌 → dry-run 回显 confirm_required + confirmToken + would_run，且**不下发 adb**；
  带令牌 → 执行 `adb -s <serial> reboot <target>`；坏令牌 → NOT_AUTHORIZED。
- target=system 不带 "system" 后缀（adb reboot 默认即 system）。
- 非法/缺失 target → INVALID_ARG；serial 透传（多设备确定性选目标）。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config as configmod
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.exec import ExecResult
from android_debug_mcp.policy import PolicyEngine
from android_debug_mcp.registry import ToolContext
from android_debug_mcp.server import build_context
from android_debug_mcp.tools import device


class FakeCfg:
    def get_policy(self, key):
        return configmod.get_policy(key)


class FakeExec:
    def find_command(self, name):
        return name

    def stage_script(self, content, *, suffix=".sh"):
        raise AssertionError("device_reboot 不应 stage 设备侧脚本")


class FakeTransport:
    def __init__(self, *, mode="system", serial="S1", status_error=None):
        self._mode = mode
        self._serial = serial
        self._status_error = status_error
        self.calls = []

    def device_status(self, serial=None):
        if self._status_error is not None:
            raise self._status_error
        resolved = serial or self._serial
        return {"serial": resolved, "mode": self._mode,
                "modeEvidence": {"adbTransport": self._mode}}

    def run_adb(self, args, *, timeout_ms=None):
        self.calls.append(("run_adb", list(args)))
        return ExecResult(0, "", "")


def make_ctx(transport=None, policy=None):
    return ToolContext(
        config=FakeCfg(),
        transport=transport or FakeTransport(),
        exec=FakeExec(),
        state=None,
        policy=policy,
    )


def make_policy():
    return PolicyEngine(FakeCfg())


class TestDeviceRebootSchema(unittest.TestCase):
    def test_schema_has_target_enum(self):
        registry, _ = build_context()
        tool = registry.get("device_reboot")
        self.assertIn("target", tool.input_schema["properties"])
        self.assertEqual(tool.input_schema["properties"]["target"]["enum"],
                         ["recovery", "system", "bootloader"])
        self.assertIn("confirmToken", tool.input_schema["properties"])
        self.assertIn("serial", tool.input_schema["properties"])

    def test_missing_target_rejected(self):
        with self.assertRaises(MCPError) as cm:
            device.device_reboot({}, make_ctx(policy=make_policy()))
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)

    def test_invalid_target_rejected(self):
        with self.assertRaises(MCPError) as cm:
            device.device_reboot({"target": "edl"}, make_ctx(policy=make_policy()))
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)


class TestDeviceRebootGate(unittest.TestCase):
    def test_dry_run_returns_confirm_token_and_no_adb(self):
        t = FakeTransport()
        out = device.device_reboot({"target": "recovery"}, make_ctx(t, make_policy()))
        self.assertFalse(out["executed"])
        self.assertTrue(out["confirm_required"])
        self.assertIn("confirmToken", out)
        self.assertEqual(out["would_run"]["tool"], "device_reboot")
        self.assertEqual(out["would_run"]["target"], "recovery")
        self.assertEqual(out["level"], "L2")
        # 绝不先斩后奏：dry-run 不下发 adb reboot
        self.assertEqual(t.calls, [])

    def test_with_token_executes_reboot(self):
        t = FakeTransport()
        ctx = make_ctx(t, make_policy())
        token = device.device_reboot({"target": "recovery"}, ctx)["confirmToken"]
        out = device.device_reboot({"target": "recovery", "confirmToken": token}, ctx)
        self.assertEqual(out["target"], "recovery")
        self.assertEqual(out["waitFor"], "recovery")
        self.assertEqual(t.calls, [("run_adb", ["-s", "S1", "reboot", "recovery"])])

    def test_system_target_no_suffix(self):
        t = FakeTransport()
        ctx = make_ctx(t, make_policy())
        token = device.device_reboot({"target": "system"}, ctx)["confirmToken"]
        device.device_reboot({"target": "system", "confirmToken": token}, ctx)
        self.assertEqual(t.calls, [("run_adb", ["-s", "S1", "reboot"])])

    def test_bad_token_raises_not_authorized(self):
        with self.assertRaises(MCPError) as cm:
            device.device_reboot({"target": "recovery", "confirmToken": "deadbeef"},
                                 make_ctx(FakeTransport(), make_policy()))
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)

    def test_serial_threads_dash_s(self):
        t = FakeTransport()
        ctx = make_ctx(t, make_policy())
        token = device.device_reboot({"target": "recovery", "serial": "OTHER"}, ctx)["confirmToken"]
        device.device_reboot({"target": "recovery", "confirmToken": token, "serial": "OTHER"}, ctx)
        # read_only_snapshot 透传 serial；adb 用 -s OTHER
        self.assertEqual(t.calls, [("run_adb", ["-s", "OTHER", "reboot", "recovery"])])

    def test_works_from_recovery_source(self):
        # 从 recovery 态（adb 可连接，uid=0）也能 reboot 出域：device_reboot 不限 system。
        t = FakeTransport(mode="recovery")
        ctx = make_ctx(t, make_policy())
        token = device.device_reboot({"target": "system"}, ctx)["confirmToken"]
        out = device.device_reboot({"target": "system", "confirmToken": token}, ctx)
        self.assertEqual(out["waitFor"], "system")
        self.assertEqual(t.calls, [("run_adb", ["-s", "S1", "reboot"])])


if __name__ == "__main__":
    unittest.main()
