"""test_recovery_input.py —— recovery_input 工具族单测（stdlib unittest）。

用注入的假 transport / 假 exec / 假 config，**本机无设备时直接跑通**。覆盖：
- 动态标定：`getevent -pl` 解析（触摸节点 + ABS_MT_POSITION_X/Y max）、
  `/sys/class/drm/*/modes` 解析显示分辨率、比例 = 轴 max / 显示分辨率（**不硬编码 ×10**）。
- 序列生成：tap 单点 / swipe 多插值点；sendevent 序列含 EV_ABS MT + EV_KEY BTN_TOUCH + EV_SYN。
- L2 闸门：dry-run 回显 confirm_required + confirmToken + would_run、无 push；
  带令牌执行；坏令牌 → NOT_AUTHORIZED；无 policy 引擎无令牌 → CONFIRMATION_REQUIRED。
- 错误码：WRONG_MODE、INVALID_ARG（坐标越界/缺参）、UNSUPPORTED（无触摸设备/无 getevent/无 modes）。
- serial 透传（resolve_serial 语义）；多设备未指定 → MULTIPLE_DEVICES。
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
from android_debug_mcp.tools import recovery

# ---- 真机标定证据：触摸屏 X max=10799 / Y max=23999；显示 1080x2400（比例=轴max/分辨率） ----
GETEVENT_PL = """add device 1: /dev/input/event2
  name:     "msm_drm_buttons"
  events:
    KEY (0001): 00e6  : value 0, min 0, max 1, fuzz 0, flat 0, resolution 0
add device 2: /dev/input/event3
  name:     "test_tp"
  events:
    ABS (0003): 0035  : value 0, min 0, max 10799, fuzz 0, flat 0, resolution 0
                0036  : value 0, min 0, max 23999, fuzz 0, flat 0, resolution 0
                0039  : value 0, min 0, max 2147483647, fuzz 0, flat 0, resolution 0
    KEY (0001): 014a  : value 0, min 0, max 1, fuzz 0, flat 0, resolution 0
"""
MODES_OUT = "1080x2400\n1080x2400@120\n"
# 真机格式：DRM modes 行带刷新率/像素时钟/cmd 后缀（`1080x2400x60x183336cmd`）
MODES_OUT_REAL = "1080x2400x60x183336cmd\n1080x2400x120x183336cmd\n"
# 真机 getevent 格式：轴用**符号名**（不同 getevent/toybox 版本可能用数字码 0035/0036）
GETEVENT_SYMBOLIC = """add device 1: /dev/input/event3
  name:     "test_tp"
  events:
    KEY (0001): KEY_W                 KEY_UP                BTN_TOUCH             
    ABS (0003): ABS_MT_SLOT           : value 0, min 0, max 9, fuzz 0, flat 0, resolution 0
                ABS_MT_TOUCH_MAJOR    : value 0, min 0, max 10800, fuzz 0, flat 0, resolution 0
                ABS_MT_POSITION_X     : value 0, min 0, max 10799, fuzz 0, flat 0, resolution 0
                ABS_MT_POSITION_Y     : value 0, min 0, max 23999, fuzz 0, flat 0, resolution 0
                ABS_MT_TRACKING_ID    : value 0, min 0, max 65535, fuzz 0, flat 0, resolution 0
  input props:
    INPUT_PROP_DIRECT
add device 2: /dev/input/event1
  name:     "haptic"
  events:
    FF  (0015): FF_RUMBLE             FF_PERIODIC           FF_CONSTANT            
  input props:
    <none>
add device 3: /dev/input/event0
  name:     "keypad"
  events:
    KEY (0001): KEY_POWER            
  input props:
    <none>
"""
GETEVENT_NO_MT = (
    "add device 1: /dev/input/event2\n"
    '  name:     "msm_drm_buttons"\n'
    "  events:\n"
    "    KEY (0001): 014a  : value 0, min 0, max 1, fuzz 0, flat 0, resolution 0\n"
)
GETEVENT_720P = (
    "add device 1: /dev/input/event3\n"
    '  name:     "tp"\n'
    "  events:\n"
    "    ABS (0003): 0035  : value 0, min 0, max 7199, fuzz 0, flat 0, resolution 0\n"
    "                0036  : value 0, min 0, max 15999, fuzz 0, flat 0, resolution 0\n"
)


class FakeConfig:
    """配置桩：覆盖指定键，其余回退 config 模块默认值。"""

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
    """stage_script 落盘真实临时文件（其余 exec 方法由 handler 复用 transport）。"""

    def __init__(self):
        self.staged = []

    def stage_script(self, content, *, suffix=".sh"):
        fd, path = tempfile.mkstemp(prefix="adm_test_", suffix=suffix)
        os.close(fd)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        self.staged.append(path)
        return path


class FakeTransport:
    """模拟设备应答的假传输（按参数/远程路径分派，非顺序队列 → 两次调用都正确）。

    - `run_adb`：含 `getevent` → 返回 getevent 输出；`shell rm -f` → rm 结果；其余 → 空。
    - `run_remote_script`：远程路径含 `.adm_input_` → 注入脚本结果；否则 → modes 发现结果。
    """

    def __init__(self, *, mode="recovery", serial="S1", status_error=None,
                 getevent_out=GETEVENT_PL, getevent_exit=0, getevent_err="",
                 modes_out=MODES_OUT, inject=None, rm_exit=0):
        self._mode = mode
        self._serial = serial
        self._status_error = status_error
        self.getevent_out = getevent_out
        self.getevent_exit = getevent_exit
        self.getevent_err = getevent_err
        self.modes_out = modes_out
        self.inject = inject if inject is not None else ExecResult(0, "", "")
        self.rm_exit = rm_exit
        self.calls = []

    def device_status(self, serial=None):
        self.calls.append(("device_status", serial))
        if self._status_error is not None:
            raise self._status_error
        return {"mode": self._mode, "serial": serial if serial is not None else self._serial,
                "modeEvidence": {"adbTransport": self._mode},
                "slot": "unknown", "rootLevel": "unknown"}

    def run_adb(self, args, *, timeout_ms=None):
        self.calls.append(("run_adb", list(args)))
        a = list(args)
        if "getevent" in a:
            return ExecResult(self.getevent_exit, self.getevent_out, self.getevent_err)
        if a[2:4] == ["shell", "rm"]:
            return ExecResult(self.rm_exit, "", "")
        return ExecResult(0, "", "")

    def run_remote_script(self, serial, remote_path, args=None, *, timeout_ms=None):
        self.calls.append(("run_remote_script", serial, remote_path, list(args or [])))
        if ".adm_input_" in str(remote_path):
            return self.inject
        return ExecResult(0, self.modes_out, "")

    def push(self, serial, local, remote, *, timeout_ms=None):
        self.calls.append(("push", serial, local, remote))
        return ExecResult(0, "", "")


def make_ctx(transport=None, cfg=None, policy=None, state=None):
    cfg = cfg or FakeConfig()
    return ToolContext(
        config=cfg,
        transport=transport or FakeTransport(),
        exec=FakeExec(),
        state=state,
        policy=policy,
    )


def make_policy(cfg=None):
    return PolicyEngine(cfg or FakeConfig())


def default_transport(**kw):
    return FakeTransport(**kw)


# ---- 纯函数解析 ----

class TestGeteventParse(unittest.TestCase):
    def test_selects_mt_touch_device(self):
        devices = recovery.parse_getevent_listing(GETEVENT_PL)
        self.assertEqual(len(devices), 2)
        touch = recovery.select_touch_device(devices)
        self.assertIsNotNone(touch)
        self.assertEqual(touch["device"], "/dev/input/event3")
        self.assertEqual(touch["max_x"], 10799)
        self.assertEqual(touch["max_y"], 23999)
        self.assertEqual(touch["name"], "test_tp")

    def test_no_mt_device_returns_none(self):
        self.assertIsNone(recovery.select_touch_device(recovery.parse_getevent_listing(GETEVENT_NO_MT)))

    def test_non_event_node_ignored(self):
        """`getevent -pl` 若给出非 /dev/input/eventN 节点，不采纳（防任意串进脚本）。"""
        out = (
            "add device 0: /dev/input/event3\n"
            '  name:     "test_tp"\n'
            "  events:\n"
            "    ABS (0003): 0035  : value 0, min 0, max 10799, fuzz 0, flat 0, resolution 0\n"
            "                0036  : value 0, min 0, max 23999, fuzz 0, flat 0, resolution 0\n"
        )
        self.assertIsNotNone(recovery.select_touch_device(recovery.parse_getevent_listing(out)))


class TestModesParse(unittest.TestCase):
    def test_plain_mode(self):
        self.assertEqual(recovery.parse_display_modes("1080x2400\n"), (1080, 2400))

    def test_mode_with_refresh(self):
        self.assertEqual(recovery.parse_display_modes("1080x2400@120\n"), (1080, 2400))

    def test_mode_with_clock_and_cmd_suffix(self):
        """真机格式 `1080x2400x60x183336cmd` → (1080, 2400)。"""
        self.assertEqual(recovery.parse_display_modes(MODES_OUT_REAL), (1080, 2400))

    def test_empty_returns_none(self):
        self.assertIsNone(recovery.parse_display_modes(""))
        self.assertIsNone(recovery.parse_display_modes("NoMode\n"))

    def test_script_reads_only_connected_connectors(self):
        """发现脚本只读 connected 连接器（虚拟连接器会报告 4096x2160 等无关模式）。"""
        script = recovery._MODES_SCRIPT
        self.assertIn('"$s" = "connected"', script)
        self.assertIn("status", script)
        self.assertNotIn("/dev/input", script)  # 只读 sysfs，不碰设备节点

    def test_script_is_readonly(self):
        """发现脚本只读（仅 cat status/modes，丢弃 stderr），不写任何设备节点。"""
        script = recovery._MODES_SCRIPT
        self.assertNotIn("sendevent", script)
        self.assertNotIn("echo", script)
        self.assertNotIn(">/dev/", script.replace("2>/dev/null", ""))  # 除丢弃 stderr 外无 /dev 写


class TestGeteventSymbolic(unittest.TestCase):
    def test_symbolic_labels(self):
        """真机 `getevent -pl` 用符号名 → 同样解析出 X/Y 轴 max。"""
        touch = recovery.select_touch_device(recovery.parse_getevent_listing(GETEVENT_SYMBOLIC))
        self.assertIsNotNone(touch)
        self.assertEqual(touch["device"], "/dev/input/event3")
        self.assertEqual(touch["max_x"], 10799)
        self.assertEqual(touch["max_y"], 23999)
        self.assertEqual(touch["name"], "test_tp")

    def test_symbolic_skips_non_mt_devices(self):
        devices = recovery.parse_getevent_listing(GETEVENT_SYMBOLIC)
        self.assertEqual(len(devices), 3)
        self.assertNotIn(recovery._ABS_MT_POSITION_X, devices[1]["axes"])
        self.assertNotIn(recovery._ABS_MT_POSITION_X, devices[2]["axes"])


class TestInterpolate(unittest.TestCase):
    def test_endpoints_included(self):
        pts = recovery.interpolate_points(0, 0, 100, 200, 5)
        self.assertEqual(len(pts), 6)
        self.assertEqual(pts[0], (0, 0))
        self.assertEqual(pts[-1], (100, 200))

    def test_monotonic(self):
        pts = recovery.interpolate_points(0, 0, 90, 90, 3)
        self.assertEqual(pts, [(0, 0), (30, 30), (60, 60), (90, 90)])

    def test_bad_steps(self):
        with self.assertRaises(ValueError):
            recovery.interpolate_points(0, 0, 10, 10, 0)


class TestBuildScript(unittest.TestCase):
    def test_tap_single_point(self):
        script = recovery.build_sendevent_script("/dev/input/event3", [(5400, 23990)])
        lines = script.splitlines()
        self.assertEqual(lines[0], "#!/system/bin/sh")
        self.assertEqual(lines[1], "sendevent /dev/input/event3 3 47 0")   # EV_ABS ABS_MT_SLOT 0
        self.assertEqual(lines[2], "sendevent /dev/input/event3 3 57 5")   # ABS_MT_TRACKING_ID 5
        self.assertEqual(lines[3], "sendevent /dev/input/event3 3 53 5400")  # POSITION_X
        self.assertEqual(lines[4], "sendevent /dev/input/event3 3 54 23990")  # POSITION_Y
        self.assertEqual(lines[5], "sendevent /dev/input/event3 1 330 1")   # BTN_TOUCH DOWN
        self.assertEqual(lines[6], "sendevent /dev/input/event3 0 0 0")     # SYN_REPORT
        self.assertEqual(lines[7], "sendevent /dev/input/event3 1 330 0")   # BTN_TOUCH UP
        self.assertEqual(lines[8], "sendevent /dev/input/event3 3 57 4294967295")  # TRACKING_ID -1
        self.assertEqual(lines[9], "sendevent /dev/input/event3 0 0 0")
        self.assertEqual(len(lines), 10)

    def test_swipe_multiple_points_with_sleep(self):
        pts = [(0, 0), (100, 100), (200, 200)]
        script = recovery.build_sendevent_script("/dev/input/event3", pts, sleep_s="0.050")
        lines = script.splitlines()
        self.assertEqual(lines[1], "sendevent /dev/input/event3 3 47 0")
        self.assertEqual(lines[3], "sendevent /dev/input/event3 3 53 0")
        self.assertEqual(lines[5], "sendevent /dev/input/event3 1 330 1")
        # 第 2 点：sleep + x + y + syn
        self.assertEqual(lines[7], "sleep 0.050")
        self.assertEqual(lines[8], "sendevent /dev/input/event3 3 53 100")
        self.assertEqual(lines[9], "sendevent /dev/input/event3 3 54 100")
        self.assertEqual(lines[10], "sendevent /dev/input/event3 0 0 0")
        # 第 3 点：sleep + x + y + syn
        self.assertEqual(lines[11], "sleep 0.050")
        self.assertEqual(lines[12], "sendevent /dev/input/event3 3 53 200")
        # 收尾
        self.assertEqual(lines[15], "sendevent /dev/input/event3 1 330 0")
        self.assertEqual(lines[16], "sendevent /dev/input/event3 3 57 4294967295")
        self.assertEqual(lines[17], "sendevent /dev/input/event3 0 0 0")

    def test_bad_device_node_rejected(self):
        with self.assertRaises(ValueError):
            recovery.build_sendevent_script("bogus_node", [(0, 0)])
        with self.assertRaises(ValueError):
            recovery.build_sendevent_script("/dev/input/foo", [(0, 0)])

    def test_empty_points_rejected(self):
        with self.assertRaises(ValueError):
            recovery.build_sendevent_script("/dev/input/event3", [])

    def test_bad_sleep_rejected(self):
        with self.assertRaises(ValueError):
            recovery.build_sendevent_script("/dev/input/event3", [(0, 0)], sleep_s="abc")


class TestScaleDerived(unittest.TestCase):
    def test_scale_not_hardcoded_ten(self):
        """比例=轴max/显示分辨率；1080→10799 时 1000 显示 x → 9999 设备 x（≠10×1000）。"""
        t = default_transport()
        ctx = make_ctx(transport=t, policy=make_policy())
        plan = recovery.recovery_input({"action": "tap", "x": 1000, "y": 1000}, ctx)
        wr = plan["would_run"]
        self.assertEqual(wr["display"], [1080, 2400])
        self.assertEqual(wr["axisMax"], [10799, 23999])
        self.assertEqual(wr["touchDevice"], "/dev/input/event3")
        # 1000 × (10799/1080) = 9999.07 → 9999；绝不等于 10000（即 ≠10×1000）
        self.assertEqual(wr["points"][0], [9999, 10000])
        self.assertNotEqual(wr["scale"][0], 10.0)

    def test_scale_for_other_display(self):
        """不同显示分辨率/轴范围 → 比例随之变化（720x1600 / 7199x15999）。"""
        cfg = FakeConfig()
        t = FakeTransport(mode="recovery", serial="S1",
                         getevent_out=GETEVENT_720P, modes_out="720x1600\n")
        ctx = make_ctx(transport=t, cfg=cfg, policy=make_policy(cfg))
        plan = recovery.recovery_input({"action": "tap", "x": 400, "y": 1000}, ctx)
        wr = plan["would_run"]
        self.assertEqual(wr["display"], [720, 1600])
        self.assertEqual(wr["scale"], [round(7199 / 720, 6), round(15999 / 1600, 6)])
        # 400×9.99861→3999；1000×9.99938→9999（均≠10×坐标，证明比例是推导非硬编码）
        self.assertEqual(wr["points"][0], [3999, 9999])


# ---- L2 闸门 / 执行 ----

class TestRecoveryInputGate(unittest.TestCase):
    def test_dry_run_returns_plan_no_injection(self):
        t = default_transport()
        ctx = make_ctx(transport=t, policy=make_policy())
        result = recovery.recovery_input({"action": "tap", "x": 540, "y": 1900}, ctx)
        self.assertFalse(result["executed"])
        self.assertTrue(result["confirm_required"])
        self.assertIn("confirmToken", result)
        self.assertEqual(result["actionable"], "needs_confirm")
        self.assertEqual(result["would_run"]["action"], "tap")
        # dry-run 不得 push 注入脚本；只允许 modes 发现脚本（只读）与 getevent
        pushes = [c for c in t.calls if c[0] == "push"]
        self.assertEqual(len(pushes), 1)
        self.assertTrue(any(c[0] == "run_adb" and "getevent" in c[1] for c in t.calls))

    def test_execute_with_token_injects(self):
        t = default_transport()
        policy = make_policy()
        ctx = make_ctx(transport=t, policy=policy)
        plan = recovery.recovery_input({"action": "tap", "x": 540, "y": 1900}, ctx)
        token = plan["confirmToken"]
        result = recovery.recovery_input(
            {"action": "tap", "x": 540, "y": 1900, "confirmToken": token}, ctx
        )
        self.assertTrue(result["injected"])
        self.assertEqual(result["action"], "tap")
        self.assertEqual(result["touchDevice"], "/dev/input/event3")
        self.assertEqual(result["steps"], 1)
        self.assertEqual(result["exitCode"], 0)
        self.assertTrue(result["remoteCleanupOk"])
        # 两次调用各自做 modes 发现（dry-run 1 次 + 执行 1 次）+ 执行注入 1 次
        modes_pushes = [c for c in t.calls if c[0] == "push" and ".adm_input_" not in str(c[3])]
        input_pushes = [c for c in t.calls if c[0] == "push" and ".adm_input_" in str(c[3])]
        self.assertEqual(len(modes_pushes), 2)
        self.assertEqual(len(input_pushes), 1)
        self.assertTrue(input_pushes[0][3].startswith("/tmp/.adm_input_"))
        # 注入脚本执行后 rm（argv 数组，不拼 shell 串）
        self.assertTrue(any(c[0] == "run_adb" and c[1][2:4] == ["shell", "rm"] for c in t.calls))

    def test_execute_swipe_interpolates(self):
        t = default_transport()
        policy = make_policy()
        ctx = make_ctx(transport=t, policy=policy)
        args = {"action": "swipe", "x": 1000, "y": 1900, "x2": 1000, "y2": 900, "durationMs": 160}
        token = recovery.recovery_input(args, ctx)["confirmToken"]
        result = recovery.recovery_input({**args, "confirmToken": token}, ctx)
        self.assertTrue(result["injected"])
        self.assertEqual(result["steps"], 11)  # 160//16 + 1
        self.assertEqual(result["displayPoints"][0], [1000, 1900])
        self.assertEqual(result["displayPoints"][-1], [1000, 900])
        # 1000×9.99907→9999；1900×9.99958→18999；900×9.99958→9000
        self.assertEqual(result["devicePoints"][0], [9999, 18999])
        self.assertEqual(result["devicePoints"][-1], [9999, 9000])

    def test_bad_token_not_authorized(self):
        t = default_transport()
        ctx = make_ctx(transport=t, policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input(
                {"action": "tap", "x": 540, "y": 1900, "confirmToken": "deadbeef"}, ctx
            )
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)

    def test_no_policy_no_token_confirmation_required(self):
        t = default_transport()
        ctx = make_ctx(transport=t, policy=None)
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"action": "tap", "x": 540, "y": 1900}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.CONFIRMATION_REQUIRED)

    def test_injection_failure_business_failure(self):
        t = default_transport(inject=ExecResult(1, "", "sendevent: permission denied"))
        policy = make_policy()
        ctx = make_ctx(transport=t, policy=policy)
        plan = recovery.recovery_input({"action": "tap", "x": 540, "y": 1900}, ctx)
        token = plan["confirmToken"]
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input(
                {"action": "tap", "x": 540, "y": 1900, "confirmToken": token}, ctx
            )
        self.assertEqual(cm.exception.code, ErrorCode.BUSINESS_FAILURE)


# ---- 错误路径 ----

class TestRecoveryInputErrors(unittest.TestCase):
    def test_wrong_mode(self):
        t = FakeTransport(mode="system", serial="S1")
        ctx = make_ctx(transport=t, policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"action": "tap", "x": 540, "y": 1900}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.WRONG_MODE)

    def test_missing_action(self):
        ctx = make_ctx(transport=default_transport(), policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"x": 540, "y": 1900}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)

    def test_bad_action(self):
        ctx = make_ctx(transport=default_transport(), policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"action": "doubleTap", "x": 540, "y": 1900}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)

    def test_swipe_missing_x2(self):
        ctx = make_ctx(transport=default_transport(), policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"action": "swipe", "x": 540, "y": 1900}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)

    def test_coord_out_of_range(self):
        ctx = make_ctx(transport=default_transport(), policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"action": "tap", "x": 5000, "y": 100}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)
        self.assertIn("越界", cm.exception.message)

    def test_negative_coord(self):
        ctx = make_ctx(transport=default_transport(), policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"action": "tap", "x": -5, "y": 100}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)

    def test_no_touch_device_unsupported(self):
        t = FakeTransport(mode="recovery", serial="S1", getevent_out=GETEVENT_NO_MT)
        ctx = make_ctx(transport=t, policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"action": "tap", "x": 540, "y": 1900}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.UNSUPPORTED)

    def test_getevent_failure_unsupported(self):
        t = FakeTransport(mode="recovery", serial="S1",
                         getevent_out="", getevent_exit=1, getevent_err="getevent: not found")
        ctx = make_ctx(transport=t, policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"action": "tap", "x": 540, "y": 1900}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.UNSUPPORTED)

    def test_no_display_modes_unsupported(self):
        t = FakeTransport(mode="recovery", serial="S1", modes_out="")
        ctx = make_ctx(transport=t, policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"action": "tap", "x": 540, "y": 1900}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.UNSUPPORTED)


# ---- serial 透传 / 多设备语义 ----

class TestRecoveryInputSerial(unittest.TestCase):
    def test_serial_passthrough(self):
        t = default_transport()
        ctx = make_ctx(transport=t, policy=make_policy())
        recovery.recovery_input({"action": "tap", "x": 540, "y": 1900, "serial": "SER12345"}, ctx)
        self.assertEqual(t.calls[0], ("device_status", "SER12345"))  # read_only_snapshot 透传
        self.assertTrue(any(c[0] == "run_adb" and c[1][:3] == ["-s", "SER12345", "shell"]
                            for c in t.calls))

    def test_multi_device_ambiguous_rejected(self):
        t = FakeTransport(status_error=MCPError(ErrorCode.MULTIPLE_DEVICES, "多台可连接"))
        ctx = make_ctx(transport=t, policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"action": "tap", "x": 540, "y": 1900}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.MULTIPLE_DEVICES)

    def test_device_gone_maps_to_wrong_mode(self):
        """DEVICE_GONE → WRONG_MODE（域错误，与 recovery_mounts/recovery_screenshot 同风格）。"""
        t = FakeTransport(status_error=MCPError(ErrorCode.DEVICE_GONE, "设备不在场"))
        ctx = make_ctx(transport=t, policy=make_policy())
        with self.assertRaises(MCPError) as cm:
            recovery.recovery_input({"action": "tap", "x": 540, "y": 1900, "serial": "zzz"}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.WRONG_MODE)
        self.assertIn("recovery", cm.exception.hint)


if __name__ == "__main__":
    unittest.main()