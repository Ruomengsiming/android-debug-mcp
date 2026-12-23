"""test_debugfs_readonly.py —— 块 A：debugfs 只读通道 + 读取即崩机防护。

- `check_path_readonly`：命中 `path_whitelist` ∪ `readonly_path_whitelist` 放行，否则 PATH_DENIED；
  hint 同时列出两张表。`check_path`（写入通道）**不**认 readonly 表 —— 放行 debugfs 读不会连带开放写入。
- `check_dangerous_debugfs_read`：命中 `dangerous_debugfs_read_paths` 任一前缀 → UNSUPPORTED
  （读即内核重启，不是读失败）；默认空表永不命中。
- files 工具族接线：files_ls / files_stat / files_checksum 走只读通道；files_push 仍走写入通道；
  四个只读工具读前都调 `check_dangerous_debugfs_read`（files_pull 的 transport.pull 不应被触达）。
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config as configmod
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.policy import PolicyEngine
from android_debug_mcp.registry import ToolContext
from android_debug_mcp.tools import files

_SN = "SN12345"

_DEBUGFS_SAFE = "/sys/kernel/debug/ipa/ip4_flt"
_DEBUGFS_DANGER = "/sys/kernel/debug/ipa/ip4_rt"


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


def _policy(**overrides):
    return PolicyEngine(StubConfig(**overrides))


class _Res:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class _FakeExec:
    def __init__(self):
        self.pushed = []

    def stage_script(self, content):
        fd, path = tempfile.mkstemp(prefix="adm_scratch_", suffix=".sh")
        with open(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path


class _FakeTransport:
    def __init__(self, **snapshot):
        self._snapshot = snapshot
        self.pull_calls = []
        self.push_calls = []
        self.run_calls = []
        self.stage_paths = []

    def device_status(self, serial=None):
        snap = dict(self._snapshot)
        snap.setdefault("mode", "system")
        snap.setdefault("serial", serial or _SN)
        snap.setdefault("modeEvidence", {"adbTransport": "device"})
        return snap

    def push(self, serial, local, remote, *, timeout_ms=None):
        self.push_calls.append((serial, local, remote))
        return _Res(0)

    def run_remote_script(self, serial, remote, args=None, *, timeout_ms=None):
        self.run_calls.append((serial, remote, args))
        return _Res(0, "name|/sys/kernel/debug/ipa/ip4_flt|123|Jan 1 00:00|-rw-r--r--\n", "")

    def pull(self, serial, remote, local, *, timeout_ms=None):
        self.pull_calls.append((serial, remote, local))
        return _Res(0)


def _ctx(exec_=None, transport=None, policy=None):
    return ToolContext(
        config=StubConfig(),
        transport=transport or _FakeTransport(),
        exec=exec_ or _FakeExec(),
        state=None,
        policy=policy if policy is not None else _policy(),
    )


class TestCheckPathReadonly(unittest.TestCase):
    def test_write_whitelist_allowed(self):
        _policy().check_path_readonly("/data/local/tmp/x.sh")  # 不抛

    def test_readonly_whitelist_allows_debugfs(self):
        _policy().check_path_readonly(_DEBUGFS_SAFE)  # 不抛（readonly 表放行）

    def test_outside_both_denied_and_hint_lists_tables(self):
        with self.assertRaises(MCPError) as cm:
            _policy().check_path_readonly("/vendor/nope")
        self.assertEqual(cm.exception.code, ErrorCode.PATH_DENIED)
        self.assertIn("readonly_path_whitelist", cm.exception.hint)
        self.assertIn("/sys/kernel/debug", cm.exception.hint)
        self.assertIn("/data/local/tmp", cm.exception.hint)

    def test_check_path_write_channel_not_opened_by_readonly(self):
        # 写入通道（check_path）不认 readonly 表：debugfs 写入仍被拦。
        with self.assertRaises(MCPError) as cm:
            _policy().check_path(_DEBUGFS_SAFE)
        self.assertEqual(cm.exception.code, ErrorCode.PATH_DENIED)


class TestCheckDangerousDebugfsRead(unittest.TestCase):
    def test_configured_prefix_rejected_unsupported(self):
        p = _policy(dangerous_debugfs_read_paths=["/sys/kernel/debug/ipa/ip4_rt"])
        with self.assertRaises(MCPError) as cm:
            p.check_dangerous_debugfs_read(_DEBUGFS_DANGER)
        self.assertEqual(cm.exception.code, ErrorCode.UNSUPPORTED)
        self.assertIn("ip4_flt", cm.exception.hint)  # hint 给安全替代

    def test_safe_path_not_rejected(self):
        p = _policy(dangerous_debugfs_read_paths=["/sys/kernel/debug/ipa/ip4_rt"])
        p.check_dangerous_debugfs_read(_DEBUGFS_SAFE)  # 不抛

    def test_default_empty_never_rejects(self):
        _policy().check_dangerous_debugfs_read(_DEBUGFS_DANGER)  # 默认空表永不命中


class TestFilesWiring(unittest.TestCase):
    def test_files_ls_readonly_channel_open(self):
        ctx = _ctx()
        out = files.files_ls({"remotePath": _DEBUGFS_SAFE}, ctx)
        self.assertIn("entries", out)

    def test_files_ls_outside_denied(self):
        ctx = _ctx()
        with self.assertRaises(MCPError) as cm:
            files.files_ls({"remotePath": "/vendor/nope"}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.PATH_DENIED)

    def test_files_push_write_channel_still_denies_debugfs(self):
        ctx = _ctx()
        with self.assertRaises(MCPError) as cm:
            files.files_push({"localPath": __file__, "remotePath": _DEBUGFS_SAFE}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.PATH_DENIED)

    def test_files_pull_dangerous_not_touching_transport(self):
        t = _FakeTransport()
        ctx = _ctx(transport=t, policy=_policy(dangerous_debugfs_read_paths=["/sys/kernel/debug/ipa/ip4_rt"]))
        with self.assertRaises(MCPError) as cm:
            files.files_pull({"remotePath": _DEBUGFS_DANGER, "localPath": "/tmp/x.img"}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.UNSUPPORTED)
        self.assertEqual(t.pull_calls, [])  # 防护在读之前，绝不下发 pull

    def test_files_checksum_dangerous_unsupported(self):
        ctx = _ctx(policy=_policy(dangerous_debugfs_read_paths=["/sys/kernel/debug/ipa/ip4_rt"]))
        with self.assertRaises(MCPError) as cm:
            files.files_checksum({"remotePath": _DEBUGFS_DANGER, "algo": "sha256"}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.UNSUPPORTED)

    def test_files_stat_dangerous_unsupported(self):
        ctx = _ctx(policy=_policy(dangerous_debugfs_read_paths=["/sys/kernel/debug/ipa/ip4_rt"]))
        with self.assertRaises(MCPError) as cm:
            files.files_stat({"remotePath": _DEBUGFS_DANGER}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.UNSUPPORTED)


if __name__ == "__main__":
    unittest.main()
