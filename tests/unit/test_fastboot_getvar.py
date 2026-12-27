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
from android_debug_mcp.errors import ErrorCode, MCPError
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
    def __init__(self, *, empty_devices=False, getvar_stdout="current-slot: _b\n", getvar_stderr="", getvar_exit=0):
        self.calls = []
        self._empty_devices = empty_devices
        self._getvar_stdout = getvar_stdout
        self._getvar_stderr = getvar_stderr
        self._getvar_exit = getvar_exit

    def find_command(self, name):
        return name

    def run_host(self, argv, *, timeout_ms=None):
        self.calls.append(list(argv))
        if len(argv) >= 2 and argv[1] == "devices":
            return _ExecResult(0, "" if self._empty_devices else "SN123\tfastboot\n", "")
        return _ExecResult(self._getvar_exit, self._getvar_stdout, self._getvar_stderr)


def _ctx(exec_=None):
    return ToolContext(config=FakeCfg(), transport=None, exec=exec_ or FakeExec(),
                       state=None, policy=None)


class TestFastbootGetvarSerial(unittest.TestCase):
    def test_schema_has_serial(self):
        registry, _ = build_context()
        tool = registry.get("fastboot_getvar")
        self.assertIn("serial", tool.input_schema["properties"])

    def test_no_serial_single_device_auto_selects_dash_s(self):
        e = FakeExec()
        fastboot.fastboot_getvar({"var": "current-slot"}, _ctx(e))
        # 先 fastboot devices 确认在场（快失败，避免无设备时 getvar 阻塞到超时），再 getvar。
        # 单台自动选中并 `-s` 透传（多设备确定性：目标永远显式落在 argv 里）。
        self.assertEqual(e.calls, [["fastboot", "devices"], ["fastboot", "-s", "SN123", "getvar", "current-slot"]])

    def test_serial_threads_dash_s(self):
        e = FakeExec()
        fastboot.fastboot_getvar({"var": "current-slot", "serial": "SN123"}, _ctx(e))
        self.assertEqual(e.calls, [["fastboot", "devices"], ["fastboot", "-s", "SN123", "getvar", "current-slot"]])

    def test_no_fastboot_device_raises_gone(self):
        # 无 fastboot 设备 → DEVICE_GONE 快失败，而非 SHELL_TIMEOUT（上层误判「命令慢」）。
        e = FakeExec(empty_devices=True)
        with self.assertRaises(MCPError) as cm:
            fastboot.fastboot_getvar({"var": "current-slot"}, _ctx(e))
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)
        self.assertIn("fastboot_devices", cm.exception.hint)

    def test_specified_serial_absent_raises_gone(self):
        e = FakeExec(empty_devices=True)
        with self.assertRaises(MCPError) as cm:
            fastboot.fastboot_getvar({"var": "current-slot", "serial": "OTHER"}, _ctx(e))
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)


class TestFastbootGetvarParse(unittest.TestCase):
    """fastboot getvar 输出解析（MIX4 实机暴露：汇总行 + var 名含冒号）。"""

    def _value(self, stdout, exit_code=0, var="current-slot", stderr=""):
        e = FakeExec(getvar_stdout=stdout, getvar_stderr=stderr, getvar_exit=exit_code)
        res = fastboot.fastboot_getvar({"var": var}, _ctx(e))
        return res["value"]

    def test_parses_value_ignoring_finished_line(self):
        # 实机：`current-slot: b` + `Finished. Total time: ...` 两行，只取取值行。
        self.assertEqual(self._value("current-slot: b\nFinished. Total time: 0.792s\n"), "b")

    def test_value_on_stderr_when_stdout_empty(self):
        # MIX4 实机根因：fastboot getvar 结果写在 stderr，stdout 恒空。
        # 工具必须回落 stderr，否则静默返回 value:""。
        self.assertEqual(
            self._value("", stderr="current-slot: b\nFinished. Total time: 0.035s\n"),
            "b",
        )

    def test_parses_partition_type_var_with_colon(self):
        # var 名 `partition-type:boot` 本身含冒号，须按 `": "` 切分。
        out = "partition-type:boot: <boot_type: boot_ram_disk>\nFinished. Total time: 0.001s\n"
        self.assertEqual(self._value(out, var="partition-type:boot"), "<boot_type: boot_ram_disk>")

    def test_parses_has_slot_var(self):
        self.assertEqual(self._value("has-slot:boot: 1\n", var="has-slot:boot"), "1")

    def test_parses_empty_marker(self):
        self.assertEqual(self._value("current-slot: <EMPTY>\n"), "<EMPTY>")

    def test_nonzero_exit_raises_business(self):
        # 预检后设备离开 fastboot → 非零退出 + 空 stdout，绝不静默返回 value:""。
        with self.assertRaises(MCPError) as cm:
            self._value("", exit_code=1)
        self.assertEqual(cm.exception.code, ErrorCode.BUSINESS_FAILURE)
        self.assertEqual(cm.exception.actionable, "retryable")


if __name__ == "__main__":
    unittest.main()
