"""test_files_push_refresh.py —— files_push 对 /data 写强制重探（§5.5 / §9.3 竞态回归）。

背景（真机场景）：进 recovery 后第一次快照 `/data` 未挂载 → 人工挂载/解密 `/data` → 立即 push。
StateManager 缓存（`state.probe.refresh_stale_ms`，默认 3000ms）里仍是「未挂载」的旧判定，
若 `files_push` 复用缓存，`require_data_writable` 会按旧值拒 DATA_NOT_MOUNTED；反之缓存若停在
「已挂载」，未挂载时也会放行——两类误判都源于用 stale 判据。

修复：`files_push` 对 /data 写传 `refresh=True`（写前强制重探，判据如实）。
本文件证明两个方向：
- 缓存「未挂载」+ 实际已挂载 → push 成功（旧缓存不误导，不再误拒）；
- 缓存「已挂载」+ 实际未挂载 → 仍如实拒 DATA_NOT_MOUNTED（错选挂载也拿到正确反馈）。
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
from android_debug_mcp.state import StateManager
from android_debug_mcp.tools import files

_SN = "SN12345"
_REMOTE = "/data/local/tmp/.adm_push_test.sh"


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
    def stage_script(self, content):
        fd, path = tempfile.mkstemp(prefix="adm_push_test_", suffix=".sh")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path


class _BaseTransport:
    """transport.device_status 恒返回 recovery 域轻量快照；探针输出可切换。"""

    _BASE = {
        "mode": "recovery",
        "serial": _SN,
        "modeEvidence": {"adbTransport": "recovery", "fastbootSerial": None},
        "slot": "unknown",
        "slotTrusted": False,
        "rootLevel": "unknown",
        "data": {"mounted": None, "writable": None, "decrypted": None, "localTmpReady": None},
        "network": {"ifaces": [], "defaultRoutes": [], "wifiIface": None, "cellIface": None},
        "props": {},
        "probedAt": 1000,
        "staleAfterMs": 3000,
    }

    def device_status(self, serial=None):
        return dict(self._BASE)

    def push(self, serial, local, remote, *, timeout_ms=None):
        return _Res(0)


def _probe(data_point, data_fstype, data_rw, opts, local_tmp_ready):
    """拼一份合法的 PROBE_V1 输出（recovery 域：idUid=0 + recoveryBin=1 → mode=recovery/root）。"""
    return (
        "PROBE_V1\n"
        "prop.ro.boot.slot_suffix=_a\n"
        "prop.ro.debuggable=0\n"
        "prop.ro.build.type=user\n"
        "idUid=0\n"
        "recoveryBin=1\n"
        "suContext=none\n"
        "magiskVersion=none\n"
        f"dataMountKnown=1\n"
        f"dataMountPoint={data_point}\n"
        f"dataFstype={data_fstype}\n"
        f"dataRw={data_rw}\n"
        f"dataMountOpts={opts}\n"
        f"dataLocalTmpReady={local_tmp_ready}\n"
        + ('mount:/data|f2fs|rw,seclabel\n' if data_point == "1" else "")
        + "END\n"
    )


_NOT_MOUNTED = _probe("0", "none", "0", "none", "0")
_MOUNTED = _probe("1", "f2fs", "1", "rw,seclabel", "0")


class TestFilesPushDataRefresh(unittest.TestCase):
    """/data 写强制重探：两个方向的判据都如实。"""

    def _harness(self, probe_out):
        transport = _BaseTransport()
        transport.run_remote_script = lambda serial, remote, args=None, *, timeout_ms=None: _Res(0, probe_out, "")
        state = StateManager(StubConfig(), transport, _FakeExec(), now=lambda: 2.0)
        ctx = ToolContext(
            config=StubConfig(),
            transport=transport,
            exec=_FakeExec(),
            state=state,
            policy=PolicyEngine(StubConfig()),
        )
        return transport, state, ctx

    def _local_file(self):
        fd, path = tempfile.mkstemp(prefix="adm_src_", suffix=".sh")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("#!/system/bin/sh\n")
        return path

    def test_stale_not_mounted_cache_does_not_block_after_mount(self):
        """缓存「未挂载」（新鲜，age=0）+ 设备实际已挂载 → push 成功（重探拿到新判据）。"""
        transport, state, ctx = self._harness(_NOT_MOUNTED)
        state.snapshot(_SN)  # 首次快照 → 缓存 /data 未挂载
        transport.run_remote_script = lambda serial, remote, args=None, *, timeout_ms=None: _Res(0, _MOUNTED, "")
        snap = state.snapshot(_SN)
        self.assertFalse(snap["data"]["mounted"])  # 确认缓存确实是「未挂载」

        src = self._local_file()
        expected = os.path.getsize(src)
        try:
            out = files.files_push({"localPath": src, "remotePath": _REMOTE}, ctx)
        finally:
            os.unlink(src)
        self.assertEqual(out["remotePath"], _REMOTE)
        self.assertEqual(out["bytes"], expected)
        self.assertEqual(out["mode"], "0755")  # 默认模式回显（证明真执行，非 dry-run 计划）

    def test_stale_mounted_cache_does_not_pass_when_not_mounted(self):
        """缓存「已挂载」+ 设备实际未挂载 → 仍如实拒 DATA_NOT_MOUNTED（错选挂载也有正确反馈）。"""
        transport, state, ctx = self._harness(_MOUNTED)
        state.snapshot(_SN)  # 首次快照 → 缓存 /data 已挂载
        snap = state.snapshot(_SN)
        self.assertTrue(snap["data"]["mounted"])
        transport.run_remote_script = lambda serial, remote, args=None, *, timeout_ms=None: _Res(0, _NOT_MOUNTED, "")

        src = self._local_file()
        try:
            with self.assertRaises(MCPError) as cm:
                files.files_push({"localPath": src, "remotePath": _REMOTE}, ctx)
        finally:
            os.unlink(src)
        self.assertEqual(cm.exception.code, ErrorCode.DATA_NOT_MOUNTED)
        self.assertFalse(cm.exception.evidence["isMountPoint"])


if __name__ == "__main__":
    unittest.main()
