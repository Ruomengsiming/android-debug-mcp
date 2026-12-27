"""L2 实机回归：需特定域（fastboot 态 / system 态）。

覆盖清单 #3(fastboot getvar 解析) / #4(system 域 screencap)。
无对应域 → 优雅 SKIP（fastboot 项有 30–40s 窗口，超时即 SKIP）。
"""

from __future__ import annotations

import os
import tempfile

from live_harness import (
    LiveSmokeTest,
    assert_structured_error,
    fastboot_device,
    fastboot_wait_seconds,
    layer,
    needs_device,
    needs_fastboot,
    needs_mode,
)


# =====================================================================
# #3 fastboot_getvar 解析：AOSP fastboot 把 getvar 写 stderr
# =====================================================================
@layer("L2")
class TestFastbootGetvarStderrFallback(LiveSmokeTest):
    """command_output 回落逻辑：stdout 空则回落 stderr（MIX4 实机根因）。

    * 无 fastboot 态设备：本类全 SKIP（30–40s 窗口内没等到就 SKIP）。
    * 有 fastboot 态设备：真跑 getvar，断言取到非空值 —— 这是回落逻辑在真机上的回归证明。
    """

    @layer("L2")
    def test_command_output_fallback_logic_present(self):
        """结构性护栏：回落实现必须存在（防被重构掉）。不依赖设备，永远可跑。"""
        from android_debug_mcp.tools import _common

        self.assertTrue(hasattr(_common, "command_output"), "command_output 辅助函数被删掉了")
        from android_debug_mcp.tools import fastboot as fb_mod

        src = open(fb_mod.__file__, "r", encoding="utf-8").read()
        self.assertIn("command_output", src, "fastboot_getvar 不再经 command_output 取值")
        # 回落语义：stdout 空 → 用 stderr
        helper_src = open(_common.__file__, "r", encoding="utf-8").read()
        self.assertIn("stderr", helper_src, "command_output 不再回落 stderr")

    @layer("L2")
    @needs_fastboot
    def test_getvar_value_nonempty_on_fastboot_device(self):
        """真机验证：getvar 必须取回非空值（回落逻辑生效，不再静默 value:""）。"""
        serial = fastboot_device()
        for var in ("current-slot", "slot-count", "product", "version"):
            with self.subTest(var=var):
                try:
                    res = self.call("fastboot_getvar", {"var": var, "serial": serial})
                except Exception as exc:  # noqa: BLE001
                    from android_debug_mcp.errors import MCPError

                    if isinstance(exc, MCPError):
                        # 设备在预检后离开 fastboot 态：结构化拒绝也算优雅
                        self.assertTrue(exc.hint, f"缺 hint: {exc}")
                        continue
                    raise
                self.assertIn("value", res, f"缺 value: {res}")
                self.assertNotEqual(res.get("value"), "",
                                    f"fastboot getvar {var} 取回空值（stderr 回落失效回归）: {res}")

    @layer("L2")
    @needs_fastboot
    def test_getvar_partition_var_with_colon(self):
        """var 名含冒号（partition-type:*）须按 ': ' 切分，实机回归。"""
        serial = fastboot_device()
        try:
            res = self.call("fastboot_getvar", {"var": "has-slot:boot", "serial": serial})
        except Exception as exc:  # noqa: BLE001
            from android_debug_mcp.errors import MCPError

            if isinstance(exc, MCPError):
                self.assertTrue(exc.hint)
                return
            raise
        self.assertIn("value", res)
        self.assertIn(res.get("value"), ("0", "1"), f"has-slot:boot 取值异常: {res}")


# =====================================================================
# #4 system 域：logs_screenshot（screencap）路径
# =====================================================================
@layer("L2")
class TestScreenshotSystemDomain(LiveSmokeTest):
    @layer("L2")
    @needs_mode("system")
    def test_system_domain_screencap_produces_png(self):
        fd, local = tempfile.mkstemp(prefix="adm_live_sys_shot_", suffix=".png")
        os.close(fd)
        os.unlink(local)
        try:
            res = self.call("logs_screenshot", {"pullLocal": local})
            self.assertTrue(os.path.exists(local), f"PNG 未落盘: {local}")
            self.assertGreater(os.path.getsize(local), 0, "PNG 为空")
            self.assertIn("localPath", res)
        finally:
            if os.path.exists(local):
                os.unlink(local)

    @layer("L2")
    @needs_mode("system")
    def test_system_domain_recovery_screenshot_refuses_with_pointer(self):
        """mode 分派：system 域下 recovery_screenshot 必须拒绝并指路 logs_screenshot。"""
        err = self.expect_mcp_error("recovery_screenshot", {})
        self.assertEqual(err.code.value, "WRONG_MODE", f"应 WRONG_MODE: {err.code}")
        self.assertIn("logs_screenshot", (err.hint + err.message),
                      "拒绝时应指路 logs_screenshot（system→screencap 分派）")

    @layer("L2")
    def test_recovery_domain_refuses_logs_screenshot(self):
        """反向分派：recovery 域下 logs_screenshot 应 WRONG_MODE 并指路 recovery_screenshot。"""
        from live_harness import device_mode

        if device_mode() != "recovery":
            self.skipTest("仅 recovery 域验证反向分派")
        err = self.expect_mcp_error("logs_screenshot", {})
        self.assertEqual(err.code.value, "WRONG_MODE", f"应 WRONG_MODE: {err.code}")
        self.assertTrue(err.hint, "缺 hint")


# =====================================================================
# #2 补充：fastboot_reboot 在 fastboot 域 + 无令牌的 dry-run 计划形态
# =====================================================================
@layer("L2")
class TestFastbootRebootDryRunPlan(LiveSmokeTest):
    @layer("L2")
    @needs_fastboot
    def test_no_token_yields_plan_not_reboot(self):
        """fastboot 态下不带令牌：必须停在 dry-run 计划，绝不能下发 reboot。

        **默认 SKIP（显式 opt-in）**：N2-reboot-gate-broken 已修复（工具层升 L2
        走令牌门，无令牌只回计划）。探针仍默认关闭——若闸门未来回退，本用例
        会真实重启设备；仅在 ``ADM_SMOKE_REBOOT_GATE_PROBE=1`` 时运行。
        """
        if os.environ.get("ADM_SMOKE_REBOOT_GATE_PROBE") != "1":
            self.skipTest(
                "reboot 闸门探针默认关闭（闸门已修复，但若回退本用例会真重启设备）；"
                "确认可接受设备被重启后再设 ADM_SMOKE_REBOOT_GATE_PROBE=1"
            )
        from android_debug_mcp.errors import MCPError

        try:
            res = self.call("fastboot_reboot", {"target": "recovery"})
        except MCPError as exc:
            self.assertTrue(exc.hint, f"缺 hint: {exc}")
            self.assertNotEqual(exc.code.value, "BUSINESS_FAILURE",
                                f"未带令牌却下发后失败（疑似真发了 reboot）: {exc}")
            return
        self.assertIsInstance(res, dict)
        if "executed" in res:
            self.assertFalse(res["executed"], f"未带令牌却被执行: {res}")
        self.assertNotIn("confirmed", res, f"未带令牌却等待/确认了重启: {res}")
