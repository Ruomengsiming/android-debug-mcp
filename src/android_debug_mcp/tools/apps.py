"""apps 工具族（§2.5）：apps_install / apps_uninstall / apps_pm / apps_am / apps_permissions。

- install/uninstall：写操作 → 闸三（L2，确认令牌），系统域。
- apps_pm：**仅白名单子命令**（list packages / list packages -3 / path / dump / get-app-links /
  query-activities）；非白名单（含 pm clear 未经确认）→ REDLINE。
- apps_am：start/start-service/broadcast = L1；force-stop/kill = L2（dry-run √）。
"""

from __future__ import annotations

from typing import Any, Dict, List

from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from ._common import (
    ANNOT_READ,
    ANNOT_WRITE,
    SERIAL_ARG,
    arg_bool,
    arg_list,
    arg_str,
    full_snapshot,
    policy_engine,
    require_mode_readonly,
    run_shell,
    state_mgr,
)

_PM_WHITELIST = {
    "list packages": ["list", "packages"],
    "list packages -3": ["list", "packages", "-3"],
    "path": ["path"],
    "dump": ["dump"],
    "get-app-links": ["get-app-links"],
    "query-activities": ["query-activities"],
}
_AM_ACTIONS = ("start", "start-service", "broadcast", "force-stop", "kill")
_INSTALL_OPTIONS = ("-r", "-d", "-g")


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="apps_install",
            description="安装 APK（系统域）。写操作 → 闸三（L2 确认令牌）。默认 dry-run。",
            input_schema={
                "type": "object",
                "required": ["apkPath"],
                "properties": {
                    "apkPath": {"type": "string", "description": "本地 APK 路径"},
                    "options": {"type": "array", "items": {"type": "string", "enum": list(_INSTALL_OPTIONS)}},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌（必填）"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=apps_install,
        )
    )
    registry.register(
        Tool(
            name="apps_uninstall",
            description="卸载 APK（系统域）。写操作 → 闸三（L2 确认令牌）。默认 dry-run。",
            input_schema={
                "type": "object",
                "required": ["package"],
                "properties": {
                    "package": {"type": "string"},
                    "keepData": {"type": "boolean", "description": "默认 false"},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌（必填）"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=apps_uninstall,
        )
    )
    registry.register(
        Tool(
            name="apps_pm",
            description="pm 常用子命令（仅白名单：list packages / list packages -3 / path / dump / get-app-links / query-activities）。非白名单 → REDLINE。",
            input_schema={
                "type": "object",
                "required": ["subcommand"],
                "properties": {
                    "subcommand": {"type": "string", "description": "白名单子命令；pm clear 等 → REDLINE"},
                    "args": {"type": "array", "items": {"type": "string"}},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=apps_pm,
        )
    )
    registry.register(
        Tool(
            name="apps_am",
            description="am 常用（start / start-service / broadcast / force-stop / kill）。force-stop/kill 默认 dry-run（L2）。",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": list(_AM_ACTIONS)},
                    "component": {"type": "string"},
                    "extras": {"type": "object"},
                    "confirmToken": {"type": "string", "description": "force-stop/kill 需 L2 确认令牌"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=apps_am,
        )
    )
    registry.register(
        Tool(
            name="apps_permissions",
            description="查询应用权限（系统域）。",
            input_schema={
                "type": "object",
                "required": ["package"],
                "properties": {
                    "package": {"type": "string"},
                    "group": {"type": "string"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=apps_permissions,
        )
    )


def apps_install(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    apk_path = arg_str(params, "apkPath", required=True)
    options = arg_list(params, "options", default=[]) or []
    confirm_token = arg_str(params, "confirmToken")

    if not isinstance(apk_path, str) or not apk_path:
        raise MCPError(
            ErrorCode.INVALID_ARG, "apkPath 必填", hint="传本地 APK 路径", level="L0", actionable="blocker"
        )
    import os
    if not os.path.isfile(apk_path):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"APK 不存在: {apk_path}",
            hint="检查 apkPath 是否为本机可读文件",
            evidence={"apkPath": apk_path},
            level="L0",
            actionable="blocker",
        )
    for opt in options:
        if opt not in _INSTALL_OPTIONS:
            raise MCPError(
                ErrorCode.INVALID_ARG,
                f"install option 非法: {opt}",
                hint="允许值: -r / -d / -g",
                level="L0",
                actionable="blocker",
            )
    base = require_mode_readonly(ctx, ("system",), "apps_install", arg_str(params, "serial"))
    serial = base["serial"]
    policy = policy_engine(ctx)
    plan = {"tool": "apps_install", "apkPath": apk_path, "options": list(options), "state": {"serial": serial, "mode": base.get("mode")}}
    if policy is not None:
        decision = policy.enforce(
            "L2", tool="apps_install", plan=plan, dry_run=confirm_token is None, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]
    argv = ["-s", serial, "install", *options, apk_path]
    res = ctx.transport.run_adb(argv, timeout_ms=None)
    package = apk_path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if package.lower().endswith(".apk"):
        package = package[:-4]
    installed = res.exit_code == 0 and ("Success" in res.stdout or "success" in res.stdout.lower())
    if not installed:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"安装失败: {res.stdout.strip() or res.stderr.strip()}",
            hint="检查 APK 签名/兼容性；系统域且设备在线",
            evidence={"exitCode": res.exit_code, "stdout": res.stdout[:256], "stderr": res.stderr[:256]},
            level="L2",
            actionable="retryable",
        )
    return {"package": package, "installed": True}


def apps_uninstall(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    package = arg_str(params, "package", required=True)
    keep_data = arg_bool(params, "keepData", False)
    confirm_token = arg_str(params, "confirmToken")
    base = require_mode_readonly(ctx, ("system",), "apps_uninstall", arg_str(params, "serial"))
    serial = base["serial"]
    policy = policy_engine(ctx)
    plan = {"tool": "apps_uninstall", "package": package, "keepData": keep_data, "state": {"serial": serial, "mode": base.get("mode")}}
    if policy is not None:
        decision = policy.enforce(
            "L2", tool="apps_uninstall", plan=plan, dry_run=confirm_token is None, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]
    argv = ["-s", serial, "uninstall", *(["--keep-data"] if keep_data else []), package]
    res = ctx.transport.run_adb(argv, timeout_ms=None)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"卸载失败: {res.stdout.strip() or res.stderr.strip()}",
            hint="检查 package 是否已安装；系统域且设备在线",
            evidence={"exitCode": res.exit_code, "stdout": res.stdout[:256], "stderr": res.stderr[:256]},
            level="L2",
            actionable="retryable",
        )
    return {"package": package, "uninstalled": True}


def apps_pm(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    subcommand = arg_str(params, "subcommand", required=True)
    args = arg_list(params, "args", default=[]) or []
    policy = policy_engine(ctx)
    if policy is not None:
        # pm clear 未经确认 → REDLINE（R21）；其余非白名单 → REDLINE。
        if subcommand == "clear" or (args and "clear" in args):
            policy.check_pm_clear([subcommand] + list(args))
        if subcommand not in _PM_WHITELIST:
            raise MCPError(
                ErrorCode.REDLINE,
                f"pm 子命令不在白名单: {subcommand}",
                hint="仅白名单：list packages / list packages -3 / path / dump / get-app-links / query-activities",
                evidence={"subcommand": subcommand, "whitelist": list(_PM_WHITELIST)},
                level="L0",
                actionable="blocker",
            )
    base = require_mode_readonly(ctx, ("system",), "apps_pm", arg_str(params, "serial"))
    serial = base["serial"]
    argv = ["-s", serial, "shell", "pm", *_PM_WHITELIST[subcommand], *[str(a) for a in args]]
    res = ctx.transport.run_adb(argv, timeout_ms=None)
    return {"output": res.stdout}


def apps_am(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    action = arg_str(params, "action", required=True, choices=list(_AM_ACTIONS))
    component = arg_str(params, "component")
    extras = params.get("extras")
    confirm_token = arg_str(params, "confirmToken")
    if extras is not None and not isinstance(extras, dict):
        raise MCPError(
            ErrorCode.INVALID_ARG, "extras 必须为 object", hint="传键值对象", level="L0", actionable="blocker"
        )
    base = require_mode_readonly(ctx, ("system",), "apps_am", arg_str(params, "serial"))
    serial = base["serial"]
    policy = policy_engine(ctx)
    level = "L2" if action in ("force-stop", "kill") else "L1"
    plan = {"tool": "apps_am", "action": action, "component": component, "extras": extras,
            "state": {"serial": serial, "mode": base.get("mode")}}
    if policy is not None:
        decision = policy.enforce(
            level, tool="apps_am", plan=plan, dry_run=confirm_token is None, confirm_token=confirm_token,
            snapshot=base if level == "L1" else None,
        )
        if decision.get("action") == "plan":
            return decision["payload"]
    argv = ["-s", serial, "shell", "am", action]
    if component:
        argv.append(component)
    argv += _extras_to_argv(extras or {})
    res = ctx.transport.run_adb(argv, timeout_ms=None)
    if res.exit_code != 0 and not res.stdout.strip():
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"am {action} 失败",
            hint="检查 component 与 extras；系统域",
            evidence={"exitCode": res.exit_code, "stderr": res.stderr[:256]},
            level=level,
            actionable="retryable",
        )
    return {"output": res.stdout}


def apps_permissions(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    package = arg_str(params, "package", required=True)
    group = arg_str(params, "group")
    base = require_mode_readonly(ctx, ("system",), "apps_permissions", arg_str(params, "serial"))
    serial = base["serial"]
    res = run_shell(ctx, serial, "dumpsys", "package", package)
    perms: List[Dict[str, Any]] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if ": granted=" not in line:
            continue
        name, _, rest = line.partition(": granted=")
        granted = rest.startswith("true")
        if group:
            if group not in name:
                continue
        perms.append({"name": name.strip(), "granted": granted})
    return {"package": package, "permissions": perms}


def _extras_to_argv(extras: Dict[str, Any]) -> List[str]:
    argv: List[str] = []
    for key, value in extras.items():
        if isinstance(value, bool):
            argv += ["--ez", str(key), "true" if value else "false"]
        elif isinstance(value, int):
            argv += ["--ei", str(key), str(value)]
        else:
            argv += ["--es", str(key), str(value)]
    return argv