"""test_policy.py —— PolicyEngine（§8 闸二红线 R1–R23 / 闸三分级审批 L0–L4）单元测试。"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config as configmod
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.policy import PolicyEngine, _plan_hash, load_redlines


class StubConfig:
    """测试配置桩：覆盖指定键，其余回退 config 模块默认值。"""

    def __init__(self, **overrides):
        self._overrides = overrides

    def get_policy(self, key):
        if key in self._overrides:
            return self._overrides[key]
        bare = key.split(".")[-1]
        if bare in self._overrides:
            return self._overrides[bare]
        return configmod.get_policy(key)


def make_policy(now=1000.0, **overrides):
    cfg = StubConfig(**overrides)
    return PolicyEngine(cfg, now=lambda: now)


class TestRedlineTable(unittest.TestCase):
    def test_redlines_loaded(self):
        redlines = load_redlines()
        ids = {r.id for r in redlines}
        self.assertTrue({"R1", "R2", "R5", "R16", "R19", "R20", "R21", "R23"}.issubset(ids))


class TestCheckPartitionR1(unittest.TestCase):
    def test_forbidden_rejected_when_locked(self):
        p = make_policy()
        with self.assertRaises(MCPError) as cm:
            p.check_partition("bootloader")
        self.assertEqual(cm.exception.code, ErrorCode.REDLINE)
        self.assertEqual(cm.exception.evidence.get("redline"), "R1")
        self.assertEqual(cm.exception.level, "L4")

    def test_forbidden_unlocked_returns_l4(self):
        p = make_policy(allow_bootloader_flash=True)
        self.assertEqual(p.check_partition("bootloader"), "L4")

    def test_not_in_whitelist_rejected(self):
        p = make_policy()
        with self.assertRaises(MCPError) as cm:
            p.check_partition("nosuchpart")
        self.assertEqual(cm.exception.code, ErrorCode.REDLINE)

    def test_sensitive_returns_l1(self):
        p = make_policy()
        self.assertEqual(p.check_partition("boot"), "L1")
        self.assertEqual(p.check_partition("recovery"), "L1")
        self.assertEqual(p.check_partition("system"), "L1")

    def test_other_allowed_returns_l2(self):
        p = make_policy()
        self.assertEqual(p.check_partition("userdata"), "L2")


class TestFastbootSubR2(unittest.TestCase):
    def test_forbidden_subcommand(self):
        p = make_policy()
        for sub in ("erase", "format", "oem"):
            with self.subTest(sub=sub):
                with self.assertRaises(MCPError) as cm:
                    p.check_fastboot_sub(sub)
                self.assertEqual(cm.exception.code, ErrorCode.REDLINE)

    def test_allowed_subcommand(self):
        p = make_policy()
        p.check_fastboot_sub("flash")  # 不抛


class TestRebootTargetR2(unittest.TestCase):
    def test_bare_reboot_rejected(self):
        p = make_policy()
        with self.assertRaises(MCPError) as cm:
            p.check_reboot_target(None)
        self.assertEqual(cm.exception.evidence.get("redline"), "R2")

    def test_recovery_l1(self):
        self.assertEqual(make_policy().check_reboot_target("recovery"), "L1")

    def test_edl_l3(self):
        self.assertEqual(make_policy().check_reboot_target("edl"), "L3")

    def test_unknown_target_rejected(self):
        with self.assertRaises(MCPError):
            make_policy().check_reboot_target("weird")


class TestSetActiveR2(unittest.TestCase):
    def test_default_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_set_active()
        self.assertEqual(cm.exception.code, ErrorCode.REDLINE)

    def test_enabled_ok(self):
        make_policy(allow_set_active=True).check_set_active()


class TestPathWhitelist(unittest.TestCase):
    def test_allowed(self):
        make_policy().check_path("/data/local/tmp/x")  # 不抛

    def test_denied(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_path("/etc/shadow")
        self.assertEqual(cm.exception.code, ErrorCode.PATH_DENIED)


class TestDmesgR16(unittest.TestCase):
    def test_dmesg_clear_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_dmesg_args(["-c"])
        self.assertEqual(cm.exception.code, ErrorCode.REDLINE)

    def test_no_clear_ok(self):
        make_policy().check_dmesg_args(["-w"])


class TestBlockDeviceR19(unittest.TestCase):
    def test_by_name_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_block_device("/dev/block/by-name/boot")
        self.assertEqual(cm.exception.code, ErrorCode.REDLINE)

    def test_allowed_when_switch(self):
        make_policy(allow_block_direct_write=True).check_block_device("/dev/block/by-name/boot")


class TestRmRfR20(unittest.TestCase):
    def test_root_rm_rejected(self):
        for target in ("/", "/system", "/data"):
            with self.subTest(target=target):
                with self.assertRaises(MCPError) as cm:
                    make_policy().check_rm_targets([target])
                self.assertEqual(cm.exception.code, ErrorCode.REDLINE)

    def test_safe_target_ok(self):
        make_policy().check_rm_targets(["/data/local/tmp/x"])


class TestPmClearR21(unittest.TestCase):
    def test_unconfirmed_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_pm_clear(["clear", "com.example"])
        self.assertEqual(cm.exception.code, ErrorCode.REDLINE)

    def test_confirmed_ok(self):
        make_policy().check_pm_clear(["clear", "com.example"], confirmed=True)


class TestEdlWriteR23(unittest.TestCase):
    def test_not_unlocked_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_edl_write("partition_write")
        self.assertEqual(cm.exception.evidence.get("redline"), "R23")
        self.assertEqual(cm.exception.level, "L4")

    def test_unlocked_ok(self):
        with tempfile.NamedTemporaryFile(delete=False, suffix=".auth") as f:
            auth = f.name
        try:
            p = make_policy(l4_hard_switch=True, auth_file=auth)
            p.check_edl_write("partition_write")
            self.assertTrue(p.l4_unlocked())
        finally:
            Path(auth).unlink(missing_ok=True)


class TestBackupRequiredR22(unittest.TestCase):
    def test_l3_no_backup(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_backup_required("boot", "L3")
        self.assertEqual(cm.exception.code, ErrorCode.BACKUP_REQUIRED)

    def test_l1_sensitive_no_backup(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_backup_required("boot", "L1")
        self.assertEqual(cm.exception.code, ErrorCode.BACKUP_REQUIRED)

    def test_l2_no_backup_ok(self):
        make_policy().check_backup_required("userdata", "L2")  # 不抛（L2 不要求备份）

    def test_l1_with_backup_ok(self):
        make_policy().check_backup_required("boot", "L1", backup_done=True)

    def test_l3_with_backup_ok(self):
        make_policy().check_backup_required("boot", "L3", backup_done=True)


class TestSessionOnceR8(unittest.TestCase):
    def test_first_ok_second_rejected(self):
        p = make_policy()
        p.check_once_trigger("/dev/ipa")
        with self.assertRaises(MCPError) as cm:
            p.check_once_trigger("/dev/ipa")
        self.assertEqual(cm.exception.evidence.get("redline"), "R8")


class TestCrashRetryR13(unittest.TestCase):
    def test_changed_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_crash_retry(1, 2)
        self.assertEqual(cm.exception.code, ErrorCode.REDLINE)

    def test_same_ok(self):
        make_policy().check_crash_retry(1, 1)


class TestScanScript(unittest.TestCase):
    def test_rmmod_hit(self):
        hits = make_policy().scan_script("insmod /data/local/tmp/mod.ko")
        self.assertTrue(any(h["redline"] == "R5" for h in hits))

    def test_dmesg_c_hit(self):
        hits = make_policy().scan_script("dmesg -c > /sdcard/d.txt")
        self.assertTrue(any(h["redline"] == "R16" for h in hits))

    def test_dmesg_clear_uppercase_hit(self):
        hits = make_policy().scan_script("dmesg -C > /sdcard/d.txt")
        self.assertTrue(any(h["redline"] == "R16" for h in hits))

    def test_dmesg_flags_then_c_hit(self):
        hits = make_policy().scan_script("dmesg -n 5 -c")
        self.assertTrue(any(h["redline"] == "R16" for h in hits))

    def test_dmesg_redirect_safe(self):
        hits = make_policy().scan_script("dmesg > /tmp/d.txt")
        self.assertFalse(any(h["redline"] == "R16" for h in hits))

    def test_grep_c_safe(self):
        hits = make_policy().scan_script("grep -c foo /tmp/d.txt")
        self.assertFalse(any(h["redline"] == "R16" for h in hits))

    def test_dmesg_grep_c_same_line_not_hit(self):
        # 回归：dmesg 的 -c 必须紧邻 dmesg 参数；同行的 grep -c 不得误判为 dmesg -c。
        hits = make_policy().scan_script("dmesg > /tmp/d.txt && grep -c foo /tmp/d.txt")
        self.assertFalse(any(h["redline"] == "R16" for h in hits))

    def test_dmesg_grep_c_split_lines_not_hit(self):
        hits = make_policy().scan_script("dmesg > /tmp/d.txt\ngrep -c foo /tmp/d.txt")
        self.assertFalse(any(h["redline"] == "R16" for h in hits))

    def test_rm_rf_root_hit(self):
        hits = make_policy().scan_script("rm -rf /data/foo")
        self.assertTrue(any(h["redline"] == "R20" for h in hits))

    def test_block_device_hit(self):
        hits = make_policy().scan_script("dd if=/dev/block/by-name/boot of=/sdcard/b.img")
        self.assertTrue(any(h["redline"] == "R19" for h in hits))

    def test_remount_rw_hit(self):
        hits = make_policy().scan_script("mount -o remount,rw /system")
        self.assertTrue(any(h["redline"] == "R11" for h in hits))

    def test_su_0_id_hit(self):
        hits = make_policy().scan_script("su 0 id")
        self.assertTrue(any(h["redline"] == "F18" for h in hits))

    def test_exec_sbin_hit(self):
        hits = make_policy().scan_script("exec /sbin/ifconfig")
        self.assertTrue(any(h["redline"] == "F2" for h in hits))

    def test_grep_no_E_hit(self):
        hits = make_policy().scan_script("grep 'a\\|b' /proc/net/route")
        self.assertTrue(any(h["redline"] == "G11" for h in hits))

    def test_clean_script_no_hit(self):
        hits = make_policy().scan_script("echo hello\ncat /proc/cpuinfo")
        self.assertEqual(hits, [])


class TestCheckScript(unittest.TestCase):
    def test_redline_raised(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_script("rmmod foo")
        self.assertEqual(cm.exception.code, ErrorCode.REDLINE)

    def test_f18_no_root(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_script("su 0 id")
        self.assertEqual(cm.exception.code, ErrorCode.NO_ROOT)

    def test_f2_tool_missing(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_script("exec /sbin/ifconfig")
        self.assertEqual(cm.exception.code, ErrorCode.TOOL_MISSING)

    def test_g11_script_syntax(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().check_script("grep 'a\\|b' /proc/net/route")
        self.assertEqual(cm.exception.code, ErrorCode.SCRIPT_SYNTAX)

    def test_clean_ok(self):
        make_policy().check_script("echo hello")


class TestEffectiveLevel(unittest.TestCase):
    def test_partition_delegates(self):
        p = make_policy()
        self.assertEqual(p.effective_level("L2", partition="boot"), "L1")
        self.assertEqual(p.effective_level("L2", partition="userdata"), "L2")

    def test_plain_level(self):
        self.assertEqual(make_policy().effective_level("L3"), "L3")


class TestTokens(unittest.TestCase):
    def test_issue_and_consume(self):
        p = make_policy(now=1000.0)
        token = p.issue_token("files_push", {"path": "/a"})
        p.consume_token(token, "files_push", {"path": "/a"})  # 不抛

    def test_reuse_rejected(self):
        p = make_policy(now=1000.0)
        token = p.issue_token("files_push", {"path": "/a"})
        p.consume_token(token, "files_push", {"path": "/a"})
        with self.assertRaises(MCPError) as cm:
            p.consume_token(token, "files_push", {"path": "/a"})
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)

    def test_wrong_tool_rejected(self):
        p = make_policy(now=1000.0)
        token = p.issue_token("files_push", {"path": "/a"})
        with self.assertRaises(MCPError) as cm:
            p.consume_token(token, "files_pull", {"path": "/a"})
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)

    def test_plan_mismatch_rejected(self):
        p = make_policy(now=1000.0)
        token = p.issue_token("files_push", {"path": "/a"})
        with self.assertRaises(MCPError) as cm:
            p.consume_token(token, "files_push", {"path": "/b"})
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)

    def test_expired_rejected(self):
        p = make_policy(now=1000.0)
        token = p.issue_token("files_push", {"path": "/a"})
        p2 = make_policy(now=1000.0 + 61.0)  # TTL=60s，已过期
        with self.assertRaises(MCPError) as cm:
            p2.consume_token(token, "files_push", {"path": "/a"})
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)


class TestEnforce(unittest.TestCase):
    def test_l0_execute(self):
        self.assertEqual(make_policy().enforce("L0", tool="x", plan={}, dry_run=True)["action"], "execute")

    def test_l1_no_snapshot_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().enforce("L1", tool="x", plan={}, dry_run=True, snapshot=None)
        self.assertEqual(cm.exception.code, ErrorCode.STATE_UNKNOWN)

    def test_l1_sensitive_needs_backup(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().enforce("L2", tool="fastboot_flash", plan={"partition": "boot"},
                                  dry_run=True, snapshot={}, partition="boot")
        self.assertEqual(cm.exception.code, ErrorCode.BACKUP_REQUIRED)

    def test_l1_sensitive_with_backup_executes(self):
        out = make_policy().enforce("L2", tool="fastboot_flash", plan={"partition": "boot"},
                                    dry_run=True, snapshot={}, partition="boot", backup_done=True)
        self.assertEqual(out["action"], "execute")

    def test_l2_dry_run_returns_plan(self):
        out = make_policy().enforce("L2", tool="files_push", plan={"path": "/a"}, dry_run=True)
        self.assertEqual(out["action"], "plan")
        self.assertTrue(out["payload"]["confirm_required"])
        self.assertIn("confirmToken", out["payload"])

    def test_l2_no_token_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().enforce("L2", tool="files_push", plan={"path": "/a"}, dry_run=False)
        self.assertEqual(cm.exception.code, ErrorCode.CONFIRMATION_REQUIRED)

    def test_l2_with_token_executes(self):
        p = make_policy(now=1000.0)
        plan = {"path": "/a"}
        token = p.issue_token("files_push", plan)
        out = p.enforce("L2", tool="files_push", plan=plan, dry_run=False, confirm_token=token)
        self.assertEqual(out["action"], "execute")

    def test_l3_no_snapshot_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().enforce("L3", tool="x", plan={}, dry_run=True, snapshot=None)
        self.assertEqual(cm.exception.code, ErrorCode.STATE_UNKNOWN)

    def test_l3_no_backup_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().enforce("L3", tool="x", plan={}, dry_run=True, snapshot={})
        self.assertEqual(cm.exception.code, ErrorCode.BACKUP_REQUIRED)

    def test_l3_no_second_confirm_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().enforce("L3", tool="x", plan={}, dry_run=True, snapshot={}, backup_done=True)
        self.assertEqual(cm.exception.code, ErrorCode.LEVEL_UPGRADE_REQUIRED)

    def test_l3_with_second_confirm_plan(self):
        out = make_policy().enforce("L3", tool="x", plan={}, dry_run=True,
                                    snapshot={}, backup_done=True, second_confirm=True)
        self.assertEqual(out["action"], "plan")
        self.assertEqual(out["level"], "L3")

    def test_l3_with_token_executes(self):
        p = make_policy(now=1000.0)
        plan = {"x": 1}
        token = p.issue_token("x", plan)
        out = p.enforce("L3", tool="x", plan=plan, dry_run=False, snapshot={},
                        backup_done=True, second_confirm=True, confirm_token=token)
        self.assertEqual(out["action"], "execute")

    def test_l4_locked_rejected(self):
        with self.assertRaises(MCPError) as cm:
            make_policy().enforce("L4", tool="x", plan={}, dry_run=True, snapshot={}, backup_done=True)
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)

    def test_l4_unlocked_dry_run_plan(self):
        with tempfile.NamedTemporaryFile(delete=False, suffix=".auth") as f:
            auth = f.name
        try:
            p = make_policy(now=1000.0, l4_hard_switch=True, auth_file=auth)
            out = p.enforce("L4", tool="x", plan={"p": 1}, dry_run=True,
                            snapshot={}, backup_done=True)
            self.assertEqual(out["action"], "plan")
        finally:
            Path(auth).unlink(missing_ok=True)


class TestPlanHash(unittest.TestCase):
    def test_deterministic_and_order_independent(self):
        self.assertEqual(_plan_hash({"a": 1, "b": 2}), _plan_hash({"b": 2, "a": 1}))

    def test_different_plans_differ(self):
        self.assertNotEqual(_plan_hash({"a": 1}), _plan_hash({"a": 2}))


if __name__ == "__main__":
    unittest.main()
