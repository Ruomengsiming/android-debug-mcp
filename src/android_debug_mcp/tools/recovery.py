"""recovery 域输入注入（§2.8 `recovery_input`）。

第三方 recovery 精简了 `input`/`screencap`（toolbox 裁剪），但触摸控制器节点在 root 下可写：
`/dev/input/event*` + `/system/bin/sendevent` 可注入多点触摸事件，从而驱动 recovery UI
（菜单点击 / 上下滚动）。

`recovery_input`（**L2** 设备写，闸三）：dry-run 先行返回 `confirm_required` + `confirmToken`
+ `would_run`，带令牌才执行；与 `probe_push` 的 L1 闸门同构（L2 语义按 §1.3.1/§8 闸三）。

**坐标标定全部动态发现**（不硬编码机型/设备名/比例）：
- 触摸设备节点与 `ABS_MT_POSITION_X/Y` 轴 max 来自 `getevent -pl`（只读）；
- 显示分辨率来自 `/sys/class/drm/*/modes`（只读）；
- 比例 = 轴 max / 显示分辨率，再换算显示坐标 → 设备坐标。

注入序列用 `linux/input-event-codes.h` 常量：`EV_ABS` ABS_MT_SLOT/ABS_MT_TRACKING_ID/
ABS_MT_POSITION_X/Y、`EV_KEY` BTN_TOUCH DOWN/UP、`EV_SYN` SYN_REPORT。tap 单点；
swipe 多插值点（步数由 `durationMs` 推得）。脚本 stage→push→run→清理，参数数组，
**绝不内联拼 shell 串**（§14.1 硬红线）。
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from ._common import (
    ANNOT_WRITE,
    SERIAL_ARG,
    arg_int,
    arg_str,
    policy_engine,
    remote_tmp_path,
    require_mode_readonly,
    run_shell,
    stage_push_run,
)

# ---- linux/input-event-codes.h 常量（内核 ABI，非项目事实） ----
_EV_SYN = 0x00
_EV_KEY = 0x01
_EV_ABS = 0x03
_SYN_REPORT = 0x00
_ABS_MT_SLOT = 0x2F
_ABS_MT_TRACKING_ID = 0x39
_ABS_MT_POSITION_X = 0x35
_ABS_MT_POSITION_Y = 0x36
_BTN_TOUCH = 0x14A
# ABS_MT_TRACKING_ID 取 -1（无符号 0xFFFFFFFF）表示本次触摸结束。
_TRACKING_ID_STOP = 0xFFFFFFFF
_TRACKING_ID = 0x05

_ACTIONS = ("tap", "swipe")

# 只读显示分辨率发现（recovery 无 `input`/`wm`）。只取 **connected** 连接器的 modes，
# 避免未连接/虚拟连接器（如 card0-Virtual-1 报告 4096x2160）污染分辨率。
_MODES_SCRIPT = """#!/system/bin/sh
for c in /sys/class/drm/card*-*/; do
  st="$c/status"
  [ -r "$st" ] || continue
  s=$(cat "$st" 2>/dev/null)
  [ "$s" = "connected" ] || continue
  m="$c/modes"
  [ -r "$m" ] || continue
  cat "$m"
done
"""

_DEVICE_NODE_RE = re.compile(r"^/dev/input/event\d+$")
_MODE_RE = re.compile(r"(\d+)x(\d+)")
# `getevent -pl`：`add device N: /dev/input/eventK`
_ADD_DEVICE_RE = re.compile(r"add device\s+\d+:\s*(\S+)")
_NAME_RE = re.compile(r'name:\s*"(.*?)"')
# 轴行可带**符号名**（`ABS_MT_POSITION_X : value 0, min 0, max 10799, ...`）或**数字码**
# （`0035  : value 0, min 0, max 10799, ...`）——不同 getevent/toybox 版本两者皆有。
_ABS_LABEL_TO_CODE = {
    "ABS_MT_POSITION_X": _ABS_MT_POSITION_X,
    "ABS_MT_POSITION_Y": _ABS_MT_POSITION_Y,
}
_ABS_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*|00[0-9a-f]{2})\s*:\s*value\s*(-?\d+)\s*,\s*min\s*(-?\d+)\s*,\s*max\s*(-?\d+)"
)


# ---- 纯函数（可单测） ----

def parse_getevent_listing(stdout: str) -> List[Dict[str, Any]]:
    """解析 `getevent -pl` 输出为设备列表（节点/名称/abs 轴 code→max）。

    设备节点取自 `add device` 行；abs 轴行的标签**可为符号名或数字码**（见 `_ABS_RE`），
    统一映射为 code 后只保留 max>0 的轴。
    """
    devices: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for line in (stdout or "").splitlines():
        m = _ADD_DEVICE_RE.search(line)
        if m:
            cur = {"device": m.group(1), "name": "", "axes": {}}
            devices.append(cur)
            continue
        if cur is None:
            continue
        m = _NAME_RE.search(line)
        if m:
            cur["name"] = m.group(1)
            continue
        m = _ABS_RE.search(line)
        if m:
            label = m.group(1)
            code: Optional[int] = _ABS_LABEL_TO_CODE.get(label)
            if code is None:
                try:
                    code = int(label, 16)
                except ValueError:
                    continue
            max_value = int(m.group(4))
            if max_value > 0:
                cur["axes"][code] = max_value
    return devices


def select_touch_device(devices: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """选出第一个**合法节点**且同时具备 ABS_MT_POSITION_X/Y 的设备。

    节点必须匹配 `/dev/input/eventN`（不接受任意字符串落到脚本里）；
    名称不参与筛选（不同设备命名各异，不作判据）。
    """
    for device in devices:
        node = str(device.get("device") or "")
        axes = device.get("axes") or {}
        if not _DEVICE_NODE_RE.match(node):
            continue
        max_x = int(axes.get(_ABS_MT_POSITION_X, 0))
        max_y = int(axes.get(_ABS_MT_POSITION_Y, 0))
        if max_x <= 0 or max_y <= 0:
            continue
        return {
            "device": node,
            "name": str(device.get("name") or ""),
            "max_x": max_x,
            "max_y": max_y,
        }
    return None


def parse_display_modes(stdout: str) -> Optional[Tuple[int, int]]:
    """从 `/sys/class/drm/*/modes` 输出解析首个 `WxH`（如 `1080x2400`/`1080x2400@120`）。"""
    for line in (stdout or "").splitlines():
        m = _MODE_RE.search(line)
        if m:
            width, height = int(m.group(1)), int(m.group(2))
            if width > 0 and height > 0:
                return width, height
    return None


def interpolate_points(
    x0: int, y0: int, x1: int, y1: int, steps: int
) -> List[Tuple[int, int]]:
    """起点→终点的 `steps+1` 个整数插值点（含端点；整数取整，末点精确落在终点）。"""
    if steps < 1:
        raise ValueError(f"steps 非法: {steps}")
    points: List[Tuple[int, int]] = []
    for i in range(steps):
        points.append((x0 + (x1 - x0) * i // steps, y0 + (y1 - y0) * i // steps))
    points.append((x1, y1))
    return points


def build_sendevent_script(
    device: str,
    points: List[Tuple[int, int]],
    sleep_s: Optional[str] = None,
    tracking_id: int = _TRACKING_ID,
) -> str:
    """生成多点触摸注入脚本（sendevent 序列）。

    - 首点前 `ABS_MT_SLOT 0` + `ABS_MT_TRACKING_ID`，首点后 `BTN_TOUCH 1` + SYN；
    - 中间点逐点更新 X/Y + SYN（`sleep_s` 非 None 时点间插入 `sleep` 近似 `durationMs`）；
    - 收尾 `BTN_TOUCH 0` + `ABS_MT_TRACKING_ID -1` + SYN。
    - `device` 必须是 `/dev/input/eventN`（否则 ValueError，绝不把未知串写进脚本）。
    """
    if not _DEVICE_NODE_RE.match(device):
        raise ValueError(f"非法输入设备节点: {device}")
    if not points:
        raise ValueError("注入点不能为空")
    for px, py in points:
        if not (0 <= int(px) <= 0x7FFFFFFF and 0 <= int(py) <= 0x7FFFFFFF):
            raise ValueError(f"注入点越界: {(px, py)}")
    if sleep_s is not None and not re.fullmatch(r"\d+\.\d+", str(sleep_s)):
        raise ValueError(f"非法 sleep 值: {sleep_s}")
    lines: List[str] = [
        "#!/system/bin/sh",
        f"sendevent {device} {_EV_ABS} {_ABS_MT_SLOT} 0",
        f"sendevent {device} {_EV_ABS} {_ABS_MT_TRACKING_ID} {tracking_id}",
    ]
    px, py = points[0]
    lines += [
        f"sendevent {device} {_EV_ABS} {_ABS_MT_POSITION_X} {int(px)}",
        f"sendevent {device} {_EV_ABS} {_ABS_MT_POSITION_Y} {int(py)}",
        f"sendevent {device} {_EV_KEY} {_BTN_TOUCH} 1",
        f"sendevent {device} {_EV_SYN} {_SYN_REPORT} 0",
    ]
    for px, py in points[1:]:
        if sleep_s is not None:
            lines.append(f"sleep {sleep_s}")
        lines += [
            f"sendevent {device} {_EV_ABS} {_ABS_MT_POSITION_X} {int(px)}",
            f"sendevent {device} {_EV_ABS} {_ABS_MT_POSITION_Y} {int(py)}",
            f"sendevent {device} {_EV_SYN} {_SYN_REPORT} 0",
        ]
    lines += [
        f"sendevent {device} {_EV_KEY} {_BTN_TOUCH} 0",
        f"sendevent {device} {_EV_ABS} {_ABS_MT_TRACKING_ID} {_TRACKING_ID_STOP}",
        f"sendevent {device} {_EV_SYN} {_SYN_REPORT} 0",
    ]
    return "\n".join(lines) + "\n"


def _swipe_steps(cfg: Any, duration_ms: int) -> int:
    """swipe 插值步数：`duration_ms / step_ms`，钳制 `[2, max_steps]`（阈值一律经策略）。"""
    step_ms = max(1, int(cfg.get_policy("recovery.input.step_ms")))
    max_steps = max(2, int(cfg.get_policy("recovery.input.max_steps")))
    steps = max(2, duration_ms // step_ms + 1)
    return min(steps, max_steps)


# ---- 设备侧只读发现 ----

def discover_display(ctx: Any, serial: str, base: Optional[Dict[str, Any]] = None) -> Optional[Tuple[int, int]]:
    """只读发现当前显示分辨率（`/sys/class/drm/*/modes`）；不可用 → None。

    `base` 为状态快照，供 stage_push_run 域感知落盘（recovery→/tmp）。
    """
    res = stage_push_run(ctx, serial, _MODES_SCRIPT, timeout_ms=None, base=base)
    return parse_display_modes(res.stdout)


def discover_touch(ctx: Any, serial: str) -> Dict[str, Any]:
    """只读枚举触摸设备（`getevent -pl`）+ 轴 max；失败 → UNSUPPORTED。"""
    res = run_shell(ctx, serial, "getevent", "-pl", timeout_ms=None)
    devices = parse_getevent_listing(res.stdout or "")
    if not devices and res.exit_code != 0:
        raise MCPError(
            ErrorCode.UNSUPPORTED,
            "无法枚举触摸设备（getevent 不可用或无输出）",
            hint="确认 recovery 侧 `getevent` 存在；触摸注入依赖它读轴范围（只读）",
            evidence={
                "exitCode": res.exit_code,
                "stderr": res.stderr[-256:],
                "stdout": (res.stdout or "")[-256:],
            },
            level="L0",
            actionable="blocker",
        )
    touch = select_touch_device(devices)
    if touch is None:
        raise MCPError(
            ErrorCode.UNSUPPORTED,
            "未找到带 ABS_MT_POSITION_X/Y 的触摸设备",
            hint="设备无触摸屏，或 getevent -pl 未报出 MT 轴；触摸注入不适用",
            evidence={"devices": [{"device": d["device"], "axes": sorted(d["axes"])} for d in devices]},
            level="L0",
            actionable="blocker",
        )
    return touch


# ---- 工具实现 ----

def recovery_input(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """L2：recovery 域触摸注入（tap / swipe），坐标为**显示坐标**（内部动态换算）。"""
    action = arg_str(params, "action", required=True, choices=list(_ACTIONS))
    x = arg_int(params, "x", required=True, min=0)
    y = arg_int(params, "y", required=True, min=0)
    x2 = arg_int(params, "x2", default=None, min=0)
    y2 = arg_int(params, "y2", default=None, min=0)
    duration_ms = arg_int(params, "durationMs", default=None, min=0)
    confirm_token = arg_str(params, "confirmToken")
    serial_arg = arg_str(params, "serial")

    if action == "swipe" and (x2 is None or y2 is None):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            "swipe 需终点 x2/y2",
            hint="swipe 必给 x2/y2（显示坐标）；tap 不需要",
            evidence={"action": action, "x2": x2, "y2": y2},
            level="L2",
            actionable="blocker",
        )

    # 闸一：域门控（mode=recovery）；serial 缺省按 resolve_serial（多台未指定 → MULTIPLE_DEVICES）。
    try:
        base = require_mode_readonly(ctx, ("recovery",), "recovery_input", serial_arg)
    except MCPError as exc:
        if exc.code == ErrorCode.DEVICE_GONE:
            # 与 recovery_mounts/recovery_screenshot 同风格：设备不在 adb 域 → WRONG_MODE（域错误）。
            raise MCPError(
                ErrorCode.WRONG_MODE,
                "设备不在 adb 域（可能处于 fastboot/edl 或未连接），无法注入触摸",
                hint="确认设备 adb 可见且处于 recovery；system 域请用 adb shell input 或其它注入通道；fastboot/edl 域不支持本工具",
                evidence={"tool": "recovery_input", "transportError": exc.code.value, "detail": exc.message},
                level="L0",
                actionable="retryable",
            ) from exc
        raise
    serial = base["serial"]
    mode = base.get("mode")

    # 动态标定：显示分辨率 + 触摸轴范围（只读）。
    display = discover_display(ctx, serial, base)
    if display is None:
        raise MCPError(
            ErrorCode.UNSUPPORTED,
            "无法发现显示分辨率（/sys/class/drm/*/modes 无 WxH）",
            hint="recovery 无 `wm`/`input`；显示分辨率从 DRM connector 只读发现",
            evidence={"tool": "recovery_input", "serial": serial},
            level="L0",
            actionable="blocker",
        )
    display_w, display_h = display
    touch = discover_touch(ctx, serial)

    def _in_bounds(value: Optional[int], label: str, limit: int) -> None:
        if value is None:
            return
        if value >= limit:
            raise MCPError(
                ErrorCode.INVALID_ARG,
                f"{label} 坐标越界: {value}（显示分辨率 {display_w}x{display_h}）",
                hint="坐标须在显示分辨率内（左上角 0,0；含 0，不含宽/高）",
                evidence={"label": label, "given": value, "display": [display_w, display_h]},
                level="L0",
                actionable="blocker",
            )

    _in_bounds(x, "起点 x", display_w)
    _in_bounds(y, "起点 y", display_h)
    _in_bounds(x2, "终点 x", display_w)
    _in_bounds(y2, "终点 y", display_h)

    scale_x = touch["max_x"] / display_w
    scale_y = touch["max_y"] / display_h

    def _to_device(cx: int, cy: int) -> Tuple[int, int]:
        dx = int(round(cx * scale_x))
        dy = int(round(cy * scale_y))
        return (max(0, min(dx, touch["max_x"])), max(0, min(dy, touch["max_y"])))

    if action == "tap":
        steps = 1
        display_points: List[Tuple[int, int]] = [(x, y)]
    else:
        steps = _swipe_steps(ctx.config, duration_ms if duration_ms is not None else _default_duration(ctx))
        display_points = interpolate_points(x, y, x2, y2, steps)
    device_points = [_to_device(cx, cy) for cx, cy in display_points]

    sleep_s: Optional[str] = None
    if action == "swipe" and steps > 1:
        duration_used = duration_ms if duration_ms is not None else _default_duration(ctx)
        sleep_s = f"{max(duration_used / steps / 1000.0, 0.001):.3f}"

    plan = {
        "tool": "recovery_input",
        "action": action,
        "touchDevice": touch["device"],
        "display": [display_w, display_h],
        "axisMax": [touch["max_x"], touch["max_y"]],
        "scale": [round(scale_x, 6), round(scale_y, 6)],
        "points": [list(p) for p in device_points],
        "steps": steps,
        "durationMs": duration_ms if duration_ms is not None else _default_duration(ctx),
        "state": {"serial": serial, "mode": mode},
    }

    # 闸三：L2 分级审批（dry-run 回显 + 一次性确认令牌；与 probe_push 的 L1 闸门同构）。
    policy = policy_engine(ctx)
    if policy is not None:
        decision = policy.enforce(
            "L2", tool="recovery_input", plan=plan,
            dry_run=confirm_token is None, confirm_token=confirm_token,
        )
        if decision.get("action") == "plan":
            return decision["payload"]
    elif confirm_token is None:
        raise MCPError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "recovery_input 需显式确认（无策略引擎，未提供确认令牌）",
            hint="先 dry-run 看计划，再显式确认；不得静默注入触摸",
            evidence={"tool": "recovery_input", "would_run": plan},
            level="L2",
            actionable="needs_confirm",
        )

    script = build_sendevent_script(touch["device"], device_points, sleep_s)
    remote = remote_tmp_path(base, ".adm_input_" + uuid.uuid4().hex[:8] + ".sh")
    cleanup_ok = False
    try:
        res = stage_push_run(ctx, serial, script, timeout_ms=None, remote=remote, base=base)
    finally:
        cleanup_ok = _rm_remote_best_effort(ctx, serial, remote)
    return {
        "injected": True,
        "action": action,
        "touchDevice": touch["device"],
        "display": [display_w, display_h],
        "scale": [round(scale_x, 6), round(scale_y, 6)],
        "displayPoints": [list(p) for p in display_points],
        "devicePoints": [list(p) for p in device_points],
        "steps": steps,
        "exitCode": res.exit_code,
        "remoteCleanupOk": cleanup_ok,
    }


def _default_duration(ctx: Any) -> int:
    return int(ctx.config.get_policy("recovery.input.default_duration_ms"))


def _rm_remote_best_effort(ctx: Any, serial: str, remote_path: str) -> bool:
    """尽力删除设备侧临时注入脚本（argv 数组，绝不拼 shell 串）；失败只记录。"""
    try:
        res = run_shell(ctx, serial, "rm", "-f", remote_path, timeout_ms=None)
        return res.exit_code == 0
    except Exception:
        return False


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="recovery_input",
            description=(
                "recovery 域触摸注入（tap/swipe）：`getevent -pl` 动态发现触摸设备与轴范围、"
                "`/sys/class/drm/*/modes` 动态发现显示分辨率，换算显示坐标 → sendevent 序列注入"
                "（recovery 无 `input` 二进制）。L2 写设备 → 默认 dry-run + 确认令牌。"
            ),
            input_schema={
                "type": "object",
                "required": ["action", "x", "y"],
                "properties": {
                    "action": {"type": "string", "enum": list(_ACTIONS)},
                    "x": {"type": "integer", "description": "起点 X（显示坐标）"},
                    "y": {"type": "integer", "description": "起点 Y（显示坐标）"},
                    "x2": {"type": "integer", "description": "终点 X（swipe 必填，显示坐标）"},
                    "y2": {"type": "integer", "description": "终点 Y（swipe 必填，显示坐标）"},
                    "durationMs": {
                        "type": "integer",
                        "description": "swipe 时长；缺省 recovery.input.default_duration_ms",
                    },
                    "confirmToken": {"type": "string", "description": "L2 确认令牌（先 dry-run 获取）"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=recovery_input,
        )
    )