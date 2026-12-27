"""device 工具族（§2.1）：device_status / device_list / device_props / device_partitions / device_mounts / device_serial_check / device_reboot / device_adb_server_restart。

全部 L0 只读（device_mounts / recovery_mounts / device_status / device_list / device_props /
device_partitions / device_serial_check）；readOnlyHint=true。只读探测（getprop / /proc / mountinfo），
不触发 /data 写探针。device_reboot 为 L2 写操作（显式 target + 确认令牌，可选等待目标态）。
device_adb_server_restart 为 L2 写操作（kill-server 全局副作用 + 确认令牌），用于 adb server 半死自愈。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from ._common import (
    ANNOT_READ,
    ANNOT_WRITE,
    SERIAL_ARG,
    _wait_for_mode,
    arg_bool,
    arg_int,
    arg_str,
    command_output,
    fastboot_domain_error,
    fastboot_serials,
    fastboot_snapshot,
    policy_engine,
    read_only_snapshot,
    reboot_wait_timeout_ms,
    run_shell,
    host_tool,
    state_mgr,
)

_BLOCK_DEVICE_PREFIXES = ("mmcblk", "sda", "sdb", "sdc", "sdd", "nvme", "vda", "loop", "zram")
_SLOT_VALUES = ("_a", "_b")
_FASTBOOT_PARTITIONS = ("boot", "recovery", "system", "vendor", "dtbo", "userdata", "cache", "persist")
_DEVICE_REBOOT_TARGETS = ("recovery", "system", "bootloader")
_RECOVERY_KNOWN_PARTITIONS = ("data", "cache", "system", "vendor", "boot", "recovery", "persist")


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="device_status",
            description="返回设备状态快照（§5.1），供所有工具与客户端使用；写操作闸一以此为准。",
            input_schema={
                "type": "object",
                "properties": {
                    "refresh": {"type": "boolean", "description": "true=强制重跑越过缓存"},
                    "detail": {"type": "boolean", "description": "true=返回完整 StateSnapshot（含 mounts/partitions/ifaces/routes 枚举明细）；默认 false=精简视图"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=device_status,
        )
    )
    registry.register(
        Tool(
            name="device_list",
            description="`adb devices -l` 枚举全部设备（含 offline/unauthorized 状态），"
                        "并合并仅存在于 fastboot devices 的设备（domain=fastboot，mode=fastboot）；"
                        "connectableCount/targetSerial/ambiguous 仍只按 adb 侧计算（fastboot 设备不参与目标解析）；"
                        "fastbootCount 为合并进来的 fastboot-only 设备数。",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=device_list,
        )
    )
    registry.register(
        Tool(
            name="device_props",
            description="读 getprop（过滤）。不依赖 su；recovery 也读得到 ro.*。",
            input_schema={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "正则过滤 key；缺省全部"},
                    "keys": {"type": "array", "items": {"type": "string"}, "description": "精确 key 列表，与 pattern 互斥"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=device_props,
        )
    )
    registry.register(
        Tool(
            name="device_partitions",
            description="枚举分区表。优先 /proc/partitions + getprop ro.boot.slot_suffix；fastboot 域用 fastboot getvar partition-type。",
            input_schema={
                "type": "object",
                "properties": {
                    "refresh": {"type": "boolean", "description": "true=强制重跑越过缓存"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=device_partitions,
        )
    )
    registry.register(
        Tool(
            name="device_mounts",
            description="解析 /proc/self/mountinfo，给出挂载表与 is_mount_point 查询。",
            input_schema={
                "type": "object",
                "properties": {
                    "point": {"type": "string", "description": "只返回该挂载点"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=device_mounts,
        )
    )
    registry.register(
        Tool(
            name="device_serial_check",
            description="校验设备 serial 与配置期望一致（device.expected_serial）。",
            input_schema={
                "type": "object",
                "properties": {
                    "expected": {"type": "string", "description": "缺省取配置 device.expected_serial"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=device_serial_check,
        )
    )
    registry.register(
        Tool(
            name="device_reboot",
            description="显式目标 reboot（adb reboot <target>）：从 system 或 recovery 出发，"
                        "target=recovery / system / bootloader（fastboot）。"
                        "禁止裸 reboot（R2）；L2 确认令牌，默认 dry-run；"
                        "wait=true（默认）下发成功后等目标态出现并确认（confirmed/mode/elapsedMs）。",
            input_schema={
                "type": "object",
                "required": ["target"],
                "properties": {
                    "target": {"type": "string", "enum": list(_DEVICE_REBOOT_TARGETS),
                               "description": "recovery / system / bootloader（fastboot）"},
                    "wait": {"type": "boolean",
                             "description": "默认 true：reboot 下发成功后等目标态出现并确认；"
                                            "false=立即返回 {target, waitFor}（不加等待字段）"},
                    "timeoutMs": {"type": "integer",
                                  "description": "等目标态出现的总超时；默认 transport.reboot_wait_timeout_ms（120000）"},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=device_reboot,
        )
    )
    registry.register(
        Tool(
            name="device_adb_server_restart",
            description="重启主机侧 adb server（kill-server → start-server）并重新枚举设备。"
                        "用于「Windows 设备管理器仍显示设备、但 adb devices 列不出」的 adb server 半死场景。"
                        "全局副作用：kill-server 会断开所有 adb 客户端（其它终端 / IDE / scrcpy）→ "
                        "L2 确认令牌，默认 dry-run。",
            input_schema={
                "type": "object",
                "properties": {
                    "confirmToken": {"type": "string", "description": "L2 确认令牌（先 dry-run 获取）"},
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=device_adb_server_restart,
        )
    )
    registry.register(
        Tool(
            name="recovery_mounts",
            description="recovery 域挂载查询：解析 /proc/self/mountinfo，给出挂载表与常见分区 "
                        "known 视图（/data 是否解密挂载，决定能否 push/pull 到 /data）。L0 只读。",
            input_schema={
                "type": "object",
                "properties": {"serial": SERIAL_ARG},
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=recovery_mounts,
        )
    )


def device_list(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """`adb devices -l` 全量枚举 + 目标选择信息（多设备歧义时如实标 ambiguous）。

    展示层合并仅存在于 `fastboot devices` 的设备（`domain=fastboot`，`mode=fastboot`）：
    fastboot 态设备 adb 看不见（独立 USB 协议），但用户需要在一个列表里看到全部设备。
    **目标解析契约不变**：`connectableCount` / `targetSerial` / `ambiguous` 仍只按 adb 侧
    可连接设备计算——fastboot 设备不参与 resolve_serial（adb 侧工具无法操作它们），
    `fastbootCount` 单独报告合并进来的 fastboot-only 设备数。
    fastboot 枚举为 best-effort：失败静默跳过（本工具绝不因枚举失败而报错）。
    """
    inv = ctx.transport.device_inventory()
    entries = list(inv.get("devices") or [])
    adb_serials = {e.get("serial") for e in entries}
    for e in entries:
        e["domain"] = "adb"
    added: List[str] = []
    for serial in fastboot_serials(ctx):
        if serial in adb_serials:
            continue
        added.append(serial)
        entries.append({"serial": serial, "state": "fastboot", "mode": "fastboot", "domain": "fastboot"})
    inv["devices"] = entries
    inv["fastbootCount"] = len(added)
    return inv


def device_status(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    refresh = arg_bool(params, "refresh", False)
    detail = arg_bool(params, "detail", False)
    serial = arg_str(params, "serial")
    # detail=true → 完整状态快照（含探针 + 枚举明细）。
    # 探针为只读（T9：不再做真实写入探活），故 L0 只读工具可安全触发。
    # refresh=false 且 detail=false → 传输层轻量快照，精简后只回关键状态（不给 null 占位噪声）。
    if refresh or detail:
        state = state_mgr(ctx)
        if state is not None:
            try:
                return state.snapshot(serial, refresh=refresh, detail=detail)
            except MCPError as exc:
                # 快照路径同 read_only_snapshot：仅在 fastboot 快照的设备 → WRONG_MODE（域错误）。
                mapped = fastboot_domain_error(ctx, exc, serial)
                if mapped is exc:
                    raise
                raise mapped from exc
    return _compact_status(read_only_snapshot(ctx, serial))


def _compact_status(base: Dict[str, Any]) -> Dict[str, Any]:
    """默认轻量快照的精简视图：只留客户端关心的关键状态，去掉 null 占位噪声。

    判据字段（mode/serial/modeEvidence）保持可达；data/network 等为「尚未探针」的占位，
    客户端要判据请 refresh=true。
    """
    return {
        "mode": base.get("mode"),
        "serial": base.get("serial"),
        "slot": base.get("slot"),
        "modeEvidence": {"adbTransport": (base.get("modeEvidence") or {}).get("adbTransport")},
        "probedAt": base.get("probedAt"),
        "staleAfterMs": base.get("staleAfterMs"),
    }


def device_props(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    pattern = params.get("pattern")
    keys = params.get("keys")
    if pattern is not None and keys is not None:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            "pattern 与 keys 互斥",
            hint="只传其一；缺省返回全部 getprop",
            evidence={"pattern": pattern, "keys": keys},
            level="L0",
            actionable="blocker",
        )
    if pattern is not None and not isinstance(pattern, str):
        raise MCPError(
            ErrorCode.INVALID_ARG, "pattern 必须为 string", hint="传正则字符串", level="L0", actionable="blocker"
        )
    if keys is not None:
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise MCPError(
                ErrorCode.INVALID_ARG, "keys 必须为 string[]", hint="传字符串数组", level="L0", actionable="blocker"
            )
    serial = arg_str(params, "serial")
    base = read_only_snapshot(ctx, serial)
    serial = base["serial"]
    res = run_shell(ctx, serial, "getprop")
    props = _parse_getprop(res.stdout)
    if pattern is not None:
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            raise MCPError(
                ErrorCode.INVALID_ARG,
                f"pattern 非法正则: {exc}",
                hint="检查正则",
                evidence={"pattern": pattern},
                level="L0",
                actionable="blocker",
            ) from exc
        props = {k: v for k, v in props.items() if rx.search(k)}
    elif keys is not None:
        props = {k: props[k] for k in keys if k in props}
    return {"props": props}


def device_partitions(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    refresh = arg_bool(params, "refresh", False)
    serial = arg_str(params, "serial")
    try:
        base = read_only_snapshot(ctx, serial)
    except MCPError as exc:
        # adb 侧拿不到（含「仅在 fastboot 快照」的 WRONG_MODE 域错误）→ fastboot 域枚举分区。
        if exc.code in (ErrorCode.DEVICE_GONE, ErrorCode.WRONG_MODE):
            return _fastboot_partitions(ctx, serial)
        raise
    serial = base["serial"]
    res = run_shell(ctx, serial, "cat", "/proc/partitions")
    if res.exit_code != 0:
        # MIX4 实机：shell 被 SELinux 拒读 /proc/partitions（Permission denied）——
        # 这是 Android 常见限制，不是「无分区」，必须给针对性指引而非通用可读性提示。
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"读取 /proc/partitions 失败（exit={res.exit_code}）",
            hint="SELinux 常禁 shell 读 /proc/partitions；可用 su 域（rootLevel=magisk）或 device_mounts 替代，fastboot 域用 getvar partition-type",
            evidence={"exitCode": res.exit_code, "stderr": res.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    slot_res = run_shell(ctx, serial, "getprop", "ro.boot.slot_suffix")
    slot = slot_res.stdout.strip()
    if slot not in _SLOT_VALUES:
        slot = "unknown"
    partitions = _parse_partitions(res.stdout, slot)
    return {"partitions": partitions}


def device_mounts(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    point = params.get("point")
    if point is not None and not isinstance(point, str):
        raise MCPError(
            ErrorCode.INVALID_ARG, "point 必须为 string", hint="传挂载点路径", level="L0", actionable="blocker"
        )
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    res = run_shell(ctx, serial, "cat", "/proc/self/mountinfo")
    _require_ok("device_mounts", "/proc/self/mountinfo", res)
    mounts = _parse_mountinfo(res.stdout)
    if point:
        target = point.rstrip("/")
        mounts = [m for m in mounts if m["target"].rstrip("/") == target]
    return {"mounts": mounts}


def device_serial_check(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    expected = params.get("expected")
    if expected is None:
        expected = ctx.config.get_policy("device.expected_serial")
    if not isinstance(expected, str):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            "expected 必须为 string",
            hint="传序列号或空串（空=不校验）",
            evidence={"given": expected},
            level="L0",
            actionable="blocker",
        )
    serial_arg = arg_str(params, "serial")
    base = read_only_snapshot(ctx, serial_arg)
    serial = base.get("serial")
    if not serial or serial == "unknown":
        raise MCPError(
            ErrorCode.STATE_UNKNOWN,
            "serial 读不到",
            hint="检查 adb devices -l 是否给出序列号",
            evidence={"serial": serial},
            level="L0",
            actionable="retryable",
        )
    match = True if not expected else serial == expected
    return {"serial": serial, "expected": expected, "match": match}


def device_reboot(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """显式目标 reboot（`adb reboot <target>`），源为任一 adb 可连接态（system / recovery）。

    target 白名单 recovery / system / bootloader（fastboot）。裸 reboot 由闸二 R2 拒；
    显式 target → 默认 L2 确认令牌 + dry-run（`device.reboot_require_confirm=false` 可降为 L1 免令牌）。
    wait=true（默认）：reboot 下发成功后轮询直到目标态出现并确认，返回
    {target, waitFor, confirmed, mode, elapsedMs}；超时 → confirmed:false（绝不抛错）。
    wait=false：立即返回 {target, waitFor}（不加等待字段）。
    """
    target = arg_str(params, "target", required=True, choices=list(_DEVICE_REBOOT_TARGETS))
    confirm_token = arg_str(params, "confirmToken")
    wait = arg_bool(params, "wait", True)
    timeout_ms = arg_int(params, "timeoutMs", default=None, min=1)
    if timeout_ms is None:
        timeout_ms = reboot_wait_timeout_ms(ctx)
    policy = policy_engine(ctx)
    # R2：裸/非法 target 拒（target 已 choices 限定；此处与 fastboot_reboot 共用 R2 语义）。
    if policy is not None:
        policy.check_reboot_target(target)
    # 整机重启默认仍需二次确认（可逆但能打断刷写/刷成 bootloop）；
    # device.reboot_require_confirm=false → 降为 L1（保留前置快照，不再要令牌）。
    require_confirm = bool(ctx.config.get_policy("device.reboot_require_confirm"))
    level = "L2" if require_confirm else "L1"

    # 目标经 adb 可连接状态解析（system 态；recovery 态 adb 也可见，可 reboot 出域）。
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    plan = {"tool": "device_reboot", "target": target, "wait": wait, "timeoutMs": timeout_ms,
            "state": {"serial": serial, "mode": base.get("mode")}}
    if policy is not None:
        decision = policy.enforce(
            level,
            tool="device_reboot",
            plan=plan,
            dry_run=(confirm_token is None) if require_confirm else False,
            confirm_token=confirm_token,
            snapshot=base,
            backup_done=True,
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    argv = ["-s", serial, "reboot"]
    if target != "system":
        argv.append(target)
    res = ctx.transport.run_adb(argv, timeout_ms=15000)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"adb reboot {target} 失败: {(res.stdout or '').strip() or (res.stderr or '').strip()}",
            hint="检查 adb 可见性与目标；reboot 后设备会断开重连",
            evidence={"exitCode": res.exit_code, "stdout": (res.stdout or "")[:256], "stderr": (res.stderr or "")[:256]},
            level=level,
            actionable="retryable",
        )
    wait_for = {"recovery": "recovery", "system": "system", "bootloader": "fastboot"}[target]
    if not wait:
        return {"target": target, "waitFor": wait_for}
    confirmed, last_mode, elapsed_ms = _wait_for_mode(ctx, serial, target, timeout_ms)
    return {
        "target": target,
        "waitFor": wait_for,
        "confirmed": confirmed,
        "mode": last_mode,
        "elapsedMs": elapsed_ms,
    }


def device_adb_server_restart(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """重启主机侧 adb server（kill-server → start-server）并重新枚举设备。

    用于「Windows 设备管理器仍显示设备、但 adb devices 列不出」的 adb server 半死场景：
    设备管理器看到的是 USB 枚举层的设备节点，adb devices 走的是 adb server（5037）的
    transport 表——两者是两层。设备在位而 adb 列不出 = adb server 半死。
    全局副作用：kill-server 会断开**所有** adb 客户端（其它终端 / IDE / scrcpy）→
    L2 确认令牌 + 默认 dry-run（无 confirmToken 时只回显计划、零执行）。
    """
    confirm_token = arg_str(params, "confirmToken")
    policy = policy_engine(ctx)
    plan = {"tool": "device_adb_server_restart", "ops": ["kill-server", "start-server"]}
    if policy is not None:
        decision = policy.enforce(
            "L2",
            tool="device_adb_server_restart",
            plan=plan,
            dry_run=confirm_token is None,
            confirm_token=confirm_token,
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    def _view(res: Any) -> Dict[str, Any]:
        return {
            "exitCode": res.exit_code,
            "stdout": (res.stdout or "")[:512],
            "stderr": (res.stderr or "")[:512],
        }

    res = ctx.transport.restart_adb_server()
    kill, start = res["kill"], res["start"]
    if kill.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"adb kill-server 失败（exit={kill.exit_code}）",
            hint="确认 adb 可执行且无其它进程占用 5037；可重试",
            evidence={"kill": _view(kill)},
            level="L2",
            actionable="retryable",
        )
    if start.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"adb start-server 失败（exit={start.exit_code}）",
            hint="确认 5037 端口未被占用；必要时手动 adb start-server",
            evidence={"kill": _view(kill), "start": _view(start)},
            level="L2",
            actionable="retryable",
        )
    inventory = ctx.transport.device_inventory()
    return {"restarted": True, "kill": _view(kill), "start": _view(start), **inventory}


def recovery_mounts(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """recovery 域挂载查询（L0 只读）：读 /proc/self/mountinfo，给出挂载表与常见分区 known 视图。

    ``data.decrypted`` 是**派生判定，不是独立探针**：/data 在 mountinfo 中挂在真文件系统
    （data.mounted=true）即视为可用/已解密——这是从挂载表推出的结论，不是单独探测
    /data 的加密状态；未挂载即 mounted:false + decrypted:false（如实，绝不编造）。
    """
    try:
        base = read_only_snapshot(ctx, arg_str(params, "serial"))
    except MCPError as exc:
        if exc.code == ErrorCode.DEVICE_GONE:
            raise MCPError(
                ErrorCode.WRONG_MODE,
                "设备不在 adb 域（可能处于 fastboot/edl 或未连接），无法读 recovery 挂载表",
                hint="确认设备 adb 可见且处于 recovery；fastboot/edl 域不支持本工具",
                evidence={"tool": "recovery_mounts", "transportError": exc.code.value, "detail": exc.message},
                level="L0",
                actionable="retryable",
            ) from exc
        raise
    mode = base.get("mode")
    if mode != "recovery":
        raise MCPError(
            ErrorCode.WRONG_MODE,
            f"recovery_mounts 需域 ∈ {{recovery}}，当前 mode={mode}",
            hint="system 域请用 device_mounts（同样读 /proc/self/mountinfo）；recovery 域才用本工具",
            evidence={"tool": "recovery_mounts", "mode": mode, "allowed": ["recovery"]},
            level="L0",
            actionable="retryable",
        )
    serial = base["serial"]
    res = run_shell(ctx, serial, "cat", "/proc/self/mountinfo")
    _require_ok("recovery_mounts", "/proc/self/mountinfo", res)
    mounts = _parse_mountinfo(res.stdout)
    by_target: Dict[str, Dict[str, Any]] = {}
    for m in mounts:
        by_target.setdefault(m["target"].rstrip("/"), m)
    known: Dict[str, Dict[str, Any]] = {}
    for name in _RECOVERY_KNOWN_PARTITIONS:
        entry = by_target.get("/" + name)
        if entry is not None:
            known[name] = {"mounted": True, "fstype": entry["fstype"]}
        else:
            known[name] = {"mounted": False, "fstype": None}
    data_entry = by_target.get("/data") or {}
    data_view = {
        "mounted": bool(data_entry),
        "fstype": data_entry.get("fstype"),
        "source": data_entry.get("source"),
        "opts": data_entry.get("opts"),
        "decrypted": bool(data_entry),
    }
    return {"data": data_view, "mounts": mounts, "known": known}


# ---- 解析器 ----

def _require_ok(what: str, path: str, res: Any) -> None:
    """设备侧只读命令失败 → 报错（不静默返回空）。空结果不等于「无数据」，失败即抛。"""
    if getattr(res, "exit_code", 0) != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"{what} 读取失败: {path}（exit {getattr(res, 'exit_code', '?')}）",
            hint="检查设备可读性与 shell 权限；失败不是空数据",
            evidence={"path": path, "exitCode": getattr(res, "exit_code", None),
                      "stderr": (getattr(res, "stderr", "") or "")[:256]},
            level="L0",
            actionable="blocker",
        )


def _parse_getprop(text: str) -> Dict[str, str]:
    props: Dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("[") and "]:" in line:
            key, _, rest = line.partition("]:")
            key = key[1:]
            value = rest.strip()
            if value.startswith("["):
                value = value[1:]
            if value.endswith("]"):
                value = value[:-1]
            props[key] = value
    return props


def _parse_partitions(text: str, slot: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            blocks = int(parts[2])
        except ValueError:
            continue
        name = parts[3]
        if not any(name.startswith(p) for p in _BLOCK_DEVICE_PREFIXES):
            continue
        out.append({"name": name, "size": blocks * 1024, "slot": slot, "type": "block"})
    return out


def _parse_mountinfo(text: str) -> List[Dict[str, Any]]:
    mounts: List[Dict[str, Any]] = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 6 or "-" not in parts:
            continue
        sep = parts.index("-")
        if sep + 2 >= len(parts):
            continue
        target = parts[4]
        opts = parts[5]
        fstype = parts[sep + 1]
        source = parts[sep + 2] if sep + 2 < len(parts) else ""
        mounts.append(
            {"source": source, "target": target, "fstype": fstype, "opts": opts, "isMountPoint": True}
        )
    return mounts


def _fastboot_partitions(ctx: Any, serial: Optional[str] = None) -> Dict[str, Any]:
    """fastboot 域（adb 不可见）：用 fastboot getvar partition-type 枚举白名单分区。

    目标经 fastboot_snapshot 解析（多台未指定 → MULTIPLE_DEVICES，绝不硬选）并一律 `-s` 透传。
    """
    base = fastboot_snapshot(ctx, serial)
    target = base["serial"]
    fb = host_tool(ctx, "fastboot_path")
    execmod = ctx.exec
    out: List[Dict[str, Any]] = []
    for name in _FASTBOOT_PARTITIONS:
        res = execmod.run_host([fb, "-s", target, "getvar", f"partition-type:{name}"], timeout_ms=15000)
        value = command_output(res).strip()
        if value and not value.lower().startswith(("error", "warning", "not found")):
            out.append({"name": name, "size": 0, "slot": "unknown", "type": value})
    return {"partitions": out}
