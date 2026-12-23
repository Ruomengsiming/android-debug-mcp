"""test_device_reboot.py —— device_reboot（system 域 adb reboot）单测。

覆盖：
- input_schema：target 枚举 recovery/system/bootloader、confirmToken、serial、wait、timeoutMs。
- L2 闸门：无令牌 → dry-run 回显 confirm_required + confirmToken + would_run，且**不下发 adb**；
  带令牌 → 执行 `adb -s <serial> reboot <target>`；坏令牌 → NOT_AUTHORIZED。
- target=system 不带 "system" 后缀（adb reboot 默认即 system）。
- 非法/缺失 target → INVALID_ARG；serial 透传（多设备确定性选目标）。
- 功能①：wait=true（默认）下发成功后等目标态出现并确认；超时如实 confirmed:false（绝不抛错）；
  wait=false 立即返回 {target, waitFor}（不加等待字段）。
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
    def __init__(self, **overrides):
        self._o = overrides

    def get_policy(self, key):
        if key in self._o:
            return self._o[key]
        bare = key.split(".")[-1]
        if bare in self._o:
            return self._o[bare]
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

    def device_inventory(self):
        return {
            "devices": [{"serial": self._serial, "state": self._mode, "mode": self._mode}],
            "connectableCount": 1,
            "targetSerial": self._serial,
            "ambiguous": False,
        }

    def run_adb(self, args, *, timeout_ms=None):
        self.calls.append(("run_adb", list(args)))
        return ExecResult(0, "", "")


class SeqInventoryTransport(FakeTransport):
    """device_inventory 按序返回观察到的 mode（供「等目标态出现」测试驱动）。"""

    def __init__(self, modes, *, mode="system", serial="S1"):
        super().__init__(mode=mode, serial=serial)
        self._seq = list(modes)
        self._i = 0

    def device_inventory(self):
        m = self._seq[min(self._i, len(self._seq) - 1)] if self._seq else None
        self._i += 1
        if m is None:
            return {"devices": [], "connectableCount": 0, "targetSerial": None, "ambiguous": False}
        return {"devices": [{"serial": self._serial, "state": m, "mode": m}],
                "connectableCount": 1, "targetSerial": self._serial, "ambiguous": False}


def make_ctx(transport=None, policy=None, cfg=None):
    return ToolContext(
        config=cfg or FakeCfg(),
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
        token = device.device_reboot({"target": "recovery", "wait": False}, ctx)["confirmToken"]
        out = device.device_reboot({"target": "recovery", "confirmToken": token, "wait": False}, ctx)
        self.assertEqual(out["target"], "recovery")
        self.assertEqual(out["waitFor"], "recovery")
        self.assertEqual(t.calls, [("run_adb", ["-s", "S1", "reboot", "recovery"])])

    def test_system_target_no_suffix(self):
        t = FakeTransport()
        ctx = make_ctx(t, make_policy())
        token = device.device_reboot({"target": "system", "wait": False}, ctx)["confirmToken"]
        device.device_reboot({"target": "system", "confirmToken": token, "wait": False}, ctx)
        self.assertEqual(t.calls, [("run_adb", ["-s", "S1", "reboot"])])

    def test_bad_token_raises_not_authorized(self):
        with self.assertRaises(MCPError) as cm:
            device.device_reboot({"target": "recovery", "confirmToken": "deadbeef"},
                                 make_ctx(FakeTransport(), make_policy()))
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)

    def test_serial_threads_dash_s(self):
        t = FakeTransport()
        ctx = make_ctx(t, make_policy())
        token = device.device_reboot({"target": "recovery", "serial": "OTHER", "wait": False},
                                   ctx)["confirmToken"]
        device.device_reboot({"target": "recovery", "confirmToken": token, "serial": "OTHER",
                             "wait": False}, ctx)
        # read_only_snapshot 透传 serial；adb 用 -s OTHER
        self.assertEqual(t.calls, [("run_adb", ["-s", "OTHER", "reboot", "recovery"])])

    def test_works_from_recovery_source(self):
        # 从 recovery 态（adb 可连接，uid=0）也能 reboot 出域：device_reboot 不限 system。
        t = FakeTransport(mode="recovery")
        ctx = make_ctx(t, make_policy())
        token = device.device_reboot({"target": "system", "wait": False}, ctx)["confirmToken"]
        out = device.device_reboot({"target": "system", "confirmToken": token, "wait": False}, ctx)
        self.assertEqual(out["waitFor"], "system")
        self.assertEqual(t.calls, [("run_adb", ["-s", "S1", "reboot"])])


class TestDeviceRebootWait(unittest.TestCase):
    """功能①：reboot 下发成功后等目标态出现并确认（超时如实 confirmed:false，绝不抛错）。"""

    def _cfg(self):
        return FakeCfg(**{"transport.poll_interval_ms": 1, "transport.reboot_wait_timeout_ms": 60})

    def _confirm_and_exec(self, target, transport, wait=True):
        ctx = make_ctx(transport, make_policy(), cfg=self._cfg())
        token = device.device_reboot({"target": target, "wait": wait}, ctx)["confirmToken"]
        return device.device_reboot({"target": target, "confirmToken": token, "wait": wait}, ctx)

    def test_schema_has_wait_and_timeout(self):
        registry, _ = build_context()
        props = registry.get("device_reboot").input_schema["properties"]
        self.assertEqual(props["wait"]["type"], "boolean")
        self.assertEqual(props["timeoutMs"]["type"], "integer")

    def test_wait_false_returns_no_wait_fields(self):
        t = FakeTransport()
        out = self._confirm_and_exec("recovery", t, wait=False)
        self.assertEqual(out, {"target": "recovery", "waitFor": "recovery"})

    def test_wait_confirmed_when_target_mode_appears(self):
        t = SeqInventoryTransport(["system", "system", "recovery"])
        out = self._confirm_and_exec("recovery", t)
        self.assertTrue(out["confirmed"])
        self.assertEqual(out["mode"], "recovery")
        self.assertEqual(out["waitFor"], "recovery")
        self.assertIsInstance(out["elapsedMs"], int)
        # 确实下发了 adb reboot recovery，等待不替代命令。
        self.assertEqual(t.calls, [("run_adb", ["-s", "S1", "reboot", "recovery"])])

    def test_wait_timeout_reports_unconfirmed_honestly(self):
        # 恒停留 system（永不到 recovery）→ 超时返回 confirmed:false，如实报最后观察态。
        t = FakeTransport(mode="system")
        out = self._confirm_and_exec("recovery", t)
        self.assertFalse(out["confirmed"])
        self.assertEqual(out["mode"], "system")
        self.assertEqual(out["waitFor"], "recovery")
        self.assertIsInstance(out["elapsedMs"], int)

    def test_wait_timeouts_do_not_error_on_observation_gap(self):
        # 目标瞬断（观察不到）→ 不算错误，如实 confirmed:false + mode="unknown"。
        t = SeqInventoryTransport([None, None])
        out = self._confirm_and_exec("recovery", t)
        self.assertFalse(out["confirmed"])
        self.assertEqual(out["mode"], "unknown")


if __name__ == "__main__":
    unittest.main()
