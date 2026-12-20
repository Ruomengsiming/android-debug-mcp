"""test_fastboot_getvar.py —— fastboot_getvar 的 serial 透传（多设备确定性选目标）。

覆盖：
- input_schema 含 serial（所有设备类工具统一透传，§2 设计）。
- 无 serial：fastboot getvar <var>（主机侧默认设备，与既有行为一致）。
- 显式 serial：fastboot -s <serial> getvar <var>（多台 fastboot 设备下确定选目标）。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config
from android_debug_mcp.registry import ToolContext
from android_debug_mcp.server import build_context
from android_debug_mcp.tools import fastboot


class _ExecResult:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class FakeCfg:
    def get_policy(self, key):
        return config.get_policy(key)


class FakeExec:
    def __init__(self):
        self.calls = []

    def find_command(self, name):
        return name

    def run_host(self, argv, *, timeout_ms=None):
        self.calls.append(list(argv))
        return _ExecResult(0, "current-slot: _b\n", "")


def _ctx(exec_=None):
    return ToolContext(config=FakeCfg(), transport=None, exec=exec_ or FakeExec(),
                       state=None, policy=None)


class TestFastbootGetvarSerial(unittest.TestCase):
    def test_schema_has_serial(self):
        registry, _ = build_context()
        tool = registry.get("fastboot_getvar")
        self.assertIn("serial", tool.input_schema["properties"])

    def test_no_serial_argv_without_dash_s(self):
        e = FakeExec()
        fastboot.fastboot_getvar({"var": "current-slot"}, _ctx(e))
        self.assertEqual(e.calls, [["fastboot", "getvar", "current-slot"]])

    def test_serial_threads_dash_s(self):
        e = FakeExec()
        fastboot.fastboot_getvar({"var": "current-slot", "serial": "SN123"}, _ctx(e))
        self.assertEqual(e.calls, [["fastboot", "-s", "SN123", "getvar", "current-slot"]])


if __name__ == "__main__":
    unittest.main()
