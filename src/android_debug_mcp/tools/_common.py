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
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..errors import ErrorCode, MCPError

# MCP 注解（§1.4 风险判定反向从严）。
# L0 只读：readOnlyHint=true / destructiveHint=false / idempotentHint=true。
ANNOT_READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}
# L1–L4 写：readOnlyHint=false / destructiveHint=true / idempotentHint=false。
ANNOT_WRITE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False}

# 设备类工具的 `serial` 参数定义（多设备支持，§2 设计）：缺省按 resolve_serial。
SERIAL_ARG = {"type": "string", "description": "目标设备序列号；缺省按 resolve_serial"}

# 设备侧可写临时根目录（域感知，§2.6）：recovery 态 tmpfs `/tmp` 恒存在；
# **system 态 Android 无标准 `/tmp`**（实测 MIX4：`adb push` 到 `/tmp/*` 落不了盘 → exit 127），
# 必须用 `/data/local/tmp`（shell 可写、Android 标准位置）。
# 选择依据：传输层 modeEvidence.adbTransport（"recovery" → /tmp；"device" → /data/local/tmp）。
_RECOVERY_TMP = "/tmp"
_SYSTEM_TMP = "/data/local/tmp"


def remote_tmp_dir(base: Optional[Dict[str, Any]]) -> str:
    """按域选设备侧可写临时根目录。base 可为 state 快照或 transport 轻量快照。

    判不出/未知/离线 → 保守取 /data/local/tmp（system 域最常见；recovery 探针路径由
    调用方显式传 base 覆盖）。绝不用 `/tmp` 作为未知态的默认——那是本 bug 的源头。
    """
    adb_t = (base or {}).get("modeEvidence", {}).get("adbTransport")
    if adb_t == "recovery":
        return _RECOVERY_TMP
    return _SYSTEM_TMP


def remote_tmp_path(base: Optional[Dict[str, Any]], name: str) -> str:
    """域感知的设备侧临时文件路径：`<root>/<name>`。"""
    return remote_tmp_dir(base) + "/" + str(name).lstrip("/")


def remote_failure(
    what: str, remote: str, res: Any, *, hint: Optional[str] = None
) -> MCPError:
    """脚本推送/执行失败统一错误（§1.4）。exit 127/126 类（文件不存在/不可执行）
    是环境/路径问题而非瞬态 → TOOL_MISSING + actionable=blocker，避免 AI 无效重试。"""
    exit_code = getattr(res, "exit_code", None)
    evidence = {
        "remote": remote,
        "exitCode": exit_code,
        "stderr": (getattr(res, "stderr", "") or "")[:256],
    }
    # exit 127/126 = 设备端辅助脚本缺失或不可执行（不是业务失败、不是设备掉线）。
    if exit_code in (126, 127):
        return MCPError(
            ErrorCode.TOOL_MISSING,
            f"缺设备端辅助脚本: {what}（exit {exit_code}，{remote} 不存在或不可执行）",
            hint=(
                f"先 probe_push / 确认落盘前置：system 态脚本放 {_SYSTEM_TMP}（recovery 用 {_RECOVERY_TMP}）；"
                "reboot 后 /tmp 清空需重推"
            ),
            evidence=evidence,
            level="L0",
            actionable="blocker",
        )
    if hint is None:
        hint = (
            f"设备侧 {what} 失败；system 态脚本应放 {_SYSTEM_TMP}（recovery 用 {_RECOVERY_TMP}），"
            "确认 adb push/exec 通道正常"
        )
    return MCPError(
        ErrorCode.BUSINESS_FAILURE,
        f"{what} 失败（exit {exit_code}）",
        hint=hint,
        evidence=evidence,
        level="L0",
        actionable="blocker",
    )


def state_mgr(ctx: Any) -> Any:
    return getattr(ctx, "state", None)


def policy_engine(ctx: Any) -> Any:
    return getattr(ctx, "policy", None)


def fastboot_serials(ctx: Any) -> List[str]:
    """best-effort 列出 fastboot 域在场序列号（`fastboot devices`）；任何失败 → []（探测绝不抛）。

    仅供 adb 侧解析失败（DEVICE_GONE）时区分「设备在 fastboot 态」与「设备真不在场」，
    复用 fastboot._fastboot_list_devices 解析（失败即报错的枚举助手，此处吞掉只作探测）。
    """
    try:
        from .fastboot import _fastboot_list_devices

        fb = host_tool(ctx, "fastboot_path")
        return [d["serial"] for d in _fastboot_list_devices(ctx, fb)]
    except Exception:
        return []


def fastboot_domain_error(ctx: Any, exc: MCPError, serial: Optional[str]) -> MCPError:
    """adb 侧解析 DEVICE_GONE 但目标仅在 fastboot 快照 → WRONG_MODE（域错误），否则原样返回。

    fastboot 态设备 adb 不枚举（§5.2 交叉验证），报 DEVICE_GONE 会误导排查；
    正确语义是「设备当前在 fastboot 态」→ 用 fastboot_* 工具（WRONG_MODE，不再伪装成设备掉了）。
    """
    if exc.code is not ErrorCode.DEVICE_GONE:
        return exc
    serials = fastboot_serials(ctx)
    target = str(serial).strip() if serial else ""
    hit = (target in serials) if target else bool(serials)
    if not hit:
        return exc
    subject = f"指定的序列号 {target}" if target else "目标设备"
    return MCPError(
        ErrorCode.WRONG_MODE,
        f"{subject} 当前在 fastboot 态（adb 不可见），adb 侧工具不可用",
        hint="用 fastboot_* 工具操作（fastboot_devices / fastboot_getvar / fastboot_flash / "
             "fastboot_reboot / fastboot_set_active）；如需 adb 侧工具，先 fastboot_reboot "
             "target=system 切回系统域",
        evidence={"mode": "fastboot", "serial": target or None, "fastbootSeen": list(serials),
                  "cause": exc.code.value},
        level="L0",
        actionable="retryable",
    )


def read_only_snapshot(ctx: Any, serial: Optional[str] = None) -> Dict[str, Any]:
    """只读状态快照：复用 transport.device_status（adb devices -l），不触发设备侧探针。

    只提供 serial / mode / modeEvidence 等传输层可确定字段；不保证完整 StateSnapshot，
    以避免 recovery 下 /data 写探针触碰真机（§5.5 写探针只在 /data 真挂载时执行）。
    `serial` 透传目标序列号（缺省按 resolve_serial 解析；多台未指定 → MULTIPLE_DEVICES）。
    目标仅在 fastboot 快照时 → WRONG_MODE（域错误，见 fastboot_domain_error），不报 DEVICE_GONE。
    """
    try:
        return ctx.transport.device_status(serial)
    except MCPError as exc:
        mapped = fastboot_domain_error(ctx, exc, serial)
        if mapped is exc:
            raise
        raise mapped from exc


def fastboot_snapshot(ctx: Any, serial: Optional[str] = None) -> Dict[str, Any]:
    """fastboot 域状态快照（§5.2 交叉验证）：以 `fastboot devices` 枚举为准。

    adb `devices -l` 在 fastboot 态**不枚举**该设备（fastboot 是独立 USB 协议），
    因此 fastboot 工具族绝不能走 read_only_snapshot（否则永远「不在可连接状态」）。
    返回 {serial, mode: "fastboot", modeEvidence.fastbootSerial}；与 transport 轻量快照同构，
    便于策略闸（L1/L3 要求 snapshot 非空）直接消费。
    `serial` 透传目标序列号（缺省按 resolve 规则：显式 > device.expected_serial > 唯一一台；
    多台未指定 → MULTIPLE_DEVICES；无 fastboot 设备/指定不在场 → DEVICE_GONE）。
    """
    from .fastboot import _fastboot_list_devices

    fb = host_tool(ctx, "fastboot_path")
    listed = _fastboot_list_devices(ctx, fb)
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
    目标仅在 fastboot 快照时 → WRONG_MODE（域错误，见 fastboot_domain_error），不报 DEVICE_GONE。
    """
    state = state_mgr(ctx)
    try:
        if state is not None:
            return state.snapshot(serial, refresh=refresh, for_write=for_write)
        return ctx.transport.device_status(serial)
    except MCPError as exc:
        mapped = fastboot_domain_error(ctx, exc, serial)
        if mapped is exc:
            raise
        raise mapped from exc


def run_shell(ctx: Any, serial: str, *argv: Any, timeout_ms: Optional[int] = None) -> Any:
    """设备侧简单命令（参数数组，shell=False）。

    仅用于无管道/重定向/元字符的只读命令（getprop、cat 单文件等）。
    任何含管道/重定向/循环的命令一律走 stage_push_run（脚本落盘执行）。
    """
    return ctx.transport.run_adb(
        ["-s", serial, "shell", *[str(a) for a in argv]], timeout_ms=timeout_ms
    )


def run_script_checked(
    ctx: Any,
    serial: str,
    remote: str,
    args: Optional[Sequence[Any]] = None,
    *,
    timeout_ms: Optional[int] = None,
    what: str = "设备侧脚本",
) -> Any:
    """执行已落盘脚本并校验退出码：非 0 → 报错。

    退出码不校验是本库最危险的一类静默失败：脚本不存在（exit 127）时 stdout 为空，
    上层把它当成「设备确实没数据」，返回 ok:true + 空/全 null——比直接报错更误导。
    """
    res = ctx.transport.run_remote_script(serial, remote, args, timeout_ms=timeout_ms)
    if res.exit_code != 0:
        raise remote_failure(what, remote, res)
    return res


def stage_push_run(
    ctx: Any,
    serial: str,
    script_content: str,
    args: Optional[Sequence[Any]] = None,
    *,
    timeout_ms: Optional[int] = None,
    remote: Optional[str] = None,
    base: Optional[Dict[str, Any]] = None,
) -> Any:
    """stage → push → run → cleanup。设备侧唯一复杂命令通道（脚本落盘执行，绝不内联）。

    `base` 传入状态快照后，缺省 remote 走域感知目录（§remote_tmp_dir）。
    push 与 run 的退出码均校验（失败即抛错，绝不静默空返回）。
    """
    execmod = ctx.exec
    t = ctx.transport
    local = execmod.stage_script(script_content)
    if remote is None:
        remote = remote_tmp_path(base, ".adm_tool_" + uuid.uuid4().hex[:8] + ".sh")
    try:
        pres = t.push(serial, local, remote, timeout_ms=timeout_ms)
        if pres.exit_code != 0:
            raise remote_failure("设备侧脚本推送", remote, pres)
        return run_script_checked(ctx, serial, remote, args, timeout_ms=timeout_ms)
    finally:
        try:
            os.unlink(local)
        except OSError:
            pass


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


def size_remote(base: Optional[Dict[str, Any]]) -> str:
    """size.sh 的落盘路径（域感知；供「等文件落定」轮询）。"""
    return remote_tmp_path(base, ".adm_size.sh")


def push_script(ctx: Any, serial: str, content: str, remote: str, *, timeout_ms: Optional[int] = None) -> None:
    """推送固定内容的设备侧脚本（内容受信，不含用户输入）。

    推送失败（目录不存在/不可写，如 system 态误用 `/tmp`）→ 报错；绝不静默，
    否则后续 run 会以 exit 127 崩或被当成空结果。
    """
    execmod = ctx.exec
    local = execmod.stage_script(content)
    try:
        pres = ctx.transport.push(serial, local, remote, timeout_ms=timeout_ms)
        if pres.exit_code != 0:
            raise remote_failure("设备侧脚本推送", remote, pres)
    finally:
        try:
            os.unlink(local)
        except OSError:
            pass


def file_info(ctx: Any, serial: str, path: str, *, base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """设备端文件存在性与字节数（供「等文件落定」轮询）。"""
    size_sh = size_remote(base)
    push_script(ctx, serial, _SIZE_SCRIPT, size_sh)
    res = run_script_checked(ctx, serial, size_sh, [path], timeout_ms=None, what="设备侧 size.sh")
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
    base: Optional[Dict[str, Any]] = None,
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
        info = file_info(ctx, serial, path, base=base)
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


def command_output(res: Any) -> str:
    """取命令有效输出：优先 stdout，空则回落 stderr。

    fastboot（AOSP fastboot.exe，MIX4 实机）把 getvar 结果写在 **stderr**
    （`current-slot: b` 出现在 stderr，stdout 恒空），`fastboot devices` 却在
    stdout——同一命令族不同流向。只读 stdout 会让 getvar 恒空值（静默假结果），
    故统一「stdout 非空用之，否则回落 stderr」，绝不因流向返回空。
    """
    out = (getattr(res, "stdout", None) or "").strip()
    if out:
        return out
    return (getattr(res, "stderr", None) or "").strip()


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


# ---- 重启后状态确认（device_reboot / fastboot_reboot 共享轮询助手，功能①）----

# 目标 → 期望出现的 mode（bootloader 在 fastboot 域、recovery/system 在 adb 域、edl 在 9008）。
_REBOOT_EXPECTED_MODE = {
    "recovery": "recovery",
    "system": "system",
    "bootloader": "fastboot",
    "fastboot": "fastboot",
    "edl": "edl",
}


def reboot_wait_timeout_ms(ctx: Any) -> int:
    """「重启后等目标态出现」总超时默认值（transport.reboot_wait_timeout_ms）。"""
    return int(ctx.config.get_policy("transport.reboot_wait_timeout_ms"))


def _observe_reboot_mode(ctx: Any, serial: str, target: str) -> Optional[str]:
    """观察当前实际 mode（相对目标判据）；观察不到 → None（不是「不在目标态」）。

    复用既有观察通道，绝不发明新的 adb/fastboot 解析：
    - adb 侧（recovery/system）：transport.device_inventory() 的 devices 每项 {serial, mode}；
    - fastboot 侧（bootloader/fastboot）：fastboot._fastboot_list_devices；
    - edl 侧（edl）：edl._get_session().enumerate_fn 枚举 9008（未枚举到 → 如实 None）。
    观察异常（设备重启瞬断/命令失败）一律吞掉返回 None——等待期间设备会断开重连，
    这不是错误，绝不让轮询抛错（否则「等目标态」会炸成错误而非如实未确认）。
    """
    expected = _REBOOT_EXPECTED_MODE.get(str(target))
    if expected is None:
        return None
    try:
        if expected == "fastboot":
            from .fastboot import _fastboot_list_devices

            fb = host_tool(ctx, "fastboot_path")
            listed = _fastboot_list_devices(ctx, fb)
            return "fastboot" if any(d.get("serial") == serial for d in listed) else None
        if expected == "edl":
            from .edl import _get_session

            session = _get_session(ctx)
            devices = session.enumerate_fn(config=session.config)
            return "edl" if devices else None
        inv = ctx.transport.device_inventory()
        for entry in inv.get("devices") or []:
            if entry.get("serial") == serial:
                return entry.get("mode") or "unknown"
        return None
    except Exception:
        return None


def _wait_for_mode(
    ctx: Any, serial: str, target: str, timeout_ms: int
) -> Tuple[bool, str, int]:
    """重启后轮询等待目标态出现（device_reboot / fastboot_reboot 共享）。

    返回 ``(confirmed, last_mode, elapsed_ms)``。**绝不抛错**：超时 → confirmed=False，
    由调用方如实组结构化结果（不冒充成功）。轮询间隔取 ``transport.poll_interval_ms``
    （默认 2000=2s）；以 ``time.monotonic()`` 计时。``mode`` 为最后观察到的实际态
    （未观察到任何态则如实 ``"unknown"``，不编造）。
    """
    expected = _REBOOT_EXPECTED_MODE.get(str(target))
    if expected is None:
        return False, "unknown", 0
    interval_s = float(max(int(ctx.config.get_policy("transport.poll_interval_ms")), 1)) / 1000.0
    t0 = time.monotonic()
    deadline = t0 + max(0, int(timeout_ms)) / 1000.0
    last_mode: Optional[str] = None
    while True:
        obs = _observe_reboot_mode(ctx, serial, target)
        if obs is not None:
            last_mode = obs
        if obs == expected:
            return True, expected, int((time.monotonic() - t0) * 1000)
        if time.monotonic() >= deadline:
            return False, last_mode or "unknown", int((time.monotonic() - t0) * 1000)
        time.sleep(interval_s)
