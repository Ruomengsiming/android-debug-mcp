"""tools 共享小工具（§13 tools/ 只负责组合，不重复实现重连/超时/拒绝/错误）。

提供：
- 只读状态快照（transport.device_status，仅 adb devices -l；不触发设备侧探针写探针）。
- 完整状态快照（state.snapshot，写工具闸一用）。
- 设备侧脚本落盘执行（stage→push→run；绝不内联拼 shell 字符串）。
- 主机侧工具解析（adb/fastboot）与参数校验。
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence

from ..errors import ErrorCode, MCPError

# MCP 注解（§1.4 风险判定反向从严）。
# L0 只读：readOnlyHint=true / destructiveHint=false / idempotentHint=true。
ANNOT_READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}
# L1–L4 写：readOnlyHint=false / destructiveHint=true / idempotentHint=false。
ANNOT_WRITE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False}

# 设备类工具的 `serial` 参数定义（多设备支持，§2 设计）：缺省按 resolve_serial。
SERIAL_ARG = {"type": "string", "description": "目标设备序列号；缺省按 resolve_serial"}


def state_mgr(ctx: Any) -> Any:
    return getattr(ctx, "state", None)


def policy_engine(ctx: Any) -> Any:
    return getattr(ctx, "policy", None)


def read_only_snapshot(ctx: Any, serial: Optional[str] = None) -> Dict[str, Any]:
    """只读状态快照：复用 transport.device_status（adb devices -l），不触发设备侧探针。

    只提供 serial / mode / modeEvidence 等传输层可确定字段；不保证完整 StateSnapshot，
    以避免 recovery 下 /data 写探针触碰真机（§5.5 写探针只在 /data 真挂载时执行）。
    `serial` 透传目标序列号（缺省按 resolve_serial 解析；多台未指定 → MULTIPLE_DEVICES）。
    """
    return ctx.transport.device_status(serial)


def fastboot_snapshot(ctx: Any, serial: Optional[str] = None) -> Dict[str, Any]:
    """fastboot 域状态快照（§5.2 交叉验证）：以 `fastboot devices` 枚举为准。

    adb `devices -l` 在 fastboot 态**不枚举**该设备（fastboot 是独立 USB 协议），
    因此 fastboot 工具族绝不能走 read_only_snapshot（否则永远「不在可连接状态」）。
    返回 {serial, mode: "fastboot", modeEvidence.fastbootSerial}；与 transport 轻量快照同构，
    便于策略闸（L1/L3 要求 snapshot 非空）直接消费。
    `serial` 透传目标序列号（缺省按 resolve 规则：显式 > device.expected_serial > 唯一一台；
    多台未指定 → MULTIPLE_DEVICES；无 fastboot 设备/指定不在场 → DEVICE_GONE）。
    """
    fb = host_tool(ctx, "fastboot_path")
    res = ctx.exec.run_host([fb, "devices"], timeout_ms=15000)
    listed: List[Dict[str, str]] = []
    for line in (res.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            listed.append({"serial": parts[0], "state": parts[1]})
    target = str(serial).strip() if serial else str(ctx.config.get_policy("device.expected_serial") or "").strip()
    if target:
        chosen = next((d for d in listed if d["serial"] == target), None)
        if chosen is None:
            raise MCPError(
                ErrorCode.DEVICE_GONE,
                f"指定的序列号 {target} 不在 fastboot 设备列表",
                hint="先 fastboot_devices 查看；确认设备已进 fastboot/bootloader 态",
                evidence={"serial": target, "seen": [d["serial"] for d in listed]},
                level="L0",
                actionable="retryable",
            )
    else:
        if len(listed) == 1:
            chosen = listed[0]
        elif not listed:
            raise MCPError(
                ErrorCode.DEVICE_GONE,
                "fastboot 设备不可达（fastboot devices 无设备）",
                hint="确认设备已进 fastboot 态且 USB 正常；先 fastboot_devices 查看",
                evidence={"seen": []},
                level="L0",
                actionable="retryable",
            )
        else:
            raise MCPError(
                ErrorCode.MULTIPLE_DEVICES,
                f"检测到 {len(listed)} 台 fastboot 设备，无法确定目标（未指定 serial，device.expected_serial 也为空）",
                hint="先 fastboot_devices 查看，再指定 serial 参数，或设置 device.expected_serial",
                evidence={"serials": [d["serial"] for d in listed]},
                level="L0",
                actionable="blocker",
            )
    return {
        "mode": "fastboot",
        "serial": chosen["serial"],
        "modeEvidence": {
            "adbTransport": None,
            "idUid": None,
            "debuggable": None,
            "recoveryBin": None,
            "fastbootSerial": chosen["serial"],
            "edlUsb": None,
        },
        "slot": "unknown",
        "slotTrusted": False,
        "rootLevel": "unknown",
        "data": {"mounted": None, "writable": None, "decrypted": None, "localTmpReady": None},
        "network": {"ifaces": [], "defaultRoutes": [], "wifiIface": None, "cellIface": None},
        "props": {},
        "probedAt": int(time.time() * 1000),
        "staleAfterMs": int(ctx.config.get_policy("state.probe.refresh_stale_ms")),
    }


def full_snapshot(
    ctx: Any, *, refresh: bool = False, for_write: bool = False, serial: Optional[str] = None
) -> Dict[str, Any]:
    """完整状态快照（§5.1，含探针）。写工具闸一用；判不出就拒（§9）。

    `serial` 透传目标序列号（缺省按 resolve_serial 解析；多台未指定 → MULTIPLE_DEVICES）。
    """
    state = state_mgr(ctx)
    if state is not None:
        return state.snapshot(serial, refresh=refresh, for_write=for_write)
    return ctx.transport.device_status(serial)


def run_shell(ctx: Any, serial: str, *argv: Any, timeout_ms: Optional[int] = None) -> Any:
    """设备侧简单命令（参数数组，shell=False）。

    仅用于无管道/重定向/元字符的只读命令（getprop、cat 单文件等）。
    任何含管道/重定向/循环的命令一律走 stage_push_run（脚本落盘执行）。
    """
    return ctx.transport.run_adb(
        ["-s", serial, "shell", *[str(a) for a in argv]], timeout_ms=timeout_ms
    )


def stage_push_run(
    ctx: Any,
    serial: str,
    script_content: str,
    args: Optional[Sequence[Any]] = None,
    *,
    timeout_ms: Optional[int] = None,
    remote: Optional[str] = None,
) -> Any:
    """stage → push → run → cleanup。设备侧唯一复杂命令通道（脚本落盘执行，绝不内联）。"""
    execmod = ctx.exec
    t = ctx.transport
    local = execmod.stage_script(script_content)
    if remote is None:
        remote = "/tmp/.adm_tool_" + uuid.uuid4().hex[:8] + ".sh"
    try:
        t.push(serial, local, remote, timeout_ms=timeout_ms)
        return t.run_remote_script(serial, remote, args, timeout_ms=timeout_ms)
    finally:
        try:
            os.unlink(local)
        except OSError:
            pass


_SIZE_REMOTE = "/tmp/.adm_size.sh"
_SIZE_SCRIPT = """#!/system/bin/sh
# size.sh <path>
if [ -f "$1" ]; then
  echo "exists=1"
  echo "bytes=$(wc -c < "$1" 2>/dev/null | tr -d ' ')"
else
  echo "exists=0"
  echo "bytes=0"
fi
"""


def push_script(ctx: Any, serial: str, content: str, remote: str, *, timeout_ms: Optional[int] = None) -> None:
    """推送固定内容的设备侧脚本（内容受信，不含用户输入）。"""
    execmod = ctx.exec
    local = execmod.stage_script(content)
    try:
        ctx.transport.push(serial, local, remote, timeout_ms=timeout_ms)
    finally:
        try:
            os.unlink(local)
        except OSError:
            pass


def file_info(ctx: Any, serial: str, path: str) -> Dict[str, Any]:
    """设备端文件存在性与字节数（供「等文件落定」轮询）。"""
    push_script(ctx, serial, _SIZE_SCRIPT, _SIZE_REMOTE)
    res = ctx.transport.run_remote_script(serial, _SIZE_REMOTE, [path], timeout_ms=None)
    out: Dict[str, Any] = {"exists": False, "bytes": 0}
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.startswith("exists="):
            out["exists"] = line[len("exists="):] == "1"
        elif line.startswith("bytes="):
            try:
                out["bytes"] = int(line[len("bytes="):])
            except ValueError:
                pass
    return out


def wait_file_stable(
    ctx: Any,
    serial: str,
    path: str,
    *,
    timeout_ms: Optional[int] = None,
    poll_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """轮询设备端文件直到存在且大小连续两轮不变（取证/录屏等落定判据）。"""
    if timeout_ms is None:
        timeout_ms = int(ctx.config.get_policy("transport.poll_max_wait_ms"))
    if poll_ms is None:
        poll_ms = int(ctx.config.get_policy("transport.poll_interval_ms"))
    deadline = time.monotonic() + timeout_ms / 1000.0
    last = -1
    stable = 0
    info = {"exists": False, "bytes": 0}
    while True:
        info = file_info(ctx, serial, path)
        if info["exists"] and info["bytes"] == last:
            stable += 1
            if stable >= 1:
                return info
        else:
            stable = 0
            last = info["bytes"]
        if time.monotonic() >= deadline:
            return info
        time.sleep(poll_ms / 1000.0)


def require_mode_readonly(ctx: Any, allowed: Sequence[str], tool: str, serial: Optional[str] = None) -> Dict[str, Any]:
    """只读模式校验（不触发设备侧探针写探针）：read_only_snapshot 判 mode，不符 → WRONG_MODE。

    供域门控只读工具用：避免在错误域触发 /data 写探针（§5.5 影子写入）。
    """
    base = read_only_snapshot(ctx, serial)
    modes = tuple(str(m) for m in allowed)
    if base.get("mode") not in modes:
        raise MCPError(
            ErrorCode.WRONG_MODE,
            f"工具 {tool} 需域 ∈ {{{', '.join(modes)}}}，当前 mode={base.get('mode')}",
            hint="按提示切换域（如 fastboot_reboot target=recovery/system）后重发",
            evidence={"tool": tool, "mode": base.get("mode"), "allowed": list(modes)},
            level="L0",
            actionable="retryable",
        )
    return base


def host_tool(ctx: Any, policy_key: str) -> str:
    """解析主机工具路径（adb/fastboot）；找不到 → TOOL_MISSING + 可审计证据。"""
    name = str(ctx.config.get_policy(policy_key))
    found = ctx.exec.find_command(name)
    if not found:
        raise MCPError(
            ErrorCode.TOOL_MISSING,
            f"主机上找不到 {name}",
            hint=f"把 {name} 所在目录加入 PATH 或设置配置项 {policy_key}",
            evidence={
                "searched": ctx.exec.searched_paths(),
                "configured": name,
                "pathext": os.environ.get("PATHEXT", ""),
            },
            level="L0",
            actionable="retryable",
        )
    return found


def arg_bool(params: Dict[str, Any], key: str, default: bool) -> bool:
    value = params.get(key, default)
    if not isinstance(value, bool):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"{key} 必须为 boolean",
            hint=f"传 true/false；缺省 {default}",
            evidence={"given": value},
            level="L0",
            actionable="blocker",
        )
    return value


def arg_str(params: Dict[str, Any], key: str, *, default: Any = None, required: bool = False,
            choices: Optional[Sequence[str]] = None) -> Any:
    value = params.get(key, default)
    if value is None:
        if required:
            raise MCPError(
                ErrorCode.INVALID_ARG,
                f"缺少必填参数 {key}",
                hint=f"{key} 必填",
                level="L0",
                actionable="blocker",
            )
        return default
    if not isinstance(value, str):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"{key} 必须为 string",
            hint=f"传字符串",
            evidence={"given": value},
            level="L0",
            actionable="blocker",
        )
    if choices is not None and value not in choices:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"{key} 取值非法: {value}",
            hint=f"允许值: {', '.join(str(c) for c in choices)}",
            evidence={"given": value, "choices": list(choices)},
            level="L0",
            actionable="blocker",
        )
    return value


def arg_int(params: Dict[str, Any], key: str, *, default: Any = None, required: bool = False,
            min: Optional[int] = None, max: Optional[int] = None) -> Any:
    value = params.get(key, default)
    if value is None:
        if required:
            raise MCPError(
                ErrorCode.INVALID_ARG,
                f"缺少必填参数 {key}",
                hint=f"{key} 必填",
                level="L0",
                actionable="blocker",
            )
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"{key} 必须为 integer",
            hint="传整数",
            evidence={"given": value},
            level="L0",
            actionable="blocker",
        )
    if min is not None and value < min:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"{key} 过小: {value} < {min}",
            hint=f"范围 [{min}, {max if max is not None else '∞'}]",
            evidence={"given": value},
            level="L0",
            actionable="blocker",
        )
    if max is not None and value > max:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"{key} 过大: {value} > {max}",
            hint=f"范围 [{min if min is not None else '-∞'}, {max}]",
            evidence={"given": value},
            level="L0",
            actionable="blocker",
        )
    return value


def arg_list(params: Dict[str, Any], key: str, *, default: Any = None) -> Any:
    value = params.get(key, default)
    if value is None:
        return default
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"{key} 必须为 string[]",
            hint="传字符串数组",
            evidence={"given": value},
            level="L0",
            actionable="blocker",
        )
    return value
