"""test_backup_slots.py —— 块 B：备份登记键升级 (serial, partition, slot) + 防堆积规范名。

- 登记键含 slot：同分区不同槽互不覆盖；写某 (serial,partition,slot) 后其登记作废（跨槽不受影响）。
- `slotsSame`：登记时兄弟槽位已有同 sha256 登记 → True（只标记，不删除/合并文件）。
- `fastboot_backup_partition` 省略 localPath → 按 `<backup.dir>/<serial>/<partition>[_<slot>].img`
  规范名推导并**原地覆盖**（防堆积），返回 canonical / slot / slotsSame。
"""

import hashlib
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
_CONTENT = b"part" * 1024  # 4096 字节
_SHA = hashlib.sha256(_CONTENT).hexdigest()


class StubConfig:
    def __init__(self, **overrides):
        self._overrides = overrides

    def get_policy(self, key):
        if key in self._overrides:
            return self._overrides[key]
        bare = key.split(".")[-1]
        if bare in self._overrides:
            return self._overrides[bare]
        return configmod.get_policy(key)


class _Res:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class _FakeExec:
    def __init__(self):
        self.devices_out = f"{_SN}\tfastboot\n"

    def find_command(self, name):
        return name

    def run_host(self, argv, *, timeout_ms=None):
        if "devices" in argv:
            return _Res(0, self.devices_out, "")
        return _Res(0, "", "")


class _SystemTransport:
    """system 态：device_status 带 slot；pull 写固定内容到 local。"""

    def __init__(self, slot="_a"):
        self.slot = slot
        self.pull_calls = []
        self._snapshot = None

    def device_status(self, serial=None):
        return {
            "mode": "system",
            "serial": serial or _SN,
            "slot": self.slot,
            "modeEvidence": {"adbTransport": "device"},
        }

    def pull(self, serial, remote, local, *, timeout_ms=None):
        self.pull_calls.append((serial, remote, local))
        Path(local).write_bytes(_CONTENT)
        return _Res(0)


def _ctx(transport=None, policy=None, **cfg):
    return ToolContext(
        config=StubConfig(**cfg),
        transport=transport or _SystemTransport(),
        exec=_FakeExec(),
        state=None,
        policy=policy if policy is not None else PolicyEngine(StubConfig(**cfg)),
    )


class TestBackupSlotRegistry(unittest.TestCase):
    def test_same_slot_hit_cross_slot_miss(self):
        ctx = _ctx()
        _backup.mark_backup(ctx, _SN, "recovery", slot="_a", sha256=_SHA, size=4096,
                            source="/tmp/r.img", mode="block_pull")
        self.assertTrue(_backup.is_backed_up(ctx, _SN, "recovery", "_a"))
        self.assertFalse(_backup.is_backed_up(ctx, _SN, "recovery", "_b"))
        self.assertFalse(_backup.is_backed_up(ctx, _SN, "recovery", ""))

    def test_mark_write_invalidates_same_slot_only(self):
        ctx = _ctx()
        _backup.mark_backup(ctx, _SN, "recovery", slot="_a", sha256=_SHA, size=4096,
                            source="/tmp/r.img", mode="block_pull")
        _backup.mark_backup(ctx, _SN, "recovery", slot="_b", sha256=_SHA, size=4096,
                            source="/tmp/r2.img", mode="block_pull")
        _backup.mark_write(ctx, _SN, "recovery", "_a")
        self.assertFalse(_backup.is_backed_up(ctx, _SN, "recovery", "_a"))
        self.assertTrue(_backup.is_backed_up(ctx, _SN, "recovery", "_b"))

    def test_slots_same_when_sibling_sha256_equal(self):
        ctx = _ctx()
        first = _backup.mark_backup(ctx, _SN, "recovery", slot="_b", sha256=_SHA, size=4096,
                                    source="/tmp/r.img", mode="block_pull")
        self.assertFalse(first)
        second = _backup.mark_backup(ctx, _SN, "recovery", slot="_a", sha256=_SHA, size=4096,
                                     source="/tmp/r2.img", mode="block_pull")
        self.assertTrue(second)  # 兄弟槽 _b 已有同 sha256 → 标记，不删文件

    def test_slots_same_false_on_different_sha256(self):
        ctx = _ctx()
        _backup.mark_backup(ctx, _SN, "recovery", slot="_b", sha256="f" * 64, size=4096,
                            source="/tmp/r.img", mode="block_pull")
        res = _backup.mark_backup(ctx, _SN, "recovery", slot="_a", sha256=_SHA, size=4096,
                                  source="/tmp/r2.img", mode="block_pull")
        self.assertFalse(res)

    def test_edl_full_backup_covers_but_not_written(self):
        ctx = _ctx()
        from android_debug_mcp.edl_transport import EdlSession

        ctx.edl_session = EdlSession(config=StubConfig())
        ctx.edl_session.backup_done = True
        self.assertTrue(_backup.is_backed_up(ctx, _SN, "recovery", "_a"))
        _backup.mark_write(ctx, _SN, "recovery", "_a")
        self.assertFalse(_backup.is_backed_up(ctx, _SN, "recovery", "_a"))  # 已写不豁免
        self.assertTrue(_backup.is_backed_up(ctx, _SN, "recovery", "_b"))


class TestCanonicalBackupPath(unittest.TestCase):
    def test_canonical_derives_and_overwrites_in_place(self):
        backup_dir = tempfile.mkdtemp(prefix="adm_backup_")
        t = _SystemTransport(slot="_a")
        ctx = _ctx(transport=t, **{"backup.dir": backup_dir})
        try:
            out = fastboot.fastboot_backup_partition({"partition": "recovery"}, ctx)
            expected = os.path.join(backup_dir, _SN, "recovery_a.img")
            self.assertTrue(out["canonical"])
            self.assertEqual(out["slot"], "_a")
            self.assertEqual(out["localPath"], expected)
            self.assertEqual(out["size"], 4096)
            self.assertTrue(os.path.isfile(expected))
            # 二次调用：同一路径原地覆盖（防堆积），不产生第二个文件。
            out2 = fastboot.fastboot_backup_partition({"partition": "recovery"}, ctx)
            self.assertEqual(out2["localPath"], expected)
            self.assertEqual(len([p for p in os.listdir(os.path.join(backup_dir, _SN))]), 1)
            # 登记命中（同槽）：同一 ctx 下 is_backed_up 为 True。
            self.assertTrue(_backup.is_backed_up(ctx, _SN, "recovery", "_a"))
        finally:
            import shutil

            shutil.rmtree(backup_dir, ignore_errors=True)

    def test_explicit_local_path_not_canonical(self):
        backup_dir = tempfile.mkdtemp(prefix="adm_backup_")
        dest = os.path.join(backup_dir, "custom.img")
        t = _SystemTransport(slot="_a")
        ctx = _ctx(transport=t, **{"backup.dir": backup_dir})
        try:
            out = fastboot.fastboot_backup_partition({"partition": "recovery", "localPath": dest}, ctx)
            self.assertFalse(out["canonical"])
            self.assertEqual(out["localPath"], dest)
            self.assertTrue(os.path.isfile(dest))
        finally:
            import shutil

            shutil.rmtree(backup_dir, ignore_errors=True)

    def test_slots_same_reported_through_tool(self):
        backup_dir = tempfile.mkdtemp(prefix="adm_backup_")
        t = _SystemTransport(slot="_a")
        ctx = _ctx(transport=t, **{"backup.dir": backup_dir})
        try:
            # 预登记兄弟槽 _b，sha256 与将拉取的内容一致。
            _backup.mark_backup(ctx, _SN, "recovery", slot="_b", sha256=_SHA, size=4096,
                                source="/tmp/r.img", mode="block_pull")
            out = fastboot.fastboot_backup_partition({"partition": "recovery"}, ctx)
            self.assertTrue(out["slotsSame"])
        finally:
            import shutil

            shutil.rmtree(backup_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
