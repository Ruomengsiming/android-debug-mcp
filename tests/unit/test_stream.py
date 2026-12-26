"""test_stream.py —— shell_stream_*（跑脚本时三通道日志增量读取）单测。

覆盖：
- 注册与分级：start/stop=L2（默认 dry-run），read=L0 只读（调用方需循环轮询，不能要令牌）。
- 闸二/闸三：dry-run 不产生任何设备侧写动作；channels 必须含 script；未知通道拒。
- 通道降级如实上报：recovery 域 system=WRONG_MODE；无 root 时 kernel=NO_ROOT（脚本通道照常）；
  无 dmesg 二进制=NO_DMESG。绝不用空 lines 冒充「没有日志」。
- 游标语义：只推进已交付的**完整行**；maxLines clamp 到 stream.read_max_lines；pending 报积压。
- stop 只探 TOTAL 不推进游标（调用方再 read 一次收尾）。
- 行切分口径必须与设备侧 `wc -l` 一致（只按 \\n，\\v/\\f/\\u2028 不得额外断行）。
- R16 红线：内核通道模板绝不含 dmesg -c/-C，且不被 scan_script 判为 R16。
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config as configmod
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.exec import ExecResult
from android_debug_mcp.policy import PolicyEngine
from android_debug_mcp.registry import ToolContext
from android_debug_mcp.server import build_context
from android_debug_mcp.tools import shell as shell_mod
from android_debug_mcp.tools import stream

_SERIAL = "SN12345"
_SCRIPT = "/data/local/tmp/x.sh"


class FakeExec:
    def __init__(self):
        self.staged = []

    def stage_script(self, content, suffix=".sh"):
        fd, path = tempfile.mkstemp(suffix=suffix)
        os.close(fd)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        self.staged.append(content)
        return path


class FakeTransport:
    """按设备侧脚本路径分派（比按调用顺序排队稳：多一次 push 也不会错位）。"""

    def __init__(
        self,
        mode="system",
        script_body="#!/system/bin/sh\necho hi\n",
        files=None,
        has_cmd=None,
        bg_alive=True,
    ):
        self.mode = mode
        self.script_body = script_body
        self.files = dict(files or {})
        self.has_cmd = dict(has_cmd or {})
        self.bg_alive = bg_alive
        self.push_calls = []
        self.run_calls = []
        self.adb_calls = []

    def device_status(self, serial=None):
        return {
            "serial": serial or _SERIAL,
            "mode": self.mode,
            "modeEvidence": {"adbTransport": "recovery" if self.mode == "recovery" else "device"},
            "slot": "unknown",
            "slotTrusted": False,
            "rootLevel": "root",
            "props": {},
            "data": {"mounted": True, "writable": True},
        }

    def push(self, serial, local, remote, *, timeout_ms=None):
        self.push_calls.append(remote)
        return ExecResult(0, "", "")

    def run_adb(self, args, *, timeout_ms=None):
        self.adb_calls.append(list(args))
        return ExecResult(0, self.script_body, "")

    def run_remote_script(self, serial, remote, args=None, *, timeout_ms=None):
        argv = [str(a) for a in (args or [])]
        self.run_calls.append((remote, argv))
        if remote.endswith(".adm_stream_read.sh"):
            return self._read(argv)
        if remote.endswith(".adm_stream_has_cmd.sh"):
            return ExecResult(0, "has=1\n" if self.has_cmd.get(argv[0], True) else "has=0\n", "")
        if remote.endswith(".adm_stream_status.sh"):
            return ExecResult(0, "alive=yes\nbytes=64\n" if self.bg_alive else "alive=no\nbytes=64\n", "")
        if remote.endswith(".adm_stream_stop.sh"):
            return ExecResult(0, "stopped=term\n", "")
        if remote.endswith(".adm_bg_status.sh"):
            return ExecResult(0, "alive=yes\nbytes=64\n", "")
        return ExecResult(0, "started\n", "")

    def _read(self, argv):
        """复刻 stream_read.sh 的语义：游标 = 完整行数，只在整行处推进。"""
        path, skip, maxl = argv[0], int(argv[1]), int(argv[2])
        if path not in self.files:
            return ExecResult(0, "STATE missing\nTOTAL 0\nLINES 0\nEND\n", "")
        lines = self.files[path]
        total = len(lines)
        if total <= skip:
            return ExecResult(0, "STATE ok\nTOTAL %d\nLINES 0\nEND\n" % total, "")
        want = min(total - skip, maxl)
        head = "STATE ok\nTOTAL %d\nLINES %d\nEND\n" % (total, want)
        if want <= 0:
            return ExecResult(0, head, "")
        return ExecResult(0, head + "\n".join(lines[skip:skip + want]) + "\n", "")


class FakeState:
    def __init__(self, error=None):
        self.error = error

    def snapshot(self, serial=None, refresh=False, *, for_write=False, detail=False):
        if self.error is not None:
            raise self.error
        return {"mode": "system", "rootLevel": "root", "data": {"mounted": True, "writable": True}}

    def require_root(self, snapshot, tool, *, need="root"):
        if self.error is not None:
            raise self.error
        return None


def _executable_lines(script):
    """剥掉注释行后的可执行内容（注释里出现某个词不代表脚本会用它）。"""
    return "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))


def _ctx(transport, state=None):
    return ToolContext(
        config=configmod,
        transport=transport,
        exec=FakeExec(),
        state=state,
        policy=PolicyEngine(configmod),
    )


def _no_root_error():
    return MCPError(
        ErrorCode.NO_ROOT, "非 root 系统侧不可用", hint="h", evidence={}, level="L0", actionable="blocker"
    )


def _start(ctx, params):
    """dry-run 取令牌 → 带令牌真正启动（两次 plan 必须一致）。"""
    first = stream.shell_stream_start(dict(params), ctx)
    token = first["confirmToken"]
    confirmed = dict(params)
    confirmed["confirmToken"] = token
    return stream.shell_stream_start(confirmed, ctx)


class StreamCase(unittest.TestCase):
    def setUp(self):
        configmod.reset()
        stream._STREAMS.clear()
        shell_mod._JOBS.clear()


class TestStreamRegister(StreamCase):
    def test_three_tools_registered(self):
        registry, _ = build_context()
        for name in ("shell_stream_start", "shell_stream_read", "shell_stream_stop"):
            self.assertIsNotNone(registry.get(name), name)
        self.assertEqual(len(registry.names()), 60)

    def test_levels_and_annotations(self):
        registry, _ = build_context()
        start = registry.get("shell_stream_start")
        read = registry.get("shell_stream_read")
        stop = registry.get("shell_stream_stop")
        self.assertEqual((start.risk_level, read.risk_level, stop.risk_level), ("L2", "L0", "L2"))
        # 轮询接口必须只读：调用方要循环 read，不能每次都要确认令牌。
        self.assertTrue(read.annotations.get("readOnlyHint"))
        self.assertNotIn("confirmToken", read.input_schema["properties"])
        self.assertIn("confirmToken", start.input_schema["properties"])


class TestStreamStartGates(StreamCase):
    def test_dry_run_touches_no_device_write(self):
        t = FakeTransport()
        out = stream.shell_stream_start({"remotePath": _SCRIPT}, _ctx(t))
        self.assertTrue(out["confirm_required"])
        self.assertEqual(out["would_run"]["remotePath"], _SCRIPT)
        self.assertIn("confirmToken", out)
        self.assertEqual(t.push_calls, [])  # 审批在启动任何采集器之前

    def test_channels_must_contain_script(self):
        t = FakeTransport()
        with self.assertRaises(MCPError) as cm:
            stream.shell_stream_start({"remotePath": _SCRIPT, "channels": ["system"]}, _ctx(t))
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)
        self.assertIn("script", cm.exception.hint)

    def test_unknown_channel_rejected(self):
        t = FakeTransport()
        with self.assertRaises(MCPError) as cm:
            stream.shell_stream_start({"remotePath": _SCRIPT, "channels": ["script", "trace"]}, _ctx(t))
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)


class TestStreamChannels(StreamCase):
    def test_recovery_system_channel_wrong_mode(self):
        t = FakeTransport(mode="recovery")
        out = _start(_ctx(t), {"remotePath": _SCRIPT, "channels": ["script", "system"]})
        self.assertTrue(out["channels"]["script"]["available"])
        self.assertFalse(out["channels"]["system"]["available"])
        self.assertEqual(out["channels"]["system"]["reason"], "WRONG_MODE")

    def test_kernel_no_root_degrades_but_script_survives(self):
        t = FakeTransport(mode="system")
        ctx = _ctx(t, state=FakeState(error=_no_root_error()))
        out = _start(ctx, {"remotePath": _SCRIPT, "channels": ["script", "kernel"]})
        self.assertTrue(out["channels"]["script"]["available"])
        self.assertFalse(out["channels"]["kernel"]["available"])
        self.assertEqual(out["channels"]["kernel"]["reason"], "NO_ROOT")

    def test_kernel_missing_binary_reports_no_dmesg(self):
        t = FakeTransport(mode="recovery", has_cmd={"dmesg": False})
        out = _start(_ctx(t), {"remotePath": _SCRIPT, "channels": ["script", "kernel"]})
        self.assertFalse(out["channels"]["kernel"]["available"])
        self.assertEqual(out["channels"]["kernel"]["reason"], "NO_DMESG")

    def test_unavailable_channel_read_reports_reason_not_empty_lines(self):
        t = FakeTransport(mode="recovery")
        ctx = _ctx(t)
        out = _start(ctx, {"remotePath": _SCRIPT, "channels": ["script", "system"]})
        read = stream.shell_stream_read({"streamId": out["streamId"], "channels": ["system"]}, ctx)
        entry = read["channels"]["system"]
        self.assertFalse(entry["available"])
        self.assertEqual(entry["reason"], "WRONG_MODE")
        self.assertEqual(entry["lines"], [])


class TestStreamCursor(StreamCase):
    def _started(self, lines=None, **overrides):
        configmod.reset()
        for key, value in overrides.items():
            configmod.set_policy(key, value)
        t = FakeTransport()
        ctx = _ctx(t)
        out = _start(ctx, {"remotePath": _SCRIPT, "channels": ["script"]})
        if lines is not None:
            t.files[out["channels"]["script"]["file"]] = lines
        return t, ctx, out["streamId"]

    def test_cursor_advances_only_delivered_lines(self):
        t, ctx, sid = self._started(["l1", "l2", "l3", "l4"])
        first = stream.shell_stream_read({"streamId": sid, "maxLines": 2}, ctx)["channels"]["script"]
        self.assertEqual(first["lines"], ["l1", "l2"])
        self.assertEqual(first["cursor"], 2)
        self.assertEqual(first["total"], 4)
        self.assertEqual(first["pending"], 2)
        second = stream.shell_stream_read({"streamId": sid}, ctx)["channels"]["script"]
        self.assertEqual(second["lines"], ["l3", "l4"])
        self.assertEqual(second["cursor"], 4)
        self.assertEqual(second["pending"], 0)

    def test_max_lines_clamped_to_policy(self):
        t, ctx, sid = self._started([str(i) for i in range(10)], **{"stream.read_max_lines": 3})
        entry = stream.shell_stream_read({"streamId": sid, "maxLines": 100}, ctx)["channels"]["script"]
        self.assertEqual(len(entry["lines"]), 3)
        self.assertEqual(entry["pending"], 7)

    def test_partial_trailing_line_not_delivered(self):
        # 设备侧 wc -l 只数 '\n'：末尾半行不计入 total → 不会被当成整行交付。
        t, ctx, sid = self._started(["l1", "l2"])
        entry = stream.shell_stream_read({"streamId": sid}, ctx)["channels"]["script"]
        self.assertEqual(entry["lines"], ["l1", "l2"])
        self.assertEqual(entry["cursor"], 2)

    def test_missing_file_reports_state(self):
        t, ctx, sid = self._started()
        entry = stream.shell_stream_read({"streamId": sid}, ctx)["channels"]["script"]
        self.assertEqual(entry["state"], "missing")
        self.assertEqual(entry["lines"], [])
        self.assertEqual(entry["cursor"], 0)

    def test_unknown_stream_rejected(self):
        with self.assertRaises(MCPError) as cm:
            stream.shell_stream_read({"streamId": "nope"}, _ctx(FakeTransport()))
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)


class TestStreamStop(StreamCase):
    def test_stop_reports_pending_and_keeps_cursor(self):
        t = FakeTransport()
        ctx = _ctx(t)
        out = _start(ctx, {"remotePath": _SCRIPT, "channels": ["script"]})
        t.files[out["channels"]["script"]["file"]] = ["l1", "l2", "l3"]
        stream.shell_stream_read({"streamId": out["streamId"], "maxLines": 1}, ctx)
        first = stream.shell_stream_stop({"streamId": out["streamId"]}, ctx)
        token = first["confirmToken"]
        stopped = stream.shell_stream_stop({"streamId": out["streamId"], "confirmToken": token}, ctx)
        self.assertEqual(stopped["channels"]["script"]["pending"], 2)  # 还有 2 行没读
        # 游标未被 stop 推进：再 read 一次仍能拿到那 2 行。
        after = stream.shell_stream_read({"streamId": out["streamId"]}, ctx)["channels"]["script"]
        self.assertEqual(after["lines"], ["l2", "l3"])
        self.assertEqual(after["cursor"], 3)


class TestParseRead(unittest.TestCase):
    def test_control_chars_do_not_split_lines(self):
        # \f / \v / \u2028 不是 \n：设备侧 wc -l 不数它们，主机多切一刀就会漏读。
        header, data = stream._parse_read("STATE ok\nTOTAL 1\nLINES 1\nEND\na\x0cb\n")
        self.assertEqual(header["TOTAL"], "1")
        self.assertEqual(data, ["a\x0cb"])
        _, data2 = stream._parse_read("STATE ok\nTOTAL 1\nLINES 1\nEND\na\u2028b\n")
        self.assertEqual(data2, ["a\u2028b"])

    def test_crlf_stripped(self):
        _, data = stream._parse_read("STATE ok\nTOTAL 1\nLINES 1\nEND\nl1\r\n")
        self.assertEqual(data, ["l1"])

    def test_empty_data_region(self):
        header, data = stream._parse_read("STATE ok\nTOTAL 5\nLINES 0\nEND\n")
        self.assertEqual(data, [])
        self.assertEqual(header["LINES"], "0")

    def test_no_end_marker_yields_no_data(self):
        _, data = stream._parse_read("STATE ok\nTOTAL 3\n")
        self.assertEqual(data, [])


class TestDeviceScripts(unittest.TestCase):
    def test_kernel_template_never_clears_dmesg(self):
        text = stream._KMSG_TEMPLATE
        self.assertNotIn("dmesg -c", text)
        self.assertNotIn("dmesg -C", text)

    def test_kernel_template_not_flagged_by_r16(self):
        configmod.reset()
        policy = PolicyEngine(configmod)
        self.assertEqual([h for h in policy.scan_script(stream._KMSG_TEMPLATE) if h["redline"] == "R16"], [])
        # 反向对照：真 dmesg -c 必须命中（否则上面的断言没有意义）。
        self.assertTrue([h for h in policy.scan_script("dmesg -c\n") if h["redline"] == "R16"])

    def test_kernel_template_placeholders_resolved(self):
        text = (
            stream._KMSG_TEMPLATE.replace("__OUT__", "/tmp/k.log")
            .replace("__INTERVAL__", "1")
            .replace("__STATE__", "/tmp/k.ts")
        )
        self.assertNotIn("__OUT__", text)
        self.assertNotIn("__INTERVAL__", text)
        self.assertNotIn("__STATE__", text)
        self.assertIn("out=\"/tmp/k.log\"", text)

    def test_read_script_uses_line_cursor_primitives(self):
        self.assertIn("wc -l", stream._READ)
        self.assertIn("tail -n +", stream._READ)
        self.assertIn("head -n", stream._READ)

    def test_supervise_enforces_cap_without_truncating(self):
        self.assertIn("-ge", stream._SUPERVISE)
        self.assertIn("cap_exceeded", stream._SUPERVISE)

    def test_status_uses_pidfile_not_pkill(self):
        # 真机 toybox 0.8.9：pkill -0 报 bad -L '0'，且 pkill -f 会把状态脚本自己匹配上。
        executable = _executable_lines(stream._STATUS)
        self.assertIn('kill -0 "$pid"', executable)
        self.assertNotIn("pkill", executable)

    def test_stop_kills_whole_process_group(self):
        # setsid 让采集器自成进程组（PGID == pidfile 里的 pid），按组杀才能连子进程一起带走。
        self.assertIn('kill -TERM -- -"$pid"', stream._STOP)
        self.assertIn('kill -KILL -- -"$pid"', stream._STOP)

    def test_launch_writes_process_group_pidfile(self):
        self.assertIn('echo $! > "$6"', stream._LAUNCH)

    def test_bg_signal_cannot_kill_itself(self):
        # 真机实测：信号脚本 argv 里含目标脚本路径，pkill -f 会自杀（exit 143）。
        self.assertIn("trap ''", shell_mod._BG_SIGNAL)

    def test_stop_also_kills_su_launched_poller(self):
        # 真机实测：su 把内核轮询器放进另一个进程组且是 root 进程，只杀组长会留下孤儿。
        executable = _executable_lines(stream._STOP)
        self.assertIn("poller.pid", executable)
        self.assertIn("su -c", executable)

    def test_stop_kills_collector_child_group(self):
        # logcat 是 sh 壳的孙进程，须按 child.pid 整组杀，否则孤儿继续写日志。
        self.assertIn("child.pid", _executable_lines(stream._STOP))
        self.assertIn("child.pid", _executable_lines(stream._SUPERVISE))

    def test_poller_records_its_own_group_pid(self):
        self.assertIn('echo $$ > "$out.poller.pid"', _executable_lines(stream._KMSG_TEMPLATE))

    def test_cap_default_large_enough_for_logcat(self):
        # 真机：logcat 数秒写 13 MB，4 MiB 上限会让 system 通道刚起步就被看门狗停掉。
        configmod.reset()
        self.assertGreaterEqual(configmod.get_policy("stream.max_file_bytes"), 16 * 1024 * 1024)


class TestKernelPrivilege(StreamCase):
    """真机：adb shell 用户读 dmesg 是 klogctl: Permission denied → 系统域必须走 su。"""

    def test_system_mode_wraps_poller_with_su(self):
        ctx = _ctx(FakeTransport(mode="system"), state=FakeState())
        out = _start(ctx, {"remotePath": _SCRIPT, "channels": ["script", "kernel"]})
        self.assertTrue(out["channels"]["kernel"]["available"])
        wrappers = [c for c in ctx.exec.staged if "exec su -c" in c]
        self.assertEqual(len(wrappers), 1)
        self.assertIn("poller.sh", wrappers[0])

    def test_recovery_mode_runs_poller_directly(self):
        ctx = _ctx(FakeTransport(mode="recovery"), state=FakeState())
        out = _start(ctx, {"remotePath": _SCRIPT, "channels": ["script", "kernel"]})
        self.assertTrue(out["channels"]["kernel"]["available"])
        self.assertEqual([c for c in ctx.exec.staged if "exec su -c" in c], [])


if __name__ == "__main__":
    unittest.main()
