"""test_adb_server_restart.py —— A+C：adb server 半死自愈（L2 显式重启 + 诊断增强）。

覆盖：
- 注册：device_adb_server_restart 存在、risk_level=L2、input_schema 含 confirmToken（无必填）。
- L2 闸门：无令牌 → dry-run 回显 confirm_required + confirmToken + would_run，且**不重启**（零副作用）；
  带令牌 → 执行 kill-server → start-server 并重新枚举；坏令牌 → NOT_AUTHORIZED。
- 顺序：transport.restart_adb_server() 先 kill-server 再 start-server（先关旧 daemon 再拉新）。
- 失败：kill/start 非 0 → BUSINESS_FAILURE（带退出码证据）。
- C 诊断：DEVICE_GONE / TRANSPORT_RETRY_EXCEEDED 的 hint 含「设备管理器仍显示设备而 adb 列不出 →
  adb server 半死 → device_adb_server_restart」提示。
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
from android_debug_mcp.transport import Transport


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
        raise AssertionError("device_adb_server_restart 不应 stage 设备侧脚本")


class FakeTransport:
    def __init__(self, *, kill_code=0, start_code=0, devices=None):
        self._kill_code = kill_code
        self._start_code = start_code
        self._devices = devices
        self.restart_calls = []
        self.inventory_calls = []

    def restart_adb_server(self):
        self.restart_calls.append(True)
        return {
            "kill": ExecResult(self._kill_code, "killed", ""),
            "start": ExecResult(self._start_code, "* daemon started successfully", ""),
        }

    def device_inventory(self):
        self.inventory_calls.append(True)
        if self._devices is not None:
            return self._devices
        return {
            "devices": [{"serial": "SN12345", "state": "device", "mode": "system"}],
            "connectableCount": 1,
            "targetSerial": "SN12345",
            "ambiguous": False,
        }


def make_ctx(transport=None, policy=None):
    return ToolContext(
        config=FakeCfg(),
        transport=transport or FakeTransport(),
        exec=FakeExec(),
        state=None,
        policy=policy if policy is not None else PolicyEngine(FakeCfg()),
    )


class TestAdbServerRestartSchema(unittest.TestCase):
    def test_registered_l2_with_confirm_token(self):
        registry, _ = build_context()
        tool = registry.get("device_adb_server_restart")
        self.assertIsNotNone(tool)
        self.assertEqual(tool.risk_level, "L2")
        self.assertIn("confirmToken", tool.input_schema["properties"])
        self.assertNotIn("required", tool.input_schema)  # 无必填参数（全局操作，不带 serial）


class TestAdbServerRestartGate(unittest.TestCase):
    def test_dry_run_returns_token_and_touches_nothing(self):
        t = FakeTransport()
        out = device.device_adb_server_restart({}, make_ctx(t))
        self.assertFalse(out["executed"])
        self.assertTrue(out["confirm_required"])
        self.assertIn("confirmToken", out)
        self.assertEqual(out["level"], "L2")
        self.assertEqual(out["would_run"]["tool"], "device_adb_server_restart")
        self.assertEqual(out["would_run"]["ops"], ["kill-server", "start-server"])
        # 绝不先斩后奏：dry-run 不得触碰 adb server
        self.assertEqual(t.restart_calls, [])
        self.assertEqual(t.inventory_calls, [])

    def test_with_token_restarts_and_reenumerates(self):
        t = FakeTransport()
        ctx = make_ctx(t)
        token = device.device_adb_server_restart({}, ctx)["confirmToken"]
        out = device.device_adb_server_restart({"confirmToken": token}, ctx)
        self.assertTrue(out["restarted"])
        self.assertEqual(out["kill"]["exitCode"], 0)
        self.assertEqual(out["start"]["exitCode"], 0)
        self.assertEqual(out["devices"][0]["serial"], "SN12345")
        self.assertEqual(out["connectableCount"], 1)
        self.assertEqual(t.restart_calls, [True])
        self.assertEqual(t.inventory_calls, [True])

    def test_bad_token_raises_not_authorized(self):
        t = FakeTransport()
        with self.assertRaises(MCPError) as cm:
            device.device_adb_server_restart({"confirmToken": "deadbeef"}, make_ctx(t))
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)
        self.assertEqual(t.restart_calls, [])

    def test_kill_failure_reported_with_evidence(self):
        t = FakeTransport(kill_code=1)
        ctx = make_ctx(t)
        token = device.device_adb_server_restart({}, ctx)["confirmToken"]
        with self.assertRaises(MCPError) as cm:
            device.device_adb_server_restart({"confirmToken": token}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.BUSINESS_FAILURE)
        self.assertEqual(cm.exception.evidence["kill"]["exitCode"], 1)
        self.assertEqual(t.inventory_calls, [])  # 失败后不假装已恢复

    def test_start_failure_reported_with_evidence(self):
        t = FakeTransport(start_code=2)
        ctx = make_ctx(t)
        token = device.device_adb_server_restart({}, ctx)["confirmToken"]
        with self.assertRaises(MCPError) as cm:
            device.device_adb_server_restart({"confirmToken": token}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.BUSINESS_FAILURE)
        self.assertEqual(cm.exception.evidence["start"]["exitCode"], 2)
        self.assertEqual(t.inventory_calls, [])


class _RecAdb(Transport):
    """记录 _run_adb 调用顺序（不起真实 adb）。"""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.calls = []

    def _run_adb(self, args, *, timeout_ms=None):
        self.calls.append(list(args))
        return ExecResult(0, "", "")


class TestRestartAdbServerOrder(unittest.TestCase):
    def test_kill_then_start(self):
        tr = _RecAdb(FakeCfg())
        out = tr.restart_adb_server()
        self.assertEqual(tr.calls, [["kill-server"], ["start-server"]])
        self.assertEqual(out["kill"].exit_code, 0)
        self.assertEqual(out["start"].exit_code, 0)


class TestServerWedgeHint(unittest.TestCase):
    """C：诊断增强——错误 hint 指向 adb server 半死与重启工具。"""

    def _status_error(self, transport, serial=None):
        with self.assertRaises(MCPError) as cm:
            transport.device_status(serial)
        return cm.exception

    def _transport(self, devices):
        class T(Transport):
            def _resolve_adb(self):
                return "adb"

            def discover_devices(self):
                return list(devices)

        cfg = FakeCfg(**{
            "transport.max_attempts": 3,
            "transport.budget_ms": 10000,
            "transport.backoff_base_ms": 1,
            "transport.backoff_max_ms": 1,
            "transport.backoff_multiplier": 1.0,
            "transport.backoff_jitter": 0.0,
        })
        return T(cfg)

    def test_device_gone_hint_mentions_server_wedge_and_restart_tool(self):
        exc = self._status_error(self._transport([]))
        self.assertEqual(exc.code, ErrorCode.DEVICE_GONE)
        self.assertIn("设备管理器", exc.hint)
        self.assertIn("adb server 半死", exc.hint)
        self.assertIn("device_adb_server_restart", exc.hint)

    def test_serial_gone_hint_mentions_restart_tool(self):
        exc = self._status_error(self._transport([]), serial="SN12345")
        self.assertEqual(exc.code, ErrorCode.DEVICE_GONE)
        self.assertIn("device_adb_server_restart", exc.hint)


if __name__ == "__main__":
    unittest.main()
