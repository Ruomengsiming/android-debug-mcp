"""test_state.py —— StateManager（§5/§9）判别与闸一单元测试（stdlib unittest）。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config as configmod
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.state import StateManager, _first_iface, parse_probe, without_detail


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


class StubTransport:
    def device_status(self, serial=None):
        raise AssertionError("device_status 不应被调用（判别测试不走探针）")


class StubExec:
    def stage_script(self, *a, **k):
        raise AssertionError("stage_script 不应被调用")


def make_state(now=1000.0, **overrides):
    cfg = StubConfig(**overrides)
    return StateManager(cfg, StubTransport(), StubExec(), now=lambda: now)


def known_snapshot(**overrides):
    snap = {
        "serial": "TEST123",
        "mode": "recovery",
        "modeEvidence": {"adbTransport": "recovery"},
        "slot": "_b",
        "slotTrusted": False,
        "rootLevel": "root",
        "data": {
            "mounted": True,
            "writable": True,
            "decrypted": None,
            "localTmpReady": True,
            "mountOpts": "rw,seclabel",
        },
        "network": {"ifaces": [], "defaultRoutes": []},
        "props": {},
        "mounts": [{"target": "/data", "fstype": "f2fs", "opts": "rw,seclabel"}],
        "partitions": [],
        "ifaces": [],
        "routes": [],
        "probedAt": 1000,
    }
    snap.update(overrides)
    return snap


class TestParseProbe(unittest.TestCase):
    def test_parse_full_probe(self):
        out = (
            "PROBE_V1\n"
            "prop.ro.boot.slot_suffix=_b\n"
            "prop.ro.debuggable=0\n"
            "mount:/data|f2fs|rw\n"
            "partition:boot|32768|_b|block\n"
            "iface:wlan0|up|192.168.1.5|100|200|300|400|5\n"
            "route:wlan0|00000000|0101A8C0|0|0003\n"
            "idUid=0\n"
            "recoveryBin=1\n"
            "suContext=none\n"
            "dataMountKnown=1\n"
            "dataMountPoint=1\n"
            "dataFstype=f2fs\n"
            "dataRw=1\n"
            "dataLocalTmpReady=1\n"
            "dataMountOpts=rw,seclabel\n"
            "END\n"
        )
        data = parse_probe(out)
        self.assertEqual(data["props"]["ro.boot.slot_suffix"], "_b")
        self.assertEqual(data["mounts"], [{"target": "/data", "fstype": "f2fs", "opts": "rw"}])
        self.assertEqual(data["partitions"][0]["name"], "boot")
        self.assertEqual(data["partitions"][0]["size"], 32768 * 1024)
        self.assertEqual(data["ifaces"][0]["name"], "wlan0")
        self.assertEqual(data["routes"][0]["dest"], "00000000")
        self.assertEqual(data["idUid"], "0")
        self.assertEqual(data["dataMountKnown"], "1")
        self.assertEqual(data["dataFstype"], "f2fs")
        self.assertEqual(data["dataRw"], "1")

    def test_parse_empty(self):
        data = parse_probe("")
        self.assertEqual(data["props"], {})
        self.assertEqual(data["mounts"], [])

    # ---- T9：输出解析容错（空输出、异常行、缺字段、无 root 场景）----
    def test_parse_only_version_and_end(self):
        data = parse_probe("PROBE_V1\nEND\n")
        self.assertEqual(data["props"], {})
        self.assertEqual(data["mounts"], [])
        self.assertEqual(data["partitions"], [])

    def test_parse_malformed_lines_no_crash(self):
        out = (
            "PROBE_V1\n"
            "garbage line without equals\n"
            "prop.ro.debuggable=1\n"
            "mount:/data|f2fs\n"            # 只有 2 段 → 丢弃
            "partition:boot|notanint|_b|block\n"  # 非数字 blocks → 0
            "iface:wlan0|up\n"              # 字段不足 → 丢弃
            "route:x\n"                     # 字段不足 → 丢弃
            "dataMountPoint=1\n"
            "END\n"
        )
        data = parse_probe(out)
        self.assertEqual(data["props"]["ro.debuggable"], "1")
        self.assertEqual(data["mounts"], [])
        self.assertEqual(data["partitions"][0]["size"], 0)
        self.assertEqual(data["dataMountPoint"], "1")

    def test_parse_no_root_probe(self):
        # 无 root/无 su 场景：suContext=none，idUid 非 0
        out = (
            "PROBE_V1\n"
            "idUid=2000\n"
            "suContext=none\n"
            "magiskVersion=none\n"
            "dataMountKnown=1\n"
            "dataMountPoint=1\n"
            "dataFstype=ext4\n"
            "dataRw=1\n"
            "dataLocalTmpReady=0\n"
            "END\n"
        )
        data = parse_probe(out)
        self.assertEqual(data["idUid"], "2000")
        self.assertEqual(data["suContext"], "none")
        self.assertEqual(data["dataMountKnown"], "1")
        self.assertEqual(data["dataFstype"], "ext4")
        self.assertEqual(data["dataLocalTmpReady"], "0")


class TestModeDiscrimination(unittest.TestCase):
    def setUp(self):
        self.state = make_state()

    def _mode(self, adb, uid="unknown", recovery_bin="0"):
        base = {"modeEvidence": {"adbTransport": adb}}
        probe = {"idUid": uid, "recoveryBin": recovery_bin}
        return self.state._determine_mode(base, probe)

    def test_recovery_by_uid0(self):
        self.assertEqual(self._mode("recovery", uid="0"), "recovery")

    def test_recovery_by_binary(self):
        self.assertEqual(self._mode("recovery", uid="2000", recovery_bin="1"), "recovery")

    def test_recovery_unknown_when_no_evidence(self):
        self.assertEqual(self._mode("recovery", uid="2000", recovery_bin="0"), "unknown")

    def test_system_via_device_transport(self):
        self.assertEqual(self._mode("device", uid="2000"), "system")

    def test_unknown_transport(self):
        self.assertEqual(self._mode("offline", uid="2000"), "unknown")


class TestRootDiscrimination(unittest.TestCase):
    def setUp(self):
        self.state = make_state()

    def _root(self, mode, uid="unknown", su="none"):
        probe = {"idUid": uid, "suContext": su}
        return self.state._determine_root(mode, probe)

    def test_recovery_uid0_root(self):
        self.assertEqual(self._root("recovery", uid="0"), "root")

    def test_recovery_unknown_root(self):
        self.assertEqual(self._root("recovery", uid="2000"), "unknown")

    def test_system_magisk(self):
        self.assertEqual(self._root("system", su="u:r:magisk:s0"), "magisk")

    def test_system_root_via_suid0(self):
        self.assertEqual(self._root("system", su="su: uid=0"), "root")

    def test_system_none(self):
        self.assertEqual(self._root("system", su="none"), "none")


class TestDataDiscrimination(unittest.TestCase):
    def setUp(self):
        self.state = make_state()

    def _data(self, known=1, point=1, rw=1, fstype="f2fs", opts="rw", ltmp=1):
        probe = {
            "dataMountKnown": str(known),
            "dataMountPoint": str(point),
            "dataRw": str(rw),
            "dataFstype": fstype,
            "dataLocalTmpReady": str(ltmp),
            "dataMountOpts": opts,
        }
        return self.state._determine_data(probe)

    def test_mounted_writable(self):
        d = self._data()
        self.assertTrue(d["mounted"])
        self.assertTrue(d["writable"])

    def test_mounted_not_writable(self):
        d = self._data(rw=0)
        self.assertTrue(d["mounted"])
        self.assertFalse(d["writable"])

    def test_not_mounted(self):
        d = self._data(point=0)
        self.assertFalse(d["mounted"])
        self.assertIsNone(d["writable"])

    def test_unknown(self):
        d = self._data(known=0)
        self.assertIsNone(d["mounted"])
        self.assertIsNone(d["localTmpReady"])

    # ---- T9：recovery 域 /data 真挂载（f2fs + rw）不再误判未挂载 ----
    def test_recovery_f2fs_rw_mounted(self):
        d = self._data(fstype="f2fs", rw=1)
        self.assertTrue(d["mounted"])
        self.assertTrue(d["writable"])
        self.assertFalse(d["shadowDir"])
        self.assertEqual(d["fsType"], "f2fs")

    # ---- T9：tmpfs/ramdisk 影子目录仍拒（区分「真挂载持久存储」与「影子目录」）----
    def test_tmpfs_shadow_not_mounted(self):
        for fstype in ("tmpfs", "ramfs", "rootfs"):
            with self.subTest(fstype=fstype):
                d = self._data(fstype=fstype, rw=1)
                self.assertFalse(d["mounted"], f"fstype={fstype} 不应算真挂载")
                self.assertTrue(d["shadowDir"])
                self.assertIsNone(d["writable"])

    def test_unknown_fstype_not_persistent(self):
        for fstype in ("none", "", "unknown"):
            with self.subTest(fstype=fstype):
                self.assertFalse(self._data(fstype=fstype, point=1)["mounted"])

    def test_erofs_persistent(self):
        d = self._data(fstype="erofs", rw=1)
        self.assertTrue(d["mounted"])
        self.assertTrue(d["writable"])


class TestSlotTrust(unittest.TestCase):
    def setUp(self):
        self.state = make_state()

    def test_system_booted_trusted(self):
        probe = {"props": {"sys.boot_completed": "1"}}
        self.assertTrue(self.state._slot_trusted("system", "_b", probe))

    def test_recovery_untrusted(self):
        probe = {"props": {}}
        self.assertFalse(self.state._slot_trusted("recovery", "_b", probe))

    def test_unknown_slot_untrusted(self):
        probe = {"props": {"sys.boot_completed": "1"}}
        self.assertFalse(self.state._slot_trusted("system", "?", probe))


class TestNetworkFirstIface(unittest.TestCase):
    def test_first_wifi(self):
        ifaces = [{"name": "rmnet0"}, {"name": "wlan0"}, {"name": "wlan1"}]
        self.assertEqual(_first_iface(ifaces, ("wlan",)), "wlan0")

    def test_first_cell(self):
        ifaces = [{"name": "wlan0"}, {"name": "rmnet_data0"}]
        self.assertEqual(_first_iface(ifaces, ("rmnet", "wwan")), "rmnet_data0")

    def test_missing(self):
        self.assertIsNone(_first_iface([{"name": "wlan0"}], ("rmnet",)))


class TestRequireKnown(unittest.TestCase):
    def setUp(self):
        self.state = make_state()

    def test_known_ok(self):
        self.state.require_known(known_snapshot(), for_write=True)  # 不抛

    def test_unknown_mode_rejected(self):
        with self.assertRaises(MCPError) as cm:
            self.state.require_known(known_snapshot(mode="unknown"), for_write=True)
        self.assertEqual(cm.exception.code, ErrorCode.STATE_UNKNOWN)
        self.assertIn("mode", cm.exception.evidence.get("unknownFields", []))

    def test_unknown_root_rejected_for_write(self):
        with self.assertRaises(MCPError) as cm:
            self.state.require_known(known_snapshot(rootLevel="unknown"), for_write=True)
        self.assertEqual(cm.exception.code, ErrorCode.STATE_UNKNOWN)

    def test_unknown_data_rejected_for_write(self):
        snap = known_snapshot()
        snap["data"] = {"mounted": None, "writable": None}
        with self.assertRaises(MCPError) as cm:
            self.state.require_known(snap, for_write=True)
        self.assertEqual(cm.exception.code, ErrorCode.STATE_UNKNOWN)

    def test_require_known_disabled(self):
        state = make_state(require_known=False)
        state.require_known(known_snapshot(mode="unknown"), for_write=True)  # 不抛（策略关）

    def test_none_snapshot_rejected(self):
        with self.assertRaises(MCPError) as cm:
            self.state.require_known(None, for_write=True)
        self.assertEqual(cm.exception.code, ErrorCode.STATE_UNKNOWN)


class TestRequireMode(unittest.TestCase):
    def setUp(self):
        self.state = make_state()

    def test_match(self):
        self.state.require_mode(known_snapshot(mode="recovery"), ["recovery"], "tool_x")

    def test_mismatch(self):
        with self.assertRaises(MCPError) as cm:
            self.state.require_mode(known_snapshot(mode="recovery"), ["system"], "tool_x")
        self.assertEqual(cm.exception.code, ErrorCode.WRONG_MODE)

    def test_none_snapshot(self):
        with self.assertRaises(MCPError) as cm:
            self.state.require_mode(None, ["recovery"], "tool_x")
        self.assertEqual(cm.exception.code, ErrorCode.STATE_UNKNOWN)


class TestRequireRoot(unittest.TestCase):
    def setUp(self):
        self.state = make_state()

    def test_root_ok(self):
        self.state.require_root(known_snapshot(rootLevel="root"), "tool_x")

    def test_magisk_satisfies_root(self):
        self.state.require_root(known_snapshot(rootLevel="magisk"), "tool_x", need="root")

    def test_none_rejected(self):
        with self.assertRaises(MCPError) as cm:
            self.state.require_root(known_snapshot(rootLevel="none"), "tool_x")
        self.assertEqual(cm.exception.code, ErrorCode.NO_ROOT)

    def test_magisk_needs_magisk(self):
        with self.assertRaises(MCPError) as cm:
            self.state.require_root(known_snapshot(rootLevel="root"), "tool_x", need="magisk")
        self.assertEqual(cm.exception.code, ErrorCode.NO_ROOT)


class TestRequireDataWritable(unittest.TestCase):
    def setUp(self):
        self.state = make_state()

    def test_ok(self):
        self.state.require_data_writable(known_snapshot(), "tool_x")

    def test_not_mounted(self):
        snap = known_snapshot()
        snap["data"] = {"mounted": False, "writable": None}
        with self.assertRaises(MCPError) as cm:
            self.state.require_data_writable(snap, "tool_x")
        self.assertEqual(cm.exception.code, ErrorCode.DATA_NOT_MOUNTED)

    def test_not_writable(self):
        snap = known_snapshot()
        snap["data"] = {"mounted": True, "writable": False}
        with self.assertRaises(MCPError) as cm:
            self.state.require_data_writable(snap, "tool_x")
        self.assertEqual(cm.exception.code, ErrorCode.DATA_NOT_WRITABLE)

    # ---- T9：影子目录（tmpfs/ramdisk）仍拒，绝不因「能写」而放行 ----
    def test_shadow_dir_rejected(self):
        snap = known_snapshot()
        snap["data"] = {
            "mounted": False,
            "writable": None,
            "shadowDir": True,
            "fsType": "tmpfs",
            "mountOpts": "rw",
        }
        with self.assertRaises(MCPError) as cm:
            self.state.require_data_writable(snap, "probe_push")
        self.assertEqual(cm.exception.code, ErrorCode.DATA_NOT_MOUNTED)
        self.assertEqual(cm.exception.evidence["fsType"], "tmpfs")

    # ---- T9：判不出（mounted=None）≠ 未挂载；require_known 按 unknown 拒 ----
    def test_unknown_mounted_is_state_unknown_not_not_mounted(self):
        snap = known_snapshot()
        snap["data"] = {"mounted": None, "writable": None, "shadowDir": False}
        with self.assertRaises(MCPError) as cm:
            self.state.require_data_writable(snap, "probe_push")
        self.assertEqual(cm.exception.code, ErrorCode.STATE_UNKNOWN)
        self.assertIn("data.mounted", cm.exception.evidence.get("unknownFields", []))


class TestRecoveryDataSnapshot(unittest.TestCase):
    """T9：recovery 域 /data 判定经完整快照（_compose）端到端验证。"""

    def setUp(self):
        self.state = make_state()

    def _compose(self, probe_extra, mounts):
        base = {"serial": "TEST123", "modeEvidence": {"adbTransport": "recovery"}}
        probe = {
            "props": {},
            "mounts": mounts,
            "partitions": [],
            "ifaces": [],
            "routes": [],
            "idUid": "0",
            "recoveryBin": "1",
            "suContext": "none",
            "dataMountKnown": "1",
            "dataMountPoint": "1",
            "dataFstype": "f2fs",
            "dataRw": "1",
            "dataLocalTmpReady": "1",
            "dataMountOpts": "rw,lazytime,seclabel",
        }
        probe.update(probe_extra)
        return self.state._compose(base, probe)

    def test_recovery_mounted_not_rejected(self):
        snap = self._compose(
            {},
            [{"target": "/data", "fstype": "f2fs", "opts": "rw,seclabel"}],
        )
        self.assertEqual(snap["mode"], "recovery")
        self.assertTrue(snap["data"]["mounted"])
        self.assertTrue(snap["data"]["writable"])
        self.assertTrue(snap["data"]["localTmpReady"])
        self.state.require_known(snap, for_write=True)          # 不抛
        self.state.require_data_writable(snap, "probe_push")    # 不抛（T9 误判已修）

    def test_recovery_tmpfs_shadow_still_rejected(self):
        snap = self._compose(
            {"dataFstype": "tmpfs", "dataRw": "1"},
            [{"target": "/data", "fstype": "tmpfs", "opts": "rw"}],
        )
        self.assertFalse(snap["data"]["mounted"])
        self.assertTrue(snap["data"]["shadowDir"])
        self.assertFalse(self.state.is_mount_point(snap, "/data"))
        with self.assertRaises(MCPError) as cm:
            self.state.require_data_writable(snap, "probe_push")
        self.assertEqual(cm.exception.code, ErrorCode.DATA_NOT_MOUNTED)
        self.assertEqual(cm.exception.evidence["fsType"], "tmpfs")

    def test_recovery_unmounted_still_rejected(self):
        snap = self._compose(
            {"dataMountPoint": "0", "dataRw": "0", "dataFstype": "tmpfs"},
            [],
        )
        self.assertFalse(snap["data"]["mounted"])
        with self.assertRaises(MCPError) as cm:
            self.state.require_data_writable(snap, "probe_push")
        self.assertEqual(cm.exception.code, ErrorCode.DATA_NOT_MOUNTED)

    def test_recovery_unknown_mount_table_rejected(self):
        # 挂载表读不到 → 判不出即拒（§9.2），绝不猜
        snap = self._compose(
            {"dataMountKnown": "0", "dataMountPoint": "0", "dataRw": "0", "dataFstype": "none"},
            [],
        )
        self.assertIsNone(snap["data"]["mounted"])
        self.assertIsNone(snap["data"]["localTmpReady"])
        with self.assertRaises(MCPError) as cm:
            self.state.require_known(snap, for_write=True)
        self.assertEqual(cm.exception.code, ErrorCode.STATE_UNKNOWN)


class TestRequireSlotTrusted(unittest.TestCase):
    def setUp(self):
        self.state = make_state()

    def test_false_rejected(self):
        with self.assertRaises(MCPError) as cm:
            self.state.require_slot_trusted(known_snapshot(slotTrusted=False), "tool_x")
        self.assertEqual(cm.exception.code, ErrorCode.STATE_UNKNOWN)

    def test_true_ok(self):
        self.state.require_slot_trusted(known_snapshot(slotTrusted=True), "tool_x")

    def test_none_ok(self):
        self.state.require_slot_trusted(None, "tool_x")


class TestIsMountPoint(unittest.TestCase):
    def setUp(self):
        self.state = make_state()

    def test_true(self):
        self.assertTrue(self.state.is_mount_point(known_snapshot(), "/data"))

    def test_false(self):
        self.assertFalse(self.state.is_mount_point(known_snapshot(), "/system"))

    def test_missing_snapshot(self):
        self.assertFalse(self.state.is_mount_point({}, "/data"))

    # ---- T9：tmpfs 影子目录虽在挂载表，但非真挂载（持久存储）→ False ----
    def test_tmpfs_shadow_not_mount_point(self):
        snap = known_snapshot(mounts=[{"target": "/data", "fstype": "tmpfs", "opts": "rw"}])
        self.assertFalse(self.state.is_mount_point(snap, "/data"))

    def test_unknown_fstype_not_mount_point(self):
        snap = known_snapshot(mounts=[{"target": "/data", "fstype": "none", "opts": "rw"}])
        self.assertFalse(self.state.is_mount_point(snap, "/data"))

    def test_ramfs_shadow_not_mount_point(self):
        snap = known_snapshot(mounts=[{"target": "/data", "fstype": "ramfs", "opts": "rw"}])
        self.assertFalse(self.state.is_mount_point(snap, "/data"))


class TestIsFresh(unittest.TestCase):
    """probedAt=1000（ms，即 now=1.0s）；now 单位为秒，is_fresh 内部换算为 ms。"""

    def test_fresh(self):
        state = make_state(now=1.5)  # age=500ms < 3000
        self.assertTrue(state.is_fresh(known_snapshot()))

    def test_stale(self):
        state = make_state(now=5.0)  # age=4000ms > 3000
        self.assertFalse(state.is_fresh(known_snapshot()))

    def test_none(self):
        state = make_state()
        self.assertFalse(state.is_fresh(None))


class _ExecResult:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


_PROBE_SAMPLE = (
    "PROBE_V1\n"
    "prop.ro.boot.slot_suffix=_a\n"
    "prop.ro.debuggable=1\n"
    "mount:/data|f2fs|rw\n"
    "partition:boot|32768|_a|block\n"
    "iface:wlan0|up|192.168.1.5|100|200|300|400|5\n"
    "route:wlan0|00000000|0101A8C0|0|0003\n"
    "idUid=0\n"
    "recoveryBin=0\n"
    "suContext=none\n"
    "dataMountKnown=1\n"
    "dataMountPoint=1\n"
    "dataFstype=f2fs\n"
    "dataRw=1\n"
    "dataLocalTmpReady=1\n"
    "dataMountOpts=rw,seclabel\n"
    "END\n"
)

_BASE_SAMPLE = {
    "mode": "system",
    "serial": "TEST123",
    "modeEvidence": {"adbTransport": "device", "fastbootSerial": None},
    "slot": "unknown",
    "slotTrusted": False,
    "rootLevel": "unknown",
    "data": {"mounted": None, "writable": None, "decrypted": None, "localTmpReady": None},
    "network": {"ifaces": [], "defaultRoutes": [], "wifiIface": None, "cellIface": None},
    "props": {},
    "probedAt": 1000,
    "staleAfterMs": 3000,
}


class _SnapshotTransport:
    def __init__(self, probe_out=_PROBE_SAMPLE):
        self._probe_out = probe_out

    def device_status(self, serial=None):
        return dict(_BASE_SAMPLE)

    def push(self, serial, local, remote, *, timeout_ms=None):
        return _ExecResult(0, "", "")

    def run_remote_script(self, serial, remote_path, args=None, *, timeout_ms=None):
        return _ExecResult(0, self._probe_out, "")


class _SnapshotExec:
    def __init__(self):
        self.staged = []

    def stage_script(self, *a, **k):
        import os
        import tempfile

        fd, path = tempfile.mkstemp(prefix="adm_state_", suffix=".sh")
        os.close(fd)
        self.staged.append(path)
        return path


class TestSnapshotDetail(unittest.TestCase):
    """§5.1：detail=false 裁剪枚举明细（mounts/partitions/ifaces/routes），detail=true 内联。"""

    def _state(self):
        return StateManager(StubConfig(), _SnapshotTransport(), _SnapshotExec(), now=lambda: 2.0)

    def test_default_strips_detail(self):
        snap = self._state().snapshot("TEST123")
        for key in ("mounts", "partitions", "ifaces", "routes"):
            self.assertNotIn(key, snap)
        # 判据字段保留。
        self.assertEqual(snap["mode"], "system")
        self.assertEqual(snap["serial"], "TEST123")
        self.assertIn("rootLevel", snap)
        self.assertTrue(snap["data"]["mounted"])

    def test_detail_includes_enumerations(self):
        snap = self._state().snapshot("TEST123", detail=True)
        self.assertIn("mounts", snap)
        self.assertIn("partitions", snap)
        self.assertIn("ifaces", snap)
        self.assertIn("routes", snap)
        self.assertEqual(snap["mounts"][0]["target"], "/data")

    def test_cache_respects_detail(self):
        state = self._state()
        full = state.snapshot("TEST123", detail=True)
        lean = state.snapshot("TEST123")  # 命中缓存 → 裁剪视图
        self.assertIn("mounts", full)
        self.assertNotIn("mounts", lean)

    def test_without_detail_keeps_judgment_fields(self):
        snap = known_snapshot()
        lean = without_detail(snap)
        for key in ("mounts", "partitions", "ifaces", "routes"):
            self.assertNotIn(key, lean)
        self.assertEqual(lean["mode"], "recovery")
        self.assertTrue(lean["data"]["mounted"])


class TestCompactStatus(unittest.TestCase):
    """device_status 默认响应精简：去 null 占位噪声，只留关键状态。"""

    def test_compact_drops_placeholder_noise(self):
        from android_debug_mcp.tools import device

        compact = device._compact_status(dict(_BASE_SAMPLE))
        self.assertEqual(compact["mode"], "system")
        self.assertEqual(compact["serial"], "TEST123")
        self.assertEqual(compact["modeEvidence"]["adbTransport"], "device")
        # 占位噪声字段（未探针 → null 数组/对象）不应回给客户端。
        for key in ("data", "network", "props", "slotTrusted", "rootLevel"):
            self.assertNotIn(key, compact)


if __name__ == "__main__":
    unittest.main()
