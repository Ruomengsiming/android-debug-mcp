"""test_multi_device.py —— 多设备支持（§2 设计）注册与 device_list / MULTIPLE_DEVICES 单元测试。

覆盖：
- build_context 注册表大小 = 60（含 recovery_mounts / device_adb_server_restart），device_list 存在且 level=L0。
- MULTIPLE_DEVICES 不在 TRANSPORT_LAYER_CODES（业务层 blocker，§3）。
- device_list 工具经注册表调用返回枚举 + targetSerial + ambiguous（不抛、不猜）。
- 设备类工具 input_schema 含 serial 参数（透传到 resolve_serial）。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config
from android_debug_mcp.errors import TRANSPORT_LAYER_CODES, ErrorCode, MCPError
from android_debug_mcp.registry import ToolContext
from android_debug_mcp.server import build_context


class FakeCfg:
    def get_policy(self, key):
        return config.get_policy(key)


class FakeExec:
    def find_command(self, name):
        return name


class FakeState:
    pass


class FakePolicy:
    pass


class _ExecResult:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class FakeTransport:
    def __init__(self):
        self.inventory_calls = 0
        self.adb_calls = []

    def device_inventory(self):
        self.inventory_calls += 1
        return {
            "devices": [
                {"serial": "AAA", "state": "device", "mode": "system", "model": "X1"},
                {"serial": "BBB", "state": "recovery", "mode": "recovery"},
            ],
            "connectableCount": 2,
            "targetSerial": None,
            "ambiguous": True,
        }

    def device_status(self, serial=None):
        return {
            "mode": "system",
            "serial": serial or "AAA",
            "modeEvidence": {"adbTransport": "device"},
            "slot": "unknown",
            "rootLevel": "unknown",
        }

    def run_adb(self, args, *, timeout_ms=None):
        self.adb_calls.append(list(args))
        return _ExecResult(0, "", "")

    def run_remote_script(self, serial, remote_path, args=None, *, timeout_ms=None):
        return _ExecResult(0, "", "")

    def push(self, serial, local, remote, *, timeout_ms=None):
        return _ExecResult(0, "", "")

    def pull(self, serial, remote, local, *, timeout_ms=None):
        return _ExecResult(0, "", "")


def _ctx(transport=None):
    return ToolContext(config=FakeCfg(), transport=transport or FakeTransport(), exec=FakeExec(),
                       state=FakeState(), policy=FakePolicy())


class TestRegistryCount(unittest.TestCase):
    def test_build_context_registers_60(self):
        registry, _ctx_ = build_context()
        self.assertEqual(len(registry.names()), 60)

    def test_device_list_present_l0(self):
        registry, _ = build_context()
        names = registry.names()
        self.assertIn("device_list", names)
        tool = registry.get("device_list")
        self.assertEqual(tool.risk_level, "L0")
        self.assertTrue(tool.annotations.get("readOnlyHint"))
        # device_list 无参数（纯枚举）
        self.assertEqual(tool.input_schema["properties"], {})

    def test_level_counts(self):
        registry, _ = build_context()
        counts = {}
        for t in registry.all():
            counts[t.risk_level] = counts.get(t.risk_level, 0) + 1
        # 至少 L0 存在；新工具 device_list 计入 L0
        self.assertGreaterEqual(counts.get("L0", 0), 1)


class TestMultipleDevicesCode(unittest.TestCase):
    def test_not_in_transport_layer(self):
        self.assertNotIn(ErrorCode.MULTIPLE_DEVICES, TRANSPORT_LAYER_CODES)

    def test_code_value(self):
        self.assertEqual(ErrorCode.MULTIPLE_DEVICES.value, "MULTIPLE_DEVICES")


class TestDeviceListHandler(unittest.TestCase):
    def test_returns_inventory(self):
        registry, _ = build_context()
        tool = registry.get("device_list")
        t = FakeTransport()
        result = tool.handler({}, _ctx(transport=t))
        self.assertEqual(t.inventory_calls, 1)
        self.assertEqual(len(result["devices"]), 2)
        self.assertTrue(result["ambiguous"])
        self.assertIsNone(result["targetSerial"])
        self.assertEqual(result["connectableCount"], 2)
        self.assertEqual(result["devices"][0]["model"], "X1")


class TestSerialParamPresence(unittest.TestCase):
    def test_device_status_accepts_serial(self):
        registry, _ = build_context()
        tool = registry.get("device_status")
        self.assertIn("serial", tool.input_schema["properties"])

    def test_serial_threaded_to_resolve(self):
        registry, _ = build_context()
        tool = registry.get("device_props")
        self.assertIn("serial", tool.input_schema["properties"])
        # 显式 serial 透传：device_status(serial) 应选该设备
        t = FakeTransport()
        # 模拟 device_props 读取 getprop 需要 run_shell → FakeTransport 需 run_adb
        result = tool.handler({"serial": "BBB"}, _ctx(transport=t))
        self.assertEqual(result["props"], {})


class TestDeviceListFastbootMerge(unittest.TestCase):
    """device_list 展示层合并 fastboot-only 设备（v0.2.11）；目标解析契约不变。"""

    class _FbExec:
        def __init__(self, devices_out):
            self.devices_out = devices_out

        def find_command(self, name):
            return name

        def run_host(self, argv, *, timeout_ms=None):
            if "devices" in list(argv):
                return _ExecResult(0, self.devices_out, "")
            return _ExecResult(0, "", "")

    class _InvTransport:
        def __init__(self, entries):
            self._entries = list(entries)

        def device_inventory(self):
            return {
                "devices": [dict(e) for e in self._entries],
                "connectableCount": sum(
                    1 for e in self._entries if e.get("state") in ("device", "recovery")
                ),
                "targetSerial": None,
                "ambiguous": True,
            }

    def _ctx(self, inventory, exec_=None):
        from android_debug_mcp.tools import device as device_mod

        self._handler = device_mod.device_list
        return ToolContext(
            config=FakeCfg(),
            transport=self._InvTransport(inventory),
            exec=exec_ if exec_ is not None else FakeExec(),
            state=FakeState(),
            policy=FakePolicy(),
        )

    def test_merges_fastboot_only_device(self):
        ctx = self._ctx([], exec_=self._FbExec("FB1\tfastboot\n"))
        out = self._handler({}, ctx)
        self.assertEqual(len(out["devices"]), 1)
        entry = out["devices"][0]
        self.assertEqual(entry["serial"], "FB1")
        self.assertEqual(entry["mode"], "fastboot")
        self.assertEqual(entry["domain"], "fastboot")
        self.assertEqual(out["fastbootCount"], 1)
        self.assertEqual(out["connectableCount"], 0)
        self.assertIsNone(out["targetSerial"])

    def test_target_semantics_unchanged(self):
        adb = [
            {"serial": "AAA", "state": "device", "mode": "system"},
            {"serial": "BBB", "state": "recovery", "mode": "recovery"},
        ]
        ctx = self._ctx(adb, exec_=self._FbExec("FB1\tfastboot\n"))
        out = self._handler({}, ctx)
        self.assertEqual(out["connectableCount"], 2)
        self.assertIsNone(out["targetSerial"])
        self.assertTrue(out["ambiguous"])
        self.assertEqual(out["fastbootCount"], 1)
        self.assertEqual(len(out["devices"]), 3)
        # adb 条目补 domain 标记
        self.assertTrue(all(e.get("domain") == "adb" for e in out["devices"][:2]))

    def test_dedupe_by_serial(self):
        adb = [{"serial": "AAA", "state": "device", "mode": "system"}]
        ctx = self._ctx(adb, exec_=self._FbExec("AAA\tfastboot\nBBB\tfastboot\n"))
        out = self._handler({}, ctx)
        serials = [e["serial"] for e in out["devices"]]
        self.assertEqual(serials.count("AAA"), 1)
        self.assertEqual(serials.count("BBB"), 1)
        self.assertEqual(out["fastbootCount"], 1)

    def test_best_effort_without_fastboot_exec(self):
        # FakeExec 无 run_host → fastboot_serials 吞异常返回 []，本工具绝不因此报错。
        ctx = self._ctx([{"serial": "AAA", "state": "device", "mode": "system"}])
        out = self._handler({}, ctx)
        self.assertEqual(len(out["devices"]), 1)
        self.assertEqual(out["fastbootCount"], 0)


if __name__ == "__main__":
    unittest.main()
