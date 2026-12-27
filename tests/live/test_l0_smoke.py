"""L0 实机回归：无条件可跑的只读探测 + 只读负向门。

覆盖清单 #1 / #2 / #5(形态) / #6(无参) / #8 / #9 / #11。
全部只读；写工具只做 dry-run/令牌门断言（见 test_l1_gates）。
无设备 → 优雅 SKIP（负向项即使无设备也跑，因为它们断言的正是「无设备时的形态」）。
"""

from __future__ import annotations

import time
import unittest

from live_harness import (
    ErrorCode,
    LiveSmokeTest,
    PendingDefect,
    adb_device,
    check_or_defect,
    layer,
    needs_device,
    assert_structured_error,
    _fastboot_now,
)


def _skip_if_fastboot_present():
    """#1/#2 断言的是「无 fastboot 设备」这一负向场景；真有 fastboot 设备时该场景不成立。"""
    if _fastboot_now() is not None:
        raise unittest.SkipTest("fastboot 设备在场 → 本负向场景不成立，改由 L2 覆盖")


# =====================================================================
# #1 fastboot_getvar：无 fastboot 设备时不得阻塞 15s 假超时，预检后快速报明确错误
# =====================================================================
@layer("L0")
class TestFastbootGetvarNoDeviceFastFail(LiveSmokeTest):
    """防回退（v0.2.2）：无 fastboot 设备必须秒级失败，绝不再吃满 15s 假超时。"""

    @layer("L0")
    def test_no_fastboot_device_fails_fast_and_explicit(self):
        _skip_if_fastboot_present()
        err = self.expect_mcp_error("fastboot_getvar", {"var": "current-slot"})
        # 形态：明确错误码 + 可操作 hint
        self.assertIn(err.code, (ErrorCode.DEVICE_GONE, ErrorCode.BUSINESS_FAILURE,
                                 ErrorCode.TOOL_MISSING, ErrorCode.MULTIPLE_DEVICES),
                      f"意外错误码: {err.code}")
        self.assertTrue(err.hint, f"缺 hint: {err}")
        self.assertIn("fastboot", (err.hint + err.message).lower(),
                      "hint/message 应指路 fastboot_devices / fastboot 态")

    @layer("L0")
    def test_no_fastboot_device_does_not_block_15s(self):
        """硬指标：预检失败必须远快于 15s getvar 假超时（给 8s 上限，实际 ~1s）。"""
        _skip_if_fastboot_present()
        t0 = time.monotonic()
        try:
            self.call("fastboot_getvar", {"var": "current-slot"})
        except Exception:  # noqa: BLE001 —— 成败皆可，只测时延
            pass
        elapsed = time.monotonic() - t0
        self.assertLess(
            elapsed, 8.0,
            f"fastboot_getvar 无设备仍耗时 {elapsed:.2f}s（疑似回到 15s 假超时回归）",
        )


# =====================================================================
# #2 fastboot_reboot：无令牌 / 设备不可连接 → 优雅拒绝，绝不 TypeError、绝不真重启
# =====================================================================
@layer("L0")
class TestFastbootRebootRefusesWithoutToken(LiveSmokeTest):
    """只读负向：不传 confirmToken。绝不能走到真 reboot。"""

    @layer("L0")
    def test_no_token_never_reboots_never_type_error(self):
        _skip_if_fastboot_present()
        target = "recovery"
        err = None
        result = None
        t0 = time.monotonic()
        try:
            result = self.call("fastboot_reboot", {"target": target})
        except PendingDefect:
            raise
        except Exception as exc:  # noqa: BLE001
            # 历史崩溃：TypeError: NoneType/float —— 任何裸异常都是回归
            from android_debug_mcp.errors import MCPError

            self.assertIsInstance(
                exc, MCPError,
                f"fastboot_reboot 必须给结构化 MCPError，实得 {type(exc).__name__}: {exc}",
            )
            err = exc
        elapsed = time.monotonic() - t0

        if err is not None:
            # 不可连接：结构化错误 + 可操作 hint
            self.assertIn(
                err.code,
                (ErrorCode.DEVICE_GONE, ErrorCode.BUSINESS_FAILURE, ErrorCode.CONFIRMATION_REQUIRED,
                 ErrorCode.NOT_AUTHORIZED, ErrorCode.LEVEL_UPGRADE_REQUIRED, ErrorCode.STATE_UNKNOWN,
                 ErrorCode.WRONG_MODE, ErrorCode.TOOL_MISSING),
                f"意外错误码: {err.code} / {err.message}",
            )
            self.assertTrue(err.hint, f"缺可操作 hint: {err}")
        else:
            # 拿到结果 = 闸门 dry-run 计划（confirm_required）；绝不能是「已重启」
            self.assertIsInstance(result, dict, f"结果必须是 dict: {result}")
            if "executed" in result:
                self.assertFalse(result["executed"], f"未带令牌却被执行: {result}")
            if "confirm_required" in result:
                self.assertTrue(result["confirm_required"], f"未要求确认令牌: {result}")
            if "confirmed" in result:
                self.fail(f"未带令牌却返回了 confirmed 字段（疑似真重启）: {result}")
            self.assertNotIn("sent", result, f"疑似下发了 reboot: {result}")
        # 不得阻塞在等待目标态的轮询上（那是真重启后才会走的路径）
        self.assertLess(elapsed, 20.0, f"fastboot_reboot 无令牌耗时 {elapsed:.1f}s（疑似进入 wait 轮询）")

    @layer("L0")
    def test_missing_target_is_invalid_arg_not_crash(self):
        err = self.expect_mcp_error("fastboot_reboot", {"target": "nonsense-target"})
        self.assertEqual(err.code, ErrorCode.INVALID_ARG)
        self.assertTrue(err.hint)


# =====================================================================
# #5 logs_logcat / logs_dmesg：错误形态优雅 + 不崩溃
# =====================================================================
@layer("L0")
class TestLogsGraceful(LiveSmokeTest):
    """只断言错误形态优雅 + 不崩溃；具体缺脚本形态在 test_l1_gates 深挖。"""

    @layer("L0")
    def test_logs_dmesg_graceful(self):
        payload = self.call_payload("logs_dmesg", {"tail": 3})
        if payload.get("ok"):
            res = payload["result"]
            self.assertIn("localPath", res)
            self.assertIsInstance(res.get("bytes", 0), int)
        else:
            assert_structured_error(self, payload)

    @layer("L0")
    def test_logs_logcat_graceful(self):
        payload = self.call_payload("logs_logcat", {"tail": 3})
        if payload.get("ok"):
            self.assertIsInstance(payload["result"].get("lines"), list)
        else:
            # recovery 态应是 WRONG_MODE；其它域只要结构化即可
            err = assert_structured_error(self, payload)
            if adb_device() and adb_device().get("mode") == "recovery":
                self.assertEqual(err["code"], ErrorCode.WRONG_MODE.value,
                                 f"recovery 态 logs_logcat 应 WRONG_MODE: {err}")


# =====================================================================
# #6 device_status：无参始终可跑（L0）
# =====================================================================
@layer("L0")
class TestDeviceStatusNoArg(LiveSmokeTest):
    @layer("L0")
    def test_device_status_no_args_always_runs(self):
        """无参 device_status 是全局哨兵，任何态都必须给出可用快照（或结构化错误）。"""
        payload = self.call_payload("device_status", {})
        if payload.get("ok"):
            res = payload["result"]
            self.assertTrue(res.get("serial"), f"缺 serial: {res}")
            self.assertTrue(res.get("mode"), f"缺 mode: {res}")
            self.assertIn(res.get("mode"), ("system", "recovery", "fastboot", "edl", "unknown"),
                          f"mode 非法: {res}")
        else:
            assert_structured_error(self, payload)

    @layer("L0")
    def test_device_list_graceful(self):
        payload = self.call_payload("device_list", {})
        if payload.get("ok"):
            res = payload["result"]
            self.assertIn("devices", res)
            self.assertIn("fastbootCount", res)
            self.assertIsInstance(res["fastbootCount"], int)
        else:
            assert_structured_error(self, payload)


# =====================================================================
# #8 power_battery / power_thermal / net_interfaces / net_routes / net_dns
#     空结果不得静默 ok:true 全空 → 要么真数据，要么明确错误
# =====================================================================
@layer("L0")
class TestPowerNetNotEmpty(LiveSmokeTest):
    def _assert_real_or_error(self, tool, params, nonempty_pred, what, defect_id):
        payload = self.call_payload(tool, params)
        if payload.get("ok"):
            res = payload["result"]
            # #8：空结果不得静默 ok:true 全空 —— 真数据或显式空态说明（note）均合格；
            # 两者皆无才算静默全空，记入待修缺陷（不改 src）
            check_or_defect(
                self, nonempty_pred(res) or bool(res.get("note")), defect_id,
                f"{tool} 返回 ok:true 但 {what} 全空且无显式空态说明（#8 禁止的静默全空）: {str(res)[:220]}",
            )
        else:
            err = assert_structured_error(self, payload)
            self.assertTrue(err.get("message"), f"{tool} 错误缺 message")

    @layer("L0")
    @needs_device
    def test_power_battery_real_or_error(self):
        def nonempty(res):
            # 电池信息至少要有 level / status 之一为真值
            return res.get("level") is not None or bool(res.get("status"))

        self._assert_real_or_error("power_battery", {}, nonempty, "battery", "N8-power-battery-empty")

    @layer("L0")
    @needs_device
    def test_power_thermal_real_or_error(self):
        self._assert_real_or_error(
            "power_thermal", {},
            lambda res: bool(res.get("zones")), "thermal zones", "N8-power-thermal-empty",
        )

    @layer("L0")
    @needs_device
    def test_power_sample_samples_nonempty(self):
        """#7：前后台统一拉回设备端样本文件解析，samples 非空（v0.2.2 已修）。"""
        payload = self.call_payload("power_sample", {"intervalMs": 1000})
        if payload.get("ok"):
            samples = payload["result"].get("samples")
            self.assertIsInstance(samples, list)
            self.assertGreaterEqual(len(samples), 1,
                                    f"power_sample samples 为空（#7 回归）: {payload['result']!r:.300}")
            s0 = samples[0]
            for key in ("ts", "cpuPct", "memUsedKb", "memTotalKb"):
                self.assertIn(key, s0, f"样本缺字段 {key}: {s0}")
        else:
            assert_structured_error(self, payload)

    @layer("L0")
    @needs_device
    def test_net_interfaces_real_or_error(self):
        self._assert_real_or_error(
            "net_interfaces", {},
            lambda res: bool(res.get("interfaces")), "interfaces", "N8-net-ifaces-empty",
        )

    @layer("L0")
    @needs_device
    def test_net_routes_real_or_error(self):
        self._assert_real_or_error(
            "net_routes", {},
            lambda res: bool(res.get("routes")), "routes", "N8-net-routes-empty",
        )

    @layer("L0")
    @needs_device
    def test_net_dns_real_or_error(self):
        """#8：空结果不得静默 ok:true 全空。真数据或显式空态说明（note）均合格。"""
        payload = self.call_payload("net_dns", {})
        if not payload.get("ok"):
            assert_structured_error(self, payload)
            return
        res = payload["result"]
        has_data = bool(res.get("servers")) or bool(res.get("systemProps")) or bool(res.get("note"))
        check_or_defect(
            self, has_data, "N8-net-dns-empty",
            "net_dns 返回 ok:true 且 servers/systemProps 全空、无显式空态说明（#8 禁止的静默全空）；"
            "recovery 态无 resolv.conf/net.dns*/dumpsys 时应给明确错误或显式 note 空态说明",
        )


# =====================================================================
# #9 edl_detect：无 9008 时优雅负向（对照基准）
# =====================================================================
@layer("L0")
class TestEdlDetectNegative(LiveSmokeTest):
    @layer("L0")
    def test_no_9008_graceful_negative(self):
        payload = self.call_payload("edl_detect", {})
        if payload.get("ok"):
            # 本机真有 9008：必须 present:true 且列出设备
            res = payload["result"]
            self.assertTrue(res.get("present"), f"成功返回却 present 非真: {res}")
            self.assertTrue(res.get("devices"), f"present:true 却无 devices: {res}")
            return
        err = assert_structured_error(self, payload)
        self.assertEqual(err["code"], ErrorCode.EDL_UNAVAILABLE.value,
                         f"无 9008 时应 EDL_UNAVAILABLE: {err}")
        self.assertFalse(err.get("evidence", {}).get("present", True),
                         f"evidence.present 应为 false: {err}")
        searched = str(err.get("evidence", {}).get("searched", ""))
        for vidpid in ("0x05c6", "0x9008", "0x900e", "0x9025"):
            self.assertIn(vidpid, searched, f"searched 应列出 {vidpid}: {err}")
        self.assertTrue(err.get("hint"), "缺 hint（进入 EDL 的指引）")


# =====================================================================
# #11 files_ls / files_stat / files_checksum：白名单外显式拒绝，白名单内可查
# =====================================================================
@layer("L0")
class TestFilesWhitelist(LiveSmokeTest):
    DENIED = "/system/bin"
    ALLOWED = "/tmp"

    @layer("L0")
    def test_denied_path_explicit_and_hint_points_to_whitelist(self):
        for tool in ("files_ls", "files_stat", "files_checksum"):
            with self.subTest(tool=tool):
                err = self.expect_mcp_error(tool, {"remotePath": self.DENIED})
                self.assertEqual(err.code, ErrorCode.PATH_DENIED, f"{tool}: {err.code}")
                self.assertTrue(err.hint, f"{tool} 缺 hint")
                # hint 必须指路白名单（可操作），不是笼统「没权限」
                self.assertTrue(
                    any(tok in err.hint for tok in ("/tmp", "/sdcard", "/data/local/tmp", "白名单")),
                    f"{tool} hint 未指路白名单: {err.hint}",
                )
                self.assertEqual(err.actionable, "blocker", f"{tool} 白名单拒绝不该可重试: {err}")

    @layer("L0")
    @needs_device
    def test_allowed_path_queryable(self):
        ls = self.call("files_ls", {"remotePath": self.ALLOWED})
        self.assertIn("entries", ls)
        st = self.call("files_stat", {"remotePath": self.ALLOWED})
        self.assertTrue(st.get("exists"), f"{self.ALLOWED} 应存在: {st}")
        self.assertTrue(st.get("mode"), f"缺 mode: {st}")
        cs = self.call("files_checksum", {"remotePath": self.ALLOWED, "algo": "sha256"})
        self.assertTrue(cs.get("digest"), f"缺 digest: {cs}")
        self.assertEqual(len(cs["digest"]), 64, f"sha256 长度不对: {cs}")
