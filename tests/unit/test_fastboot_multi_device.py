"""test_fastboot_multi_device.py —— fastboot 域多设备支持（DELIVERY 已知限制补齐）。

覆盖任务要求 5 条：
① 串行 `-s` 透传：fastboot_flash / fastboot_reboot / fastboot_set_active / fastboot_getvar
   解析出目标 serial 后，宿主 fastboot argv 一律含 `-s <serial>`（多台时不打错目标）。
② 多台 fastboot 设备且未指定 serial → MULTIPLE_DEVICES（确定性拒绝，绝不硬选第一台）。
③ fastboot 态设备走 device_status（adb 侧解析）→ WRONG_MODE 域错误（指向 fastboot_* 工具），
   不得再报 DEVICE_GONE（误导排查）。
④ 单台 fastboot 设备且未指定 serial → 自动选中并 `-s` 透传。
⑤ 无 fastboot 设备时预检快失败（DEVICE_GONE，只跑 `fastboot devices`，绝不进 getvar 阻塞路径）。
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config as configmod
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.policy import PolicyEngine
from android_debug_mcp.registry import ToolContext
from android_debug_mcp.tools import _common, device, fastboot

_SN = "SN12345"
_SN2 = "SN67890"
_ONE = f"{_SN}\tfastboot\n"
_TWO = f"{_SN}\tfastboot\n{_SN2}\tfastboot\n"


class _Res:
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
    """按 argv 分派：fastboot devices / getvar / flash / reboot / set_active；记录全部调用。"""

    def __init__(self, devices_out=_ONE):
        self.calls = []
        self._devices_out = devices_out

    def find_command(self, name):
        return name

    def run_host(self, argv, *, timeout_ms=None):
        argv = list(argv)
        self.calls.append(argv)
        if "devices" in argv:
            return _Res(0, self._devices_out, "")
        return _Res(0, "OKAY\n", "")


class FakeTransport:
    """adb 侧盲区：fastboot 态设备 adb 不枚举 → device_status 报 DEVICE_GONE（旧误报根因）。"""

    def device_status(self, serial=None):
        raise MCPError(
            ErrorCode.DEVICE_GONE,
            f"指定的序列号 {serial} 不在可连接状态（device/recovery）",
            hint="先 device_list 查看",
            evidence={"serial": serial},
            level="L0",
            actionable="retryable",
        )


class FakeState:
    """state 侧快照同样只有 adb 视野（refresh/detail 路径）。"""

    def snapshot(self, serial=None, refresh=False, detail=False, for_write=False):
        raise MCPError(
            ErrorCode.DEVICE_GONE,
            f"指定的序列号 {serial} 不在可连接状态（device/recovery）",
            hint="先 device_list 查看",
            evidence={"serial": serial},
            level="L0",
            actionable="retryable",
        )


def _ctx(exec_=None, policy=None, state=None):
    return ToolContext(
        config=FakeConfig(),
        transport=FakeTransport(),
        exec=exec_ or FakeExec(),
        state=state,
        policy=policy,
    )


def _image():
    fd, path = tempfile.mkstemp(prefix="adm_md_", suffix=".img")
    os.write(fd, b"x" * 1024)
    os.close(fd)
    return path


class TestDashSPassthrough(unittest.TestCase):
    """① 串行 `-s` 透传：所有宿主 fastboot 调用 argv 必须含 `-s <serial>`。"""

    def test_getvar_explicit_serial_threads_dash_s(self):
        e = FakeExec(_TWO)
        fastboot.fastboot_getvar({"var": "current-slot", "serial": _SN2}, _ctx(e))
        self.assertIn(["fastboot", "-s", _SN2, "getvar", "current-slot"], e.calls)

    def test_reboot_explicit_serial_threads_dash_s(self):
        # 两台在场、显式点名 _SN2：reboot 必须打在 _SN2 上（不打错目标）。
        e = FakeExec(_TWO)
        ctx = _ctx(e)
        out = fastboot.fastboot_reboot({"target": "recovery", "wait": False, "serial": _SN2}, ctx)
        self.assertEqual(out, {"target": "recovery", "waitFor": "recovery"})
        self.assertIn(["fastboot", "-s", _SN2, "reboot", "recovery"], e.calls)

    def test_flash_explicit_serial_threads_dash_s(self):
        e = FakeExec(_TWO)
        ctx = _ctx(e, policy=PolicyEngine(FakeConfig()))
        img = _image()
        try:
            plan = fastboot.fastboot_flash({"partition": "userdata", "image": img, "serial": _SN2}, ctx)
            token = plan["confirmToken"]
            out = fastboot.fastboot_flash(
                {"partition": "userdata", "image": img, "serial": _SN2, "confirmToken": token}, ctx
            )
            self.assertEqual(out["flashed"], ["userdata"])
            self.assertIn(["fastboot", "-s", _SN2, "flash", "userdata", img], e.calls)
        finally:
            os.unlink(img)

    def test_set_active_explicit_serial_threads_dash_s(self):
        e = FakeExec(_TWO)
        ctx = _ctx(e, policy=PolicyEngine(FakeConfig(allow_set_active=True)))
        plan = fastboot.fastboot_set_active({"slot": "_b", "serial": _SN2}, ctx)
        token = plan["confirmToken"]
        out = fastboot.fastboot_set_active({"slot": "_b", "serial": _SN2, "confirmToken": token}, ctx)
        self.assertEqual(out, {"slot": "_b"})
        self.assertIn(["fastboot", "-s", _SN2, "set_active", "_b"], e.calls)


class TestMultipleFastbootDevices(unittest.TestCase):
    """② 多台 fastboot 且未指定 serial → MULTIPLE_DEVICES（不硬选）。"""

    def test_snapshot_multi_no_serial_multiple_devices(self):
        ctx = _ctx(FakeExec(_TWO))
        with self.assertRaises(MCPError) as cm:
            _common.fastboot_snapshot(ctx)
        self.assertEqual(cm.exception.code, ErrorCode.MULTIPLE_DEVICES)
        self.assertEqual(cm.exception.evidence.get("serials"), [_SN, _SN2])

    def test_getvar_multi_no_serial_multiple_devices(self):
        e = FakeExec(_TWO)
        with self.assertRaises(MCPError) as cm:
            fastboot.fastboot_getvar({"var": "current-slot"}, _ctx(e))
        self.assertEqual(cm.exception.code, ErrorCode.MULTIPLE_DEVICES)
        # getvar 未下发（只跑了 devices 枚举），绝不硬选第一台。
        self.assertEqual(e.calls, [["fastboot", "devices"]])

    def test_reboot_multi_no_serial_multiple_devices(self):
        e = FakeExec(_TWO)
        with self.assertRaises(MCPError) as cm:
            fastboot.fastboot_reboot({"target": "recovery", "wait": False}, _ctx(e))
        self.assertEqual(cm.exception.code, ErrorCode.MULTIPLE_DEVICES)
        self.assertTrue(all("reboot" not in c for c in e.calls))

    def test_multiple_devices_error_style(self):
        # 复用既有 MULTIPLE_DEVICES 风格：hint 指向查看+指定 serial/expected_serial，actionable=blocker。
        ctx = _ctx(FakeExec(_TWO))
        with self.assertRaises(MCPError) as cm:
            _common.fastboot_snapshot(ctx)
        err = cm.exception
        self.assertEqual(err.level, "L0")
        self.assertEqual(err.actionable, "blocker")
        self.assertIn("fastboot_devices", err.hint)
        self.assertIn("serial", err.hint)


class TestDeviceStatusWrongMode(unittest.TestCase):
    """③ fastboot 态设备走 device_status → WRONG_MODE 域错误（不是 DEVICE_GONE）。"""

    def test_device_status_fastboot_device_wrong_mode(self):
        ctx = _ctx(FakeExec(_ONE), state=FakeState())
        with self.assertRaises(MCPError) as cm:
            device.device_status({}, ctx)
        err = cm.exception
        self.assertEqual(err.code, ErrorCode.WRONG_MODE)
        self.assertNotEqual(err.code, ErrorCode.DEVICE_GONE)
        self.assertIn("fastboot", err.message)
        self.assertIn("fastboot_devices", err.hint)
        self.assertIn("fastboot_getvar", err.hint)
        self.assertEqual(err.evidence.get("mode"), "fastboot")

    def test_device_status_explicit_serial_wrong_mode(self):
        ctx = _ctx(FakeExec(_TWO))
        with self.assertRaises(MCPError) as cm:
            device.device_status({"serial": _SN2}, ctx)
        err = cm.exception
        self.assertEqual(err.code, ErrorCode.WRONG_MODE)
        self.assertIn(_SN2, err.message)
        self.assertIn(_SN2, err.evidence.get("fastbootSeen", []))

    def test_device_status_refresh_path_wrong_mode(self):
        # refresh/detail 走 state.snapshot（同类 adb 侧解析）：同样域错误，不报 DEVICE_GONE。
        ctx = _ctx(FakeExec(_ONE), state=FakeState())
        with self.assertRaises(MCPError) as cm:
            device.device_status({"refresh": True}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.WRONG_MODE)

    def test_serial_not_in_fastboot_stays_gone(self):
        # 反例：serial 不在 fastboot 快照 → 保持 DEVICE_GONE（不过度转码）。
        ctx = _ctx(FakeExec(_ONE))
        with self.assertRaises(MCPError) as cm:
            device.device_status({"serial": "NOPE"}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)

    def test_no_fastboot_anywhere_stays_gone(self):
        # 反例：fastboot 也不在场 → 保持 DEVICE_GONE。
        ctx = _ctx(FakeExec(""))
        with self.assertRaises(MCPError) as cm:
            device.device_status({}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)

    def test_wrong_mode_error_fields_complete(self):
        # 错误惯例：message/hint/evidence/level/actionable 全字段，不裸抛。
        ctx = _ctx(FakeExec(_ONE))
        with self.assertRaises(MCPError) as cm:
            _common.read_only_snapshot(ctx)
        err = cm.exception
        self.assertTrue(err.message)
        self.assertTrue(err.hint)
        self.assertIn("cause", err.evidence)
        self.assertEqual(err.level, "L0")
        self.assertIn(err.actionable, ("retryable", "needs_confirm", "needs_backup", "blocker"))


class TestSingleDeviceAutoSelect(unittest.TestCase):
    """④ 单台 fastboot 且未指定 serial → 自动选中并 `-s` 透传。"""

    def test_getvar_single_auto_selects(self):
        e = FakeExec(_ONE)
        fastboot.fastboot_getvar({"var": "current-slot"}, _ctx(e))
        self.assertIn(["fastboot", "-s", _SN, "getvar", "current-slot"], e.calls)

    def test_reboot_single_auto_selects(self):
        e = FakeExec(_ONE)
        fastboot.fastboot_reboot({"target": "recovery", "wait": False}, _ctx(e))
        self.assertIn(["fastboot", "-s", _SN, "reboot", "recovery"], e.calls)

    def test_flash_single_auto_selects(self):
        e = FakeExec(_ONE)
        ctx = _ctx(e, policy=PolicyEngine(FakeConfig()))
        img = _image()
        try:
            plan = fastboot.fastboot_flash({"partition": "userdata", "image": img}, ctx)
            fastboot.fastboot_flash(
                {"partition": "userdata", "image": img, "confirmToken": plan["confirmToken"]}, ctx
            )
            self.assertIn(["fastboot", "-s", _SN, "flash", "userdata", img], e.calls)
        finally:
            os.unlink(img)

    def test_set_active_single_auto_selects(self):
        e = FakeExec(_ONE)
        ctx = _ctx(e, policy=PolicyEngine(FakeConfig(allow_set_active=True)))
        plan = fastboot.fastboot_set_active({"slot": "_b"}, ctx)
        fastboot.fastboot_set_active({"slot": "_b", "confirmToken": plan["confirmToken"]}, ctx)
        self.assertIn(["fastboot", "-s", _SN, "set_active", "_b"], e.calls)


class TestNoFastbootDevicePreflight(unittest.TestCase):
    """⑤ 无 fastboot 设备：预检快失败，绝不进 getvar 阻塞路径（历史 15s SHELL_TIMEOUT 缺陷）。"""

    def test_getvar_no_device_fails_fast_without_getvar(self):
        e = FakeExec("")
        with self.assertRaises(MCPError) as cm:
            fastboot.fastboot_getvar({"var": "current-slot"}, _ctx(e))
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)
        self.assertIn("fastboot_devices", cm.exception.hint)
        # 只跑了 `fastboot devices` 预检；getvar 从未下发 → 不会进 15s 阻塞路径。
        self.assertEqual(e.calls, [["fastboot", "devices"]])

    def test_reboot_no_device_fails_fast_without_reboot(self):
        e = FakeExec("")
        with self.assertRaises(MCPError) as cm:
            fastboot.fastboot_reboot({"target": "recovery", "wait": False}, _ctx(e))
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)
        self.assertTrue(all("reboot" not in c for c in e.calls))

    def test_missing_serial_absent_fails_fast(self):
        e = FakeExec(_ONE)
        with self.assertRaises(MCPError) as cm:
            fastboot.fastboot_getvar({"var": "current-slot", "serial": "NOPE"}, _ctx(e))
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)
        self.assertEqual(e.calls, [["fastboot", "devices"]])


if __name__ == "__main__":
    unittest.main()
