"""test_reboot_wait.py —— 功能①「重启后状态确认」单测。

覆盖：
- `_common._wait_for_mode`（模块级纯函数式共享轮询助手）：
  adb 侧（recovery/system）、fastboot 侧（bootloader/fastboot）、edl 侧（9008 枚举）、
  超时如实 confirmed:false、未知 target 立即返回、观察瞬断不算错误。
- `fastboot_reboot` wait=true（默认）下发成功后等目标态出现并确认；
  wait=false 立即返回 {target, waitFor}（不加等待字段）。

绝不抛错：超时 → confirmed:false + 最后观察态（如实），绝不编造成功。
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

_SN = "SN001"


class _Res:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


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


class AdbTransport:
    """device_inventory 按序返回观察到的 adb 侧 mode（供「等目标态出现」测试驱动）。"""

    def __init__(self, modes, serial=_SN):
        self._seq = list(modes)
        self._i = 0
        self._serial = serial
        self.inventory_calls = 0

    def device_inventory(self):
        self.inventory_calls += 1
        m = self._seq[min(self._i, len(self._seq) - 1)] if self._seq else None
        self._i += 1
        if m is None:
            return {"devices": [], "connectableCount": 0, "targetSerial": None, "ambiguous": False}
        return {"devices": [{"serial": self._serial, "state": m, "mode": m}],
                "connectableCount": 1, "targetSerial": self._serial, "ambiguous": False}


class FbExec:
    """`fastboot devices` 返回 present/absent；记录调用。"""

    def __init__(self, present=True):
        self.present = present
        self.calls = []

    def find_command(self, name):
        return name

    def run_host(self, argv, *, timeout_ms=None):
        self.calls.append(list(argv))
        out = f"{_SN}\tfastboot\n" if self.present else ""
        return _Res(0, out, "")


class FakeEdlSession:
    def __init__(self, devices=()):
        self.config = FakeCfg()
        self._devices = list(devices)

    def enumerate_fn(self, *, config=None):
        return list(self._devices)


def _wait_cfg():
    return FakeCfg(**{"transport.poll_interval_ms": 1, "transport.reboot_wait_timeout_ms": 60})


class TestWaitForModePure(unittest.TestCase):
    """模块级 `_wait_for_mode(ctx, serial, target, timeout_ms)` 纯函数式行为。"""

    def test_adb_confirmed_recovery(self):
        t = AdbTransport(["system", "recovery"])
        ctx = ToolContext(config=_wait_cfg(), transport=t, exec=FbExec(), state=None, policy=None)
        confirmed, mode, elapsed = _common._wait_for_mode(ctx, _SN, "recovery", 60)
        self.assertTrue(confirmed)
        self.assertEqual(mode, "recovery")
        self.assertIsInstance(elapsed, int)

    def test_adb_confirmed_system(self):
        t = AdbTransport(["recovery", "system"])
        ctx = ToolContext(config=_wait_cfg(), transport=t, exec=FbExec(), state=None, policy=None)
        confirmed, mode, _ = _common._wait_for_mode(ctx, _SN, "system", 60)
        self.assertTrue(confirmed)
        self.assertEqual(mode, "system")

    def test_adb_timeout_reports_last_observed_honestly(self):
        # 恒停留 system（永不到 recovery）→ confirmed:false + 最后观察态 system（不编造）。
        t = AdbTransport(["system"])
        ctx = ToolContext(config=_wait_cfg(), transport=t, exec=FbExec(), state=None, policy=None)
        confirmed, mode, elapsed = _common._wait_for_mode(ctx, _SN, "recovery", 60)
        self.assertFalse(confirmed)
        self.assertEqual(mode, "system")
        self.assertIsInstance(elapsed, int)

    def test_fastboot_confirmed(self):
        exec_ = FbExec(present=True)
        ctx = ToolContext(config=_wait_cfg(), transport=AdbTransport([]), exec=exec_, state=None, policy=None)
        confirmed, mode, _ = _common._wait_for_mode(ctx, _SN, "bootloader", 60)
        self.assertTrue(confirmed)
        self.assertEqual(mode, "fastboot")

    def test_fastboot_not_present_timeout(self):
        exec_ = FbExec(present=False)
        ctx = ToolContext(config=_wait_cfg(), transport=AdbTransport([]), exec=exec_, state=None, policy=None)
        confirmed, mode, _ = _common._wait_for_mode(ctx, _SN, "bootloader", 60)
        self.assertFalse(confirmed)
        self.assertEqual(mode, "unknown")

    def test_edl_confirmed(self):
        ctx = ToolContext(config=_wait_cfg(), transport=AdbTransport([]), exec=FbExec(), state=None, policy=None)
        ctx.edl_session = FakeEdlSession(devices=["dev1"])
        confirmed, mode, _ = _common._wait_for_mode(ctx, _SN, "edl", 60)
        self.assertTrue(confirmed)
        self.assertEqual(mode, "edl")

    def test_edl_not_present_timeout(self):
        ctx = ToolContext(config=_wait_cfg(), transport=AdbTransport([]), exec=FbExec(), state=None, policy=None)
        ctx.edl_session = FakeEdlSession(devices=[])
        confirmed, mode, _ = _common._wait_for_mode(ctx, _SN, "edl", 60)
        self.assertFalse(confirmed)
        self.assertEqual(mode, "unknown")

    def test_unknown_target_returns_immediately(self):
        ctx = ToolContext(config=_wait_cfg(), transport=AdbTransport([]), exec=FbExec(), state=None, policy=None)
        confirmed, mode, elapsed = _common._wait_for_mode(ctx, _SN, "bogus", 60)
        self.assertFalse(confirmed)
        self.assertEqual(mode, "unknown")
        self.assertEqual(elapsed, 0)

    def test_observation_gap_is_not_an_error(self):
        # 目标瞬断（观察不到）→ 不算错误，如实 confirmed:false + mode=unknown（不冒充）。
        t = AdbTransport([None, None])
        ctx = ToolContext(config=_wait_cfg(), transport=t, exec=FbExec(), state=None, policy=None)
        confirmed, mode, _ = _common._wait_for_mode(ctx, _SN, "recovery", 60)
        self.assertFalse(confirmed)
        self.assertEqual(mode, "unknown")


class _Token:
    """两段式闸门助手：先 dry-run 取令牌，再带令牌真执行（计划哈希必须一致）。"""

    @staticmethod
    def plan(ctx, params):
        out = fastboot.fastboot_reboot(dict(params), ctx)
        assert out.get("executed") is False, f"无令牌必须只回计划，实际: {out}"
        return out["confirmToken"]


class TestFastbootRebootGate(unittest.TestCase):
    """闸三回归（live smoke 实机缺陷 N2）：无 confirmToken 绝不下发 reboot。"""

    def test_no_token_returns_plan_and_never_reboots(self):
        exec_ = FbExec(present=True)
        ctx = ToolContext(
            config=_wait_cfg(), transport=AdbTransport([]), exec=exec_, state=None,
            policy=PolicyEngine(_wait_cfg()),
        )
        out = fastboot.fastboot_reboot({"target": "recovery", "wait": False}, ctx)
        self.assertFalse(out["executed"])
        self.assertTrue(out["confirm_required"])
        self.assertTrue(out["confirmToken"])
        self.assertEqual(out["level"], "L2")
        self.assertTrue(all("reboot" not in c for c in exec_.calls))

    def test_token_round_trip_executes(self):
        exec_ = FbExec(present=True)
        ctx = ToolContext(
            config=_wait_cfg(), transport=AdbTransport([]), exec=exec_, state=None,
            policy=PolicyEngine(_wait_cfg()),
        )
        token = _Token.plan(ctx, {"target": "recovery", "wait": False})
        out = fastboot.fastboot_reboot(
            {"target": "recovery", "wait": False, "confirmToken": token}, ctx
        )
        self.assertEqual(out, {"target": "recovery", "waitFor": "recovery"})
        self.assertIn(["fastboot", "-s", _SN, "reboot", "recovery"], exec_.calls)

    def test_bogus_token_not_authorized(self):
        exec_ = FbExec(present=True)
        ctx = ToolContext(
            config=_wait_cfg(), transport=AdbTransport([]), exec=exec_, state=None,
            policy=PolicyEngine(_wait_cfg()),
        )
        with self.assertRaises(MCPError) as cm:
            fastboot.fastboot_reboot(
                {"target": "recovery", "wait": False, "confirmToken": "deadbeef"}, ctx
            )
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)
        self.assertTrue(all("reboot" not in c for c in exec_.calls))

    def test_edl_requires_second_confirm(self):
        exec_ = FbExec(present=True)
        ctx = ToolContext(
            config=_wait_cfg(), transport=AdbTransport([]), exec=exec_, state=None,
            policy=PolicyEngine(_wait_cfg()),
        )
        with self.assertRaises(MCPError) as cm:
            fastboot.fastboot_reboot({"target": "edl", "wait": False}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.LEVEL_UPGRADE_REQUIRED)
        self.assertTrue(all("reboot" not in c for c in exec_.calls))


class TestFastbootRebootWait(unittest.TestCase):
    """fastboot_reboot 集成：wait=true 走共享轮询助手确认目标态。"""

    def test_wait_confirmed_when_system_appears(self):
        exec_ = FbExec(present=True)
        # 设备先在 fastboot（adb 枚举不到），reboot 后 adb 侧出现 system 态。
        t = AdbTransport([None, "system"])
        ctx = ToolContext(
            config=_wait_cfg(), transport=t, exec=exec_, state=None,
            policy=PolicyEngine(_wait_cfg()),
        )
        token = _Token.plan(ctx, {"target": "system"})
        out = fastboot.fastboot_reboot({"target": "system", "confirmToken": token}, ctx)
        self.assertTrue(out["confirmed"])
        self.assertEqual(out["mode"], "system")
        self.assertEqual(out["waitFor"], "system")
        self.assertIsInstance(out["elapsedMs"], int)
        # system 不带后缀（fastboot reboot 默认即 system）；目标 serial 一律 `-s` 透传。
        self.assertIn(["fastboot", "-s", _SN, "reboot"], exec_.calls)

    def test_wait_false_returns_immediate(self):
        exec_ = FbExec(present=True)
        ctx = ToolContext(
            config=_wait_cfg(), transport=AdbTransport([]), exec=exec_, state=None,
            policy=PolicyEngine(_wait_cfg()),
        )
        # 计划哈希含 wait，两段调用须同参。
        token = _Token.plan(ctx, {"target": "recovery", "wait": False})
        out = fastboot.fastboot_reboot(
            {"target": "recovery", "wait": False, "confirmToken": token}, ctx
        )
        self.assertEqual(out, {"target": "recovery", "waitFor": "recovery"})

    def test_wait_timeout_reports_unconfirmed(self):
        exec_ = FbExec(present=True)
        # 设备恒在 fastboot（adb 侧永无 system）→ 超时如实 confirmed:false。
        t = AdbTransport([None, None])
        ctx = ToolContext(
            config=_wait_cfg(), transport=t, exec=exec_, state=None,
            policy=PolicyEngine(_wait_cfg()),
        )
        token = _Token.plan(ctx, {"target": "system"})
        out = fastboot.fastboot_reboot({"target": "system", "confirmToken": token}, ctx)
        self.assertFalse(out["confirmed"])
        self.assertEqual(out["mode"], "unknown")
        self.assertEqual(out["waitFor"], "system")


if __name__ == "__main__":
    unittest.main()
