"""test_fastboot_backup_gate.py —— fastboot_flash 的备份闸修复（回归 + 验收）。

缺陷（真机发现）：`fastboot_flash` 把 ``backup_done=False`` 硬编码进策略闸，
boot/system/recovery 一律 BACKUP_REQUIRED、无 confirmToken、重试无效；
即使真的做了 ``edl_backup_full`` 也被拦（会话级登记存在，fastboot 域没去读）。

覆盖 §六 验收 6 条 + B/C：
1. 未做任何备份 → 仍 BACKUP_REQUIRED（闸没被拆掉）。
2. EDL 整闪存备份 或 合法 backupPath+backupSha256 → 返回 confirmToken，而非 BACKUP_REQUIRED。
3. 带 confirmToken → 真正执行刷写。
4. 刷完立刻再刷同一分区 → 再次要求备份（登记已作废）。
5. boot/system/recovery 三者一致；L2 非敏感分区不受影响（不要求备份）。
6. 只备份过 recovery 时，刷 boot 必须仍被拦（粒度）。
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
    """按 argv 分派：fastboot devices / getvar / flash。"""

    def __init__(self, devices_out=_DEVICES_OUT, part_size=_PART_SIZE):
        self.flash_calls = []
        self.getvar_calls = []
        self._devices_out = devices_out
        self._part_size = part_size

    def find_command(self, name):
        return name

    def run_host(self, argv, *, timeout_ms=None):
        argv = list(argv)
        if "devices" in argv:
            return _Res(0, self._devices_out, "")
        if "getvar" in argv:
            self.getvar_calls.append(argv)
            var = argv[argv.index("getvar") + 1]
            if self._part_size is not None and var.startswith("partition-size:"):
                return _Res(0, f"{var}: {self._part_size}\n", "")
            return _Res(0, f"{var}: (unknown)\n", "")
        if "flash" in argv:
            self.flash_calls.append(argv)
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


def _boot_image_file():
    """构造通过 §11.4 AVB 校验的最小 boot 镜像（ANDROID! + AVBf 页脚 + AVB0）。"""
    vbmeta_offset = 128
    vbmeta_size = 32
    image_size = 128
    size = image_size + vbmeta_size + 64
    buf = bytearray(size)
    buf[0:8] = b"ANDROID!"
    buf[vbmeta_offset:vbmeta_offset + 4] = b"AVB0"
    footer = size - 64
    buf[footer:footer + 4] = b"AVBf"
    buf[footer + 12:footer + 20] = image_size.to_bytes(8, "big")
    buf[footer + 20:footer + 28] = vbmeta_offset.to_bytes(8, "big")
    buf[footer + 28:footer + 36] = vbmeta_size.to_bytes(8, "big")
    fd, path = tempfile.mkstemp(prefix="adm_boot_", suffix=".img")
    os.close(fd)
    with open(path, "wb") as handle:
        handle.write(bytes(buf))
    return path


def _flash(partition, ctx, exec_, image=None, **extra):
    path = image or _image()
    try:
        params = dict(partition=partition, image=path)
        params.update(extra)
        return fastboot.fastboot_flash(params, ctx)
    finally:
        if image is None:
            os.unlink(path)


class TestAcceptanceGate(unittest.TestCase):
    """§六 验收清单 1–6。"""

    def test_1_no_backup_still_blocked(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_)
        with self.assertRaises(MCPError) as cm:
            _flash("recovery", ctx, exec_)
        self.assertEqual(cm.exception.code, ErrorCode.BACKUP_REQUIRED)
        self.assertEqual(cm.exception.actionable, "needs_backup")
        self.assertEqual(exec_.flash_calls, [])

    def test_2_edl_full_backup_gives_token(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_)
        from android_debug_mcp.edl_transport import EdlSession

        ctx.edl_session = EdlSession(config=FakeConfig())
        ctx.edl_session.backup_done = True
        out = _flash("recovery", ctx, exec_)
        self.assertTrue(out["confirm_required"])
        self.assertEqual(out["level"], "L1")
        self.assertIn("confirmToken", out)
        self.assertEqual(exec_.flash_calls, [])

    def test_3_token_executes_flash(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_)
        from android_debug_mcp.edl_transport import EdlSession

        ctx.edl_session = EdlSession(config=FakeConfig())
        ctx.edl_session.backup_done = True
        img = _image()
        try:
            token = _flash("recovery", ctx, exec_, image=img)["confirmToken"]
            out = _flash("recovery", ctx, exec_, image=img, confirmToken=token)
            self.assertEqual(out["partition"], "recovery")
            self.assertEqual(len(exec_.flash_calls), 1)
            self.assertIn("flash", exec_.flash_calls[0])
        finally:
            os.unlink(img)

    def test_4_second_flash_same_partition_needs_backup_again(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_)
        from android_debug_mcp.edl_transport import EdlSession

        ctx.edl_session = EdlSession(config=FakeConfig())
        ctx.edl_session.backup_done = True
        img = _image()
        try:
            token = _flash("recovery", ctx, exec_, image=img)["confirmToken"]
            _flash("recovery", ctx, exec_, image=img, confirmToken=token)
            self.assertEqual(len(exec_.flash_calls), 1)
            with self.assertRaises(MCPError) as cm:
                _flash("recovery", ctx, exec_, image=img)
            self.assertEqual(cm.exception.code, ErrorCode.BACKUP_REQUIRED)
            self.assertEqual(len(exec_.flash_calls), 1)
        finally:
            os.unlink(img)

    def test_5_sensitive_partitions_consistent_and_l2_exempt(self):
        for partition in ("boot", "system", "recovery"):
            ctx2 = _ctx(FakeExec())
            img = _boot_image_file() if partition == "boot" else _image()
            try:
                with self.assertRaises(MCPError) as cm:
                    _flash(partition, ctx2, FakeExec(), image=img)
                self.assertEqual(cm.exception.code, ErrorCode.BACKUP_REQUIRED, partition)
            finally:
                os.unlink(img)
        # userdata ∈ 白名单且非敏感 → L2，dry-run 直接出令牌，不要求备份。
        exec_ = FakeExec()
        ctx3 = _ctx(exec_)
        out = _flash("userdata", ctx3, exec_)
        self.assertEqual(out["level"], "L2")
        self.assertTrue(out["confirm_required"])

    def test_6_backup_of_other_partition_does_not_cover(self):
        exec_ = FakeExec()
        ctx = _ctx(exec_)
        _backup.mark_backup(ctx, _SN, "recovery", sha256="a" * 64, size=_PART_SIZE,
                            source="/tmp/x.img", mode="block_pull")
        img = _boot_image_file()
        try:
            with self.assertRaises(MCPError) as cm:
                _flash("boot", ctx, exec_, image=img)
            self.assertEqual(cm.exception.code, ErrorCode.BACKUP_REQUIRED)
        finally:
            os.unlink(img)
        # 但已登记的 recovery 可过闸。
        out = _flash("recovery", ctx, exec_)
        self.assertTrue(out["confirm_required"])


class TestBackupInputPath(unittest.TestCase):
    """B 方案：backupPath + backupSha256（sha256 硬校验，大小尽力查）。"""

    def _ctx(self, part_size=_PART_SIZE):
        exec_ = FakeExec(part_size=part_size)
        return _ctx(exec_), exec_

    def test_valid_external_backup_gives_token(self):
        ctx, exec_ = self._ctx()
        path = _image()
        try:
            import hashlib

            sha = hashlib.sha256(b"x" * 1024).hexdigest()
            _write_real_size(path, _PART_SIZE)
            sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            out = _flash("recovery", ctx, exec_, backupPath=path, backupSha256=sha)
            self.assertTrue(out["confirm_required"])
            self.assertEqual(out["level"], "L1")
        finally:
            os.unlink(path)

    def test_pair_required(self):
        ctx, exec_ = self._ctx()
        with self.assertRaises(MCPError) as cm:
            _flash("recovery", ctx, exec_, backupPath="/tmp/nope.img")
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)

    def test_missing_file_rejected(self):
        ctx, exec_ = self._ctx()
        import hashlib

        sha = hashlib.sha256(b"").hexdigest()
        with self.assertRaises(MCPError) as cm:
            _flash("recovery", ctx, exec_, backupPath="/tmp/adm_not_exist_12345.img", backupSha256=sha)
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)

    def test_sha256_mismatch_rejected(self):
        ctx, exec_ = self._ctx()
        path = _image()
        try:
            _write_real_size(path, _PART_SIZE)
            with self.assertRaises(MCPError) as cm:
                _flash("recovery", ctx, exec_, backupPath=path, backupSha256="f" * 64)
            self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)
            self.assertEqual(exec_.flash_calls, [])
        finally:
            os.unlink(path)

    def test_size_mismatch_rejected(self):
        ctx, exec_ = self._ctx()
        import hashlib

        path = _image()
        try:
            sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            with self.assertRaises(MCPError) as cm:
                _flash("recovery", ctx, exec_, backupPath=path, backupSha256=sha)
            self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)
        finally:
            os.unlink(path)

    def test_size_unavailable_skipped_but_sha256_still_enforced(self):
        import hashlib

        ctx, exec_ = self._ctx(part_size=None)
        path = _image()
        try:
            _write_real_size(path, _PART_SIZE)
            sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            out = _flash("recovery", ctx, exec_, backupPath=path, backupSha256=sha)
            self.assertTrue(out["confirm_required"])
        finally:
            os.unlink(path)


class TestBackupPartitionTool(unittest.TestCase):
    """C 方案：fastboot_backup_partition（fastboot 态显式不可读）。"""

    def test_fastboot_mode_unsupported(self):
        class AdbBlindTransport:
            def device_status(self, serial=None):
                raise MCPError(ErrorCode.DEVICE_GONE, "不在可连接状态", hint="h",
                               evidence={"serial": serial}, level="L0", actionable="retryable")

        exec_ = FakeExec()
        ctx = ToolContext(config=FakeConfig(), transport=AdbBlindTransport(), exec=exec_,
                          state=None, policy=_policy())
        with self.assertRaises(MCPError) as cm:
            fastboot.fastboot_backup_partition(
                {"partition": "recovery", "localPath": "/tmp/x.img"}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.UNSUPPORTED)
        self.assertIn("fastboot", cm.exception.message)

    def test_system_mode_pulls_and_registers(self):
        class SystemTransport:
            def __init__(self, dest):
                self._dest = dest
                self.pull_calls = []

            def device_status(self, serial=None):
                return {"mode": "system", "serial": serial or _SN, "modeEvidence": {"adbTransport": "device"}}

            def pull(self, serial, remote, local, *, timeout_ms=None):
                self.pull_calls.append((serial, remote, local))
                Path(local).write_bytes(b"part" * 1024)
                return _Res(0, "", "")

        dest = os.path.join(tempfile.mkdtemp(prefix="adm_bp_"), "recovery.img")
        t = SystemTransport(dest)
        ctx = ToolContext(config=FakeConfig(), transport=t, exec=FakeExec(), state=None, policy=_policy())
        out = fastboot.fastboot_backup_partition(
            {"partition": "recovery", "localPath": dest}, ctx)
        self.assertIn("/dev/block/by-name/recovery", t.pull_calls[0][1])
        self.assertEqual(out["size"], 4096)
        # 登记后（同一 ctx）fastboot_flash 应能过闸（拿到令牌）。
        img = _image()
        try:
            plan = fastboot.fastboot_flash({"partition": "recovery", "image": img}, ctx)
            self.assertTrue(plan["confirm_required"])
        finally:
            os.unlink(img)


def _write_real_size(path, size):
    with open(path, "wb") as handle:
        handle.write(b"x" * size)


if __name__ == "__main__":
    unittest.main()
