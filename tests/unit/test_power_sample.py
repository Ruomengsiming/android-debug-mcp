"""test_power_sample.py —— power_sample 前台分支的域感知落盘 + 文件解析。

回归（§5 根因）：
- 数据写设备端文件（脚本 stdout 仅输出计数行），前台必须拉回文件解析，绝不解析 stdout。
- system 态 remote 路径 = /data/local/tmp（不硬编码 /tmp，MIX4 实机根因）。
- recovery 态 remote 路径 = /tmp（tmpfs 恒存在）。
- pull 失败 → BUSINESS_FAILURE 报错（不静默空返回）；脚本退出非 0 → BUSINESS_FAILURE + blocker；
  exit 127/126（缺脚本）→ TOOL_MISSING + blocker。
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config as configmod
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.registry import ToolContext
from android_debug_mcp.server import build_context
from android_debug_mcp.tools import power


class ExecResult:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class FakeCfg:
    def get_policy(self, key):
        return configmod.get_policy(key)


class FakeExec:
    def __init__(self):
        self.staged = []

    def stage_script(self, content, *, suffix=".sh"):
        fd, path = tempfile.mkstemp(prefix="adm_test_", suffix=suffix)
        os.close(fd)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        self.staged.append(path)
        return path


class FakeTransport:
    def __init__(self, *, mode="system", serial="S1", run_results=None, pull_results=None, pull_bytes=None):
        self._mode = mode
        self._serial = serial
        self.run_results = list(run_results or [])
        self.pull_results = list(pull_results or [])
        self.pull_bytes = pull_bytes
        self.calls = []

    def device_status(self, serial=None):
        return {"mode": self._mode, "serial": self._serial,
                "modeEvidence": {"adbTransport": self._mode},
                "slot": "unknown", "rootLevel": "unknown"}

    def run_remote_script(self, serial, remote_path, args=None, *, timeout_ms=None):
        self.calls.append(("run_remote_script", serial, remote_path, list(args or [])))
        return self.run_results.pop(0) if self.run_results else ExecResult(0, "", "")

    def pull(self, serial, remote, local, *, timeout_ms=None):
        self.calls.append(("pull", serial, remote, local))
        if self.pull_bytes is not None:
            with open(local, "wb") as handle:
                handle.write(self.pull_bytes)
        return self.pull_results.pop(0) if self.pull_results else ExecResult(0, "", "")

    def push(self, serial, local, remote, *, timeout_ms=None):
        self.calls.append(("push", serial, local, remote))
        return ExecResult(0, "", "")


def make_ctx(transport=None):
    return ToolContext(config=FakeCfg(), transport=transport or FakeTransport(), exec=FakeExec(),
                       state=None, policy=None)


SAMPLE_TEXT = b"1735600000|42|524288|8192000\n1735600001|43|524200|8192000\n"


class TestPowerSampleForeground(unittest.TestCase):
    def test_schema_has_interval(self):
        registry, _ = build_context()
        tool = registry.get("power_sample")
        self.assertIn("intervalMs", tool.input_schema["properties"])

    def test_system_uses_data_local_tmp_and_parses_file(self):
        t = FakeTransport(pull_bytes=SAMPLE_TEXT)
        out = power.power_sample({"intervalMs": 500}, make_ctx(t))
        self.assertEqual(out["samples"], [
            {"ts": 1735600000, "cpuPct": 42, "memUsedKb": 524288, "memTotalKb": 8192000},
            {"ts": 1735600001, "cpuPct": 43, "memUsedKb": 524200, "memTotalKb": 8192000},
        ])
        # 域感知：system 态绝不用 /tmp（MIX4 实机根因）
        pull_calls = [c for c in t.calls if c[0] == "pull"]
        self.assertEqual(pull_calls[0][2], "/data/local/tmp/.adm_power_sample.txt")
        self.assertTrue(os.path.exists(out["localPath"]))
        # 脚本以 3 参运行（out, interval_ms, dur=1）
        run_calls = [c for c in t.calls if c[0] == "run_remote_script"]
        self.assertEqual(run_calls[0][3], ["/data/local/tmp/.adm_power_sample.txt", "500", "1"])

    def test_recovery_uses_tmp(self):
        t = FakeTransport(mode="recovery", pull_bytes=SAMPLE_TEXT)
        out = power.power_sample({}, make_ctx(t))
        pull_calls = [c for c in t.calls if c[0] == "pull"]
        self.assertEqual(pull_calls[0][2], "/tmp/.adm_power_sample.txt")
        self.assertEqual(len(out["samples"]), 2)

    def test_pull_failure_raises_business(self):
        t = FakeTransport(pull_bytes=SAMPLE_TEXT, pull_results=[ExecResult(1, "", "pull err")])
        with self.assertRaises(MCPError) as cm:
            power.power_sample({"intervalMs": 500}, make_ctx(t))
        self.assertEqual(cm.exception.code, ErrorCode.BUSINESS_FAILURE)

    def test_script_exit_nonzero_raises(self):
        t = FakeTransport(run_results=[ExecResult(1, "", "err")])
        with self.assertRaises(MCPError) as cm:
            power.power_sample({"intervalMs": 500}, make_ctx(t))
        self.assertEqual(cm.exception.code, ErrorCode.BUSINESS_FAILURE)
        self.assertEqual(cm.exception.actionable, "blocker")

    def test_script_exit_127_raises_tool_missing(self):
        """exit 127 = 缺设备端辅助脚本 → TOOL_MISSING（不是 BUSINESS_FAILURE，也不是静默空）。"""
        t = FakeTransport(run_results=[ExecResult(127, "", "not found")])
        with self.assertRaises(MCPError) as cm:
            power.power_sample({"intervalMs": 500}, make_ctx(t))
        self.assertEqual(cm.exception.code, ErrorCode.TOOL_MISSING)
        self.assertEqual(cm.exception.actionable, "blocker")


if __name__ == "__main__":
    unittest.main()
