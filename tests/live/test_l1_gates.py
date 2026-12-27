"""L1 实机回归：需设备端辅助脚本 / dry-run 令牌门断言。

覆盖清单 #4(recovery 域) / #5(缺脚本错误形态) / #6(refresh:true) / #10(probe_push dry-run)。
写工具一律 **只做 dry-run**：绝不携带 confirmToken（harness 层机械拦截）。
"""

from __future__ import annotations

import os
import tempfile

from live_harness import (
    ErrorCode,
    LiveSmokeTest,
    adb_device,
    assert_structured_error,
    check_or_defect,
    device_mode,
    layer,
    needs_device,
    needs_mode,
)


# =====================================================================
# #4 recovery_screenshot：按 mode 分派 —— recovery 域 → DRM/skyward_capture
# =====================================================================
@layer("L1")
class TestRecoveryScreenshotRecoveryDomain(LiveSmokeTest):
    @layer("L1")
    @needs_mode("recovery")
    def test_recovery_domain_produces_png_verified_false(self):
        fd, local = tempfile.mkstemp(prefix="adm_live_shot_", suffix=".png")
        os.close(fd)
        os.unlink(local)
        try:
            res = self.call("recovery_screenshot", {"pullLocal": local})
            self.assertIn("localPath", res)
            self.assertTrue(os.path.exists(local), f"PNG 未落盘: {local}")
            self.assertGreater(os.path.getsize(local), 0, "PNG 为空文件")
            self.assertIn(res.get("channel"), ("drm_probe", "skyward_capture"),
                          f"recovery 域应走 DRM/skyward 通道: {res}")
            self.assertIsInstance(res.get("width"), int)
            self.assertIsInstance(res.get("height"), int)
            self.assertGreater(res.get("width", 0), 0, f"width 无效: {res}")
            self.assertGreater(res.get("height", 0), 0, f"height 无效: {res}")
            # 诚实标注：本通道 unverified → verified 必须为 false（不得冒充已验证）
            self.assertIs(res.get("verified"), False, f"verified 必须是 false: {res}")
            self.assertIn("remoteCleanupOk", res, "应回报远端帧文件清理结果")
        finally:
            if os.path.exists(local):
                os.unlink(local)

    @layer("L1")
    @needs_mode("recovery")
    def test_recovery_screenshot_is_readonly_no_token_needed(self):
        """recovery_screenshot 是 L0 只读工具，不该要求确认令牌。"""
        payload = self.call_payload("recovery_screenshot", {})
        if payload.get("ok"):
            self.assertNotIn("confirm_required", payload["result"],
                             f"只读截图不该要令牌: {payload['result']}")
        else:
            assert_structured_error(self, payload)


# =====================================================================
# #4 system 域：screencap 路径（需 system 态设备，否则 SKIP）—— L2 侧另测
# =====================================================================


# =====================================================================
# #5 缺设备端 /tmp/.adm_*.sh 脚本时的错误形态
# =====================================================================
@layer("L1")
class TestMissingScriptErrorShape(LiveSmokeTest):
    """模拟「设备端辅助脚本缺失」（exit 127）的错误形态：优雅 + 不崩溃。

    任务约定：**只断言错误形态优雅 + 不崩溃**；若发现仍误报，
    记入报告『待修缺陷』、不改 src。
    """

    @layer("L1")
    @needs_device
    def test_missing_helper_script_is_graceful_not_bare_retryable(self):
        from android_debug_mcp.errors import MCPError
        from android_debug_mcp.tools._common import read_only_snapshot, run_script_checked

        _, ctx = self._ctx()
        base = read_only_snapshot(ctx)
        serial = base["serial"]
        missing = ("/tmp" if base.get("modeEvidence", {}).get("adbTransport") == "recovery"
                   else "/data/local/tmp") + "/.adm_missing_on_purpose_zz.sh"
        try:
            run_script_checked(ctx, serial, missing, ["x"], what="live 缺脚本探测")
        except MCPError as exc:
            # 缺脚本属环境类问题：TOOL_MISSING（专职码）或 BUSINESS_FAILURE（旧形态）均可，
            # 但绝不能是静默成功、也不能标成 retryable。
            self.assertIn(
                exc.code, (ErrorCode.TOOL_MISSING, ErrorCode.BUSINESS_FAILURE),
                f"缺脚本应 TOOL_MISSING/BUSINESS_FAILURE: {exc.code}",
            )
            self.assertTrue(exc.message, "缺 message")
            self.assertIn("缺", exc.message + exc.hint, "缺脚本错误应显式说明是『缺』脚本")
            self.assertTrue(exc.hint, "缺 hint（需可操作指引）")
            self.assertIn(exc.actionable, ("retryable", "needs_confirm", "needs_backup", "blocker"))
            # 关键回归点：exit=127 的环境类失败绝不能标成 retryable（否则上层无脑重试）
            self.assertNotEqual(
                exc.actionable, "retryable",
                f"缺脚本 exit=127 被标成 retryable（误报，会诱导无效重试）: {exc}",
            )
            # 关键回归点：hint 应指路「补脚本/探针」的入口 probe_push（清单 #5 要求）
            check_or_defect(
                self, "probe_push" in exc.hint or "探针" in exc.hint,
                "N5-missing-script-hint",
                "缺设备端 /tmp/.adm_*.sh 脚本时 hint 未指引 probe_push/探针入口，"
                f"只给通用提示（code={exc.code.value} hint={exc.hint[:160]!r}）",
            )
            return
        except Exception as exc:  # noqa: BLE001
            self.fail(f"缺脚本必须给结构化 MCPError，实得 {type(exc).__name__}: {exc}")
        self.fail("缺脚本却未报错（静默成功是本项目明令禁止的最危险形态）")

    def _ctx(self):
        from live_harness import get_context

        return get_context()


# =====================================================================
# #6 device_status refresh:true：缺 state 探针脚本时错误形态优雅；不把 unknown 当可信
# =====================================================================
@layer("L1")
class TestDeviceStatusRefresh(LiveSmokeTest):
    @layer("L1")
    @needs_device
    def test_refresh_true_graceful_and_honest_about_unknown(self):
        payload = self.call_payload("device_status", {"refresh": True})
        if not payload.get("ok"):
            # 缺探针脚本 → 必须是结构化错误（不静默、不把 unknown 当可信）
            err = assert_structured_error(
                self, payload,
                forbid_actionable=("retryable",),
            )
            self.assertTrue(err.get("message"))
            return
        res = payload["result"]
        self.assertTrue(res.get("serial"))
        self.assertIn(res.get("mode"), ("system", "recovery", "fastboot", "edl", "unknown"))
        self.assertIn("rootLevel", res, "refresh 快照应含 rootLevel")
        data = res.get("data")
        self.assertIsInstance(data, dict, f"缺 data 段: {res}")
        self.assertIn("mounted", data, f"data 缺 mounted: {data}")
        # 不把 unknown 当未挂载：mounted=False 必须有探针证据（fsType 非 None）
        mounted = data.get("mounted")
        self.assertIn(mounted, (True, False, None), f"data.mounted 非法: {data}")
        check_or_defect(
            self,
            mounted is not False or data.get("fsType") is not None,
            "N6-data-mounted-no-evidence",
            f"data.mounted=False 却无探针证据（fsType=None）——疑似把 unknown 当未挂载: {data}",
        )

    @layer("L1")
    @needs_device
    def test_refresh_does_not_silently_trust_unknown(self):
        """unknown 必须显式呈现，不能被当成可信值返回。"""
        payload = self.call_payload("device_status", {"refresh": True, "detail": True})
        if not payload.get("ok"):
            assert_structured_error(self, payload)
            return
        res = payload["result"]
        if res.get("mode") == "unknown":
            self.assertIn(
                "unknown", str(res).lower(),
                "mode=unknown 时快照必须显式暴露 unknown，不得伪装成已判定",
            )


# =====================================================================
# #10 probe_push：不带令牌 → executed:false + confirm_required:true（dry-run 计划）
# =====================================================================
@layer("L1")
class TestProbePushDryRunGate(LiveSmokeTest):
    @layer("L1")
    @needs_device
    def test_no_token_yields_dry_run_plan_and_token(self):
        from android_debug_mcp.tools.probe import probe_binary_path

        _, ctx = self._ctx()
        local_binary = str(probe_binary_path(ctx))
        self.assertTrue(os.path.isfile(local_binary), f"探针二进制缺失: {local_binary}")
        res = self.call("probe_push", {"localBinary": local_binary})
        self.assertIsInstance(res, dict)
        self.assertFalse(res.get("executed"), f"未带令牌却被执行: {res}")
        self.assertTrue(res.get("confirm_required"), f"未要求确认令牌: {res}")
        self.assertEqual(res.get("actionable"), "needs_confirm", f"actionable 应为 needs_confirm: {res}")
        self.assertTrue(res.get("confirmToken"), f"未签发一次性令牌: {res}")
        plan = res.get("would_run") or {}
        self.assertEqual(plan.get("tool"), "probe_push", f"plan.tool 不对: {plan}")
        self.assertTrue(str(plan.get("remotePath", "")).startswith("/tmp/"),
                        f"探针应落 /tmp: {plan}")
        self.assertTrue(plan.get("sha256"), f"plan 缺 sha256: {plan}")
        self.assertGreater(int(plan.get("bytes") or 0), 0, f"plan.bytes 无效: {plan}")

    @layer("L1")
    @needs_device
    def test_state_probe_data_field_not_unknown_as_unmounted(self):
        """state 探针对 /data 的判定：unknown 不得被当成「未挂载」（需 refresh 后看 data）。"""
        payload = self.call_payload("device_status", {"refresh": True})
        if not payload.get("ok"):
            assert_structured_error(self, payload)
            return
        data = (payload["result"].get("data") or {})
        self.assertIn("mounted", data)
        mounted = data.get("mounted")
        self.assertIn(mounted, (True, False, None))
        # mounted=False 必须伴随探针跑过的证据；mounted=None 才是诚实 unknown
        if mounted is False:
            self.assertIsNotNone(
                data.get("fsType"),
                f"data.mounted=False 但 fsType=None（把 unknown 当未挂载）: {data}",
            )
        # recovery/system 都不得静默宣称 writable=True 而无依据
        if data.get("writable") is True:
            self.assertIs(mounted, True, f"writable=True 却 mounted 非 True: {data}")

    def _ctx(self):
        from live_harness import get_context

        return get_context()
