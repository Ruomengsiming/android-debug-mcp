"""test_fastboot_flash_slots.py —— 功能② fastboot_flash A/B 槽位刷写（slots）单测。

覆盖：
- slots 解析：active → [partition] 无后缀；a/b → partition_a/_b；both 优先逻辑 partition_ab
  （getvar partition-type 有效），否则槽对 partition_a + partition_b 两条命令。
- 向后兼容：slot="_a" → slots="a"；slot 与 slots 都传且不一致 → INVALID_ARG（绝不猜）。
- 备份闸（槽对两槽都须已备份）：槽对缺任一槽 → BACKUP_REQUIRED；显式 backupPath/backupSha256
  在槽对分支 → INVALID_ARG（一个文件代表不了两槽）；逻辑 _ab 支持显式 backupPath。
- 执行：槽对按 _a 再 _b 两条，各自检查 exit_code；部分失败 → partial:true + flashed/failed
  （已刷的照常 mark_write，绝不冒充全部成功）；全部失败 → 抛错。
- 返回：{partition, slots, slot, targets, image, sha256, size, flashed, partial}。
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
from android_debug_mcp.tools import _backup, fastboot

_SN = "SN12345"
_DEVICES_OUT = f"{_SN}\tfastboot\n"
_PART_SIZE = 4 * 1024 * 1024  # 4 MiB


class _Res:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class FakeConfig:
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
    """按 argv 分派：fastboot devices / getvar（partition-type 可控）/ flash（按目标可控失败）。"""

    def __init__(self, *, logical_ab=None, flash_results=None, part_size=_PART_SIZE,
                 devices_out=_DEVICES_OUT):
        # logical_ab：None→"not found"（无逻辑分区）；str→有效类型名（如 "super"）。
        self._logical_ab = logical_ab
        self._flash_results = dict(flash_results or {})
        self._part_size = part_size
        self._devices_out = devices_out
        self.flash_calls = []
        self.getvar_calls = []

    def find_command(self, name):
        return name

    def run_host(self, argv, *, timeout_ms=None):
        argv = list(argv)
        if "devices" in argv:
            return _Res(0, self._devices_out, "")
        if "getvar" in argv:
            self.getvar_calls.append(argv)
            var = argv[argv.index("getvar") + 1]
            if var.startswith("partition-type:") and var.endswith("_ab"):
                if self._logical_ab is not None:
                    return _Res(0, f"{var}: {self._logical_ab}\n", "")
                return _Res(0, f"{var}: not found\n", "")
            if var.startswith("partition-size:"):
                return _Res(0, f"{var}: {self._part_size}\n", "")
            return _Res(0, f"{var}: (unknown)\n", "")
        if "flash" in argv:
            target = argv[argv.index("flash") + 1]
            self.flash_calls.append(argv)
            code = self._flash_results.get(target, 0)
            if code:
                return _Res(code, "", f"Failed to flash {target}")
            return _Res(0, "OKAY [bootloader]  flushed\n", "")
        return _Res(0, "", "")


class FakeTransport:
    """fastboot 态：adb 枚举不到设备（与 test_fastboot_snapshot 一致）。"""

    def device_status(self, serial=None):
        raise MCPError(
            ErrorCode.DEVICE_GONE,
            f"指定的序列号 {serial} 不在可连接状态（device/recovery）",
            hint="先 device_list 查看",
            evidence={"serial": serial},
            level="L0",
            actionable="retryable",
        )


def _policy():
    return PolicyEngine(FakeConfig())


def _ctx(exec_=None, policy=None):
    return ToolContext(
        config=FakeConfig(),
        transport=FakeTransport(),
        exec=exec_ or FakeExec(),
        state=None,
        policy=policy if policy is not None else _policy(),
    )


def _image(prefix="adm_img_"):
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".img")
    os.write(fd, b"x" * 1024)
    os.close(fd)
    return path


def _plan(partition, ctx, image=None, **extra):
    path = image or _image()
    try:
        params = dict(partition=partition, image=path)
        params.update(extra)
        return fastboot.fastboot_flash(params, ctx)
    finally:
        if image is None:
            os.unlink(path)


def _exec(partition, ctx, image, **extra):
    token = _plan(partition, ctx, image=image, **extra)["confirmToken"]
    return fastboot.fastboot_flash({"partition": partition, "image": image,
                                    "confirmToken": token, **extra}, ctx)


def _backup_slot(ctx, partition, slot, sha):
    _backup.mark_backup(ctx, _SN, partition, slot=slot, sha256=sha, size=_PART_SIZE,
                        source="/tmp/x.img", mode="block_pull")


class TestSlotsResolution(unittest.TestCase):
    """slots → 刷写目标解析（userdata 非敏感，L2，无需备份，重点看命令）。"""

    def test_active_flashes_partition_no_suffix(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_)
        img = _image()
        try:
            out = _exec("userdata", ctx, img)
            self.assertEqual(out["slots"], "active")
            self.assertEqual(out["targets"], ["userdata"])
            self.assertEqual(out["slot"], "")
            self.assertEqual(exec_.flash_calls, [["fastboot", "-s", _SN, "flash", "userdata", img]])
            self.assertEqual(out["flashed"], ["userdata"])
            self.assertFalse(out["partial"])
        finally:
            os.unlink(img)

    def test_slot_a_appends_suffix(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_)
        img = _image()
        try:
            out = _exec("userdata", ctx, img, slots="a")
            self.assertEqual(out["targets"], ["userdata_a"])
            self.assertEqual(out["slot"], "_a")
            self.assertEqual(exec_.flash_calls, [["fastboot", "-s", _SN, "flash", "userdata_a", img]])
        finally:
            os.unlink(img)

    def test_slot_b_appends_suffix(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_)
        img = _image()
        try:
            out = _exec("userdata", ctx, img, slots="b")
            self.assertEqual(out["targets"], ["userdata_b"])
            self.assertEqual(out["slot"], "_b")
        finally:
            os.unlink(img)

    def test_legacy_slot_param_maps_to_slots(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_)
        img = _image()
        try:
            out = _exec("userdata", ctx, img, slot="_a")
            self.assertEqual(out["targets"], ["userdata_a"])
            self.assertEqual(out["slots"], "a")
        finally:
            os.unlink(img)

    def test_slot_and_slots_conflict_invalid(self):
        ctx = _ctx()
        img = _image()
        try:
            with self.assertRaises(MCPError) as cm:
                _plan("userdata", ctx, image=img, slot="_a", slots="b")
            self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)
        finally:
            os.unlink(img)

    def test_both_logical_partition_single_flash(self):
        # partition-type:userdata_ab 有效 → 逻辑分区一次刷，键 slot=""。
        exec_ = FakeExec(logical_ab="super")
        ctx = _ctx(exec_)
        img = _image()
        try:
            out = _exec("userdata", ctx, img, slots="both")
            self.assertEqual(out["targets"], ["userdata_ab"])
            self.assertEqual(out["slot"], "")
            self.assertEqual(exec_.flash_calls, [["fastboot", "-s", _SN, "flash", "userdata_ab", img]])
        finally:
            os.unlink(img)

    def test_both_slot_pair_two_flashes(self):
        # partition-type 无效 → 槽对两条命令。
        exec_ = FakeExec(logical_ab=None)
        ctx = _ctx(exec_)
        img = _image()
        try:
            out = _exec("userdata", ctx, img, slots="both")
            self.assertEqual(out["targets"], ["userdata_a", "userdata_b"])
            self.assertEqual(out["slot"], "_a/_b")
            self.assertEqual(exec_.flash_calls, [
                ["fastboot", "-s", _SN, "flash", "userdata_a", img],
                ["fastboot", "-s", _SN, "flash", "userdata_b", img],
            ])
            self.assertFalse(out["partial"])
        finally:
            os.unlink(img)


class TestBothBackupGate(unittest.TestCase):
    """slots=both 备份闸：槽对两槽都须已备份；显式 backupPath 在槽对分支拒。"""

    def test_slot_pair_missing_slot_b_blocked(self):
        ctx = _ctx(FakeExec(logical_ab=None))
        _backup_slot(ctx, "system", "_a", "a" * 64)
        img = _image()
        try:
            with self.assertRaises(MCPError) as cm:
                _plan("system", ctx, image=img, slots="both")
            self.assertEqual(cm.exception.code, ErrorCode.BACKUP_REQUIRED)
        finally:
            os.unlink(img)

    def test_slot_pair_both_backed_up_gives_token(self):
        ctx = _ctx(FakeExec(logical_ab=None))
        _backup_slot(ctx, "system", "_a", "a" * 64)
        _backup_slot(ctx, "system", "_b", "b" * 64)
        img = _image()
        try:
            plan = _plan("system", ctx, image=img, slots="both")
            self.assertTrue(plan["confirm_required"])
            self.assertEqual(plan["level"], "L1")
            self.assertIn("confirmToken", plan)
        finally:
            os.unlink(img)

    def test_slot_pair_explicit_backup_rejected(self):
        ctx = _ctx(FakeExec(logical_ab=None))
        _backup_slot(ctx, "system", "_a", "a" * 64)
        _backup_slot(ctx, "system", "_b", "b" * 64)
        img = _image()
        try:
            with self.assertRaises(MCPError) as cm:
                _plan("system", ctx, image=img, slots="both",
                      backupPath="/tmp/x.img", backupSha256="f" * 64)
            self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)
            self.assertIn("fastboot_backup_partition", cm.exception.hint)
        finally:
            os.unlink(img)

    def test_logical_ab_explicit_backup_ok(self):
        # 逻辑 _ab 一条命令 = 一个文件即逻辑分区内容 → 显式 backupPath 合法。
        ctx = _ctx(FakeExec(logical_ab="super"))
        img = _image()
        try:
            import hashlib

            _write_real_size(img, _PART_SIZE)
            sha = hashlib.sha256(Path(img).read_bytes()).hexdigest()
            plan = _plan("system", ctx, image=img, slots="both",
                         backupPath=img, backupSha256=sha)
            self.assertTrue(plan["confirm_required"])
            self.assertEqual(plan["level"], "L1")
        finally:
            os.unlink(img)

    def test_logical_ab_no_backup_blocked(self):
        ctx = _ctx(FakeExec(logical_ab="super"))
        img = _image()
        try:
            with self.assertRaises(MCPError) as cm:
                _plan("system", ctx, image=img, slots="both")
            self.assertEqual(cm.exception.code, ErrorCode.BACKUP_REQUIRED)
        finally:
            os.unlink(img)


class TestBothPartialFailure(unittest.TestCase):
    """槽对部分失败 → partial:true + flashed/failed（绝不冒充全部成功）。"""

    def test_partial_failure_honest(self):
        exec_ = FakeExec(logical_ab=None, flash_results={"system_a": 0, "system_b": 1})
        ctx = _ctx(exec_)
        _backup_slot(ctx, "system", "_a", "a" * 64)
        _backup_slot(ctx, "system", "_b", "b" * 64)
        img = _image()
        try:
            out = _exec("system", ctx, img, slots="both")
            self.assertTrue(out["partial"])
            self.assertEqual(out["flashed"], ["system_a"])
            self.assertEqual(len(out["failed"]), 1)
            self.assertEqual(out["failed"][0]["target"], "system_b")
            self.assertEqual(out["failed"][0]["slot"], "_b")
            self.assertEqual(out["failed"][0]["exitCode"], 1)
            # 已刷的 _a 登记作废（mark_write），未刷的 _b 备份仍有效（绝不冒充已写）。
            self.assertFalse(_backup.is_backed_up(ctx, _SN, "system", "_a"))
            self.assertTrue(_backup.is_backed_up(ctx, _SN, "system", "_b"))
        finally:
            os.unlink(img)

    def test_all_fail_raises_not_silent(self):
        exec_ = FakeExec(logical_ab=None, flash_results={"system_a": 1, "system_b": 1})
        ctx = _ctx(exec_)
        _backup_slot(ctx, "system", "_a", "a" * 64)
        _backup_slot(ctx, "system", "_b", "b" * 64)
        img = _image()
        try:
            with self.assertRaises(MCPError) as cm:
                _exec("system", ctx, img, slots="both")
            self.assertEqual(cm.exception.code, ErrorCode.BUSINESS_FAILURE)
        finally:
            os.unlink(img)

    def test_return_fields_present(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_)
        img = _image()
        try:
            out = _exec("userdata", ctx, img)
            for key in ("partition", "slots", "slot", "targets", "image",
                        "sha256", "size", "flashed", "partial"):
                self.assertIn(key, out)
            self.assertIsInstance(out["sha256"], str)
            self.assertIsInstance(out["size"], int)
        finally:
            os.unlink(img)


def _write_real_size(path, size):
    with open(path, "wb") as handle:
        handle.write(b"x" * size)


if __name__ == "__main__":
    unittest.main()
