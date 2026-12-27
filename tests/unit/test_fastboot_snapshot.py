"""test_fastboot_snapshot.py —— fastboot 域状态快照解析 + fastboot 写工具闸修复（回归）。

缺陷（真机发现）：`fastboot_reboot`/`fastboot_flash`/`fastboot_set_active` 此前用
`read_only_snapshot`（→ `transport.device_status`，仅 `adb devices -l`）解析目标。
fastboot 态下 **adb 根本枚举不到该设备**（fastboot 是独立 USB 协议），因此这三条通道
永远报「指定的序列号 X 不在可连接状态（device/recovery）」，MCP 通道死——而它们恰恰
只在 fastboot 态才用得上。

修复：以 `fastboot devices` 为准解析目标（`fastboot_snapshot`），与 adb 轻量快照同构，
可直接喂给策略闸（L1/L3 要求 snapshot 非空）。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config as configmod
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.policy import PolicyEngine
from android_debug_mcp.registry import ToolContext
from android_debug_mcp.tools import _common, fastboot

_SN = "SN12345"
_DEVICES_OUT = f"{_SN}\tfastboot\n"
_TWO_DEVICES_OUT = f"{_SN}\tfastboot\nSN67890\tfastboot\n"


class _ExecResult:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class FakeConfig:
    """覆盖指定键，其余回退 config 模块默认值。"""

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
    """按 argv 分派：`fastboot devices` → devices_out；其余 → ok（exit 0）。"""

    def __init__(self, devices_out=_DEVICES_OUT):
        self.calls = []
        self._devices_out = devices_out

    def find_command(self, name):
        return name

    def run_host(self, argv, *, timeout_ms=None):
        self.calls.append(list(argv))
        if len(argv) >= 2 and argv[1] == "devices":
            return _ExecResult(0, self._devices_out, "")
        return _ExecResult(0, "", "")


class FakeTransport:
    """模拟 adb 传输层：fastboot 态下 adb 枚举不到设备 → 抛 DEVICE_GONE（即旧代码的报错根因）。"""

    def device_status(self, serial=None):
        raise MCPError(
            ErrorCode.DEVICE_GONE,
            f"指定的序列号 {serial} 不在可连接状态（device/recovery）",
            hint="先 device_list 查看",
            evidence={"serial": serial},
            level="L0",
            actionable="retryable",
        )


def _ctx(exec_=None, policy=None):
    return ToolContext(
        config=FakeConfig(),
        transport=FakeTransport(),
        exec=exec_ or FakeExec(),
        state=None,
        policy=policy,
    )


def _policy():
    return PolicyEngine(FakeConfig())


class TestFastbootSnapshot(unittest.TestCase):
    def test_single_device_resolves(self):
        ctx = _ctx()
        snap = _common.fastboot_snapshot(ctx)
        self.assertEqual(snap["mode"], "fastboot")
        self.assertEqual(snap["serial"], _SN)
        self.assertEqual(snap["modeEvidence"]["fastbootSerial"], _SN)
        self.assertIsNone(snap["modeEvidence"]["adbTransport"])

    def test_explicit_serial_picks_that_one(self):
        ctx = _ctx(FakeExec(_TWO_DEVICES_OUT))
        snap = _common.fastboot_snapshot(ctx, "SN67890")
        self.assertEqual(snap["serial"], "SN67890")

    def test_expected_serial_from_config(self):
        ctx = _ctx(FakeExec(_TWO_DEVICES_OUT))
        ctx.config = FakeConfig(expected_serial="SN67890")
        snap = _common.fastboot_snapshot(ctx)
        self.assertEqual(snap["serial"], "SN67890")

    def test_missing_device_raises_gone(self):
        ctx = _ctx()
        with self.assertRaises(MCPError) as cm:
            _common.fastboot_snapshot(ctx, "NOPE")
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)

    def test_no_fastboot_device_raises_gone(self):
        ctx = _ctx(FakeExec(""))
        with self.assertRaises(MCPError) as cm:
            _common.fastboot_snapshot(ctx)
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)

    def test_multi_device_ambiguous_raises(self):
        ctx = _ctx(FakeExec(_TWO_DEVICES_OUT))
        with self.assertRaises(MCPError) as cm:
            _common.fastboot_snapshot(ctx)
        self.assertEqual(cm.exception.code, ErrorCode.MULTIPLE_DEVICES)


class TestFastbootRebootInFastbootMode(unittest.TestCase):
    """回归：fastboot 态（adb 不可见）下 fastboot_reboot 必须能走通，不再报「不在可连接状态」。"""

    def test_reboot_passes_gate_in_fastboot_mode(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_)
        # 无 policy 引擎（测试上下文）→ 不过闸门，隔离验证快照解析；旧代码会在此前抛 DEVICE_GONE。
        result = fastboot.fastboot_reboot({"target": "recovery", "wait": False}, ctx)
        self.assertEqual(result, {"target": "recovery", "waitFor": "recovery"})
        self.assertIn(["fastboot", "-s", _SN, "reboot", "recovery"], exec_.calls)

    def test_reboot_requires_token_with_policy(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_, policy=_policy())
        # 契约：L2 确认令牌 + 默认 dry-run（live smoke 缺陷 N2 回归）——
        # 无令牌只回计划、绝不下发；带令牌经闸三后才执行。
        plan = fastboot.fastboot_reboot({"target": "recovery", "wait": False}, ctx)
        self.assertFalse(plan["executed"])
        self.assertTrue(plan["confirm_required"])
        self.assertTrue(all("reboot" not in c for c in exec_.calls))
        result = fastboot.fastboot_reboot(
            {"target": "recovery", "wait": False, "confirmToken": plan["confirmToken"]}, ctx
        )
        self.assertEqual(result, {"target": "recovery", "waitFor": "recovery"})
        self.assertIn(["fastboot", "-s", _SN, "reboot", "recovery"], exec_.calls)

    def test_flash_uses_fastboot_snapshot(self):
        import os
        import tempfile

        fd, path = tempfile.mkstemp(prefix="adm_img_", suffix=".img")
        os.close(fd)
        try:
            exec_ = FakeExec()
            ctx = _ctx(exec_, policy=_policy())
            # userdata ∈ allowed 白名单且非敏感 → L2；dry-run 返回 plan。
            # 关键回归断言：快照解析不再走 adb（否则 FakeTransport 抛 DEVICE_GONE）。
            out = fastboot.fastboot_flash({"partition": "userdata", "image": path}, ctx)
            self.assertTrue(out["confirm_required"])
            self.assertEqual(out["level"], "L2")
            self.assertEqual(out["would_run"]["state"]["mode"], "fastboot")
            self.assertEqual(out["would_run"]["state"]["serial"], _SN)
        finally:
            os.unlink(path)

    def test_set_active_uses_fastboot_snapshot(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_, policy=PolicyEngine(FakeConfig(allow_set_active=True)))
        # 显式允许后按 L2 令牌：dry-run 返回 plan；快照解析不再走 adb。
        out = fastboot.fastboot_set_active({"slot": "_b"}, ctx)
        self.assertTrue(out["confirm_required"])
        self.assertEqual(out["level"], "L2")


if __name__ == "__main__":
    unittest.main()