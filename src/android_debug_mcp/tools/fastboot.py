"""fastboot 工具族（§2.8）与 recovery 域工具。

- fastboot_devices / getvar：只读（L0）。
- fastboot_flash：**白名单分区**；boot/system/recovery（带前置备份）= L1；其余可逆白名单 = L2；
  引导链分区 = L4（REDLINE，需 allow_bootloader_flash + 硬开关 + 物理授权）。
  boot 镜像 §11.4 校验（AVB 页脚 +12/+20/+28）通过否则**绝不刷**（BOOT_IMAGE_INVALID）。
- fastboot_reboot：**显式 target 必填**；裸 reboot 拒（R2）；target=edl 需 L3 二次审批。
- fastboot_set_active：**默认禁止**（R2）；显式 security.allow_set_active=true 后按 L2 令牌。
- recovery_sideload：`adb -s <serial> sideload <file>`（recovery 域）；L2 + 确认令牌；标 **unverified**。
- recovery_screenshot：按设备 mode 分派（system→`screencap`；recovery→按 `recovery.capture.mode`
  配置选通道：`skyward_capture`（设备侧 recovery 二进制内置帧缓冲截图子命令，raw RGBA→PNG，
  帧落设备侧 `/tmp` 后 pull）/ `drm_probe`（drmscreen64 探针）；`auto` 先探测再择优、不可用回退探针）；
  `skyward_capture` 通道做 **argv[0] 加固**：检测/执行一律改走 `/tmp` 软链（`recovery.capture.link_name`，
  `ln -sf` 幂等），使进程名基名不落拦截集合 {recovery, 7za, avbctl, resetprop, unzip, zstd}
  （Skyward 某些构建的 main.rs 在 clap 前按 argv[0] 分派：`recovery` 直接进服务分支把 recovery
  界面弄黑且 clap 不执行，其余 5 个进安装脚本分支）；capture 输出目录写法由
  `recovery.capture.output_style`（positional|flag）决定；
  L0 只读；标 **unverified**（§12 泛化）。
"""

from __future__ import annotations

import hashlib
import os
import re
import struct
import tempfile
import time
import uuid
from typing import Any, Dict, List, Optional

from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from ._common import (
    ANNOT_READ,
    ANNOT_WRITE,
    SERIAL_ARG,
    arg_bool,
    arg_int,
    arg_str,
    full_snapshot,
    host_tool,
    policy_engine,
    read_only_snapshot,
    require_mode_readonly,
    run_shell,
    state_mgr,
)

_GETVAR_WHITELIST = ("current-slot", "slot-count", "product", "version")
_REBOOT_TARGETS = ("recovery", "system", "bootloader", "edl")
_SLOT_VALUES = ("_a", "_b")


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="fastboot_devices",
            description="fastboot devices。",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=fastboot_devices,
        )
    )
    registry.register(
        Tool(
            name="fastboot_getvar",
            description="fastboot getvar <var>（var 白名单：current-slot / slot-count / partition-type:* / has-slot:* / product / version）。",
            input_schema={
                "type": "object",
                "required": ["var"],
                "properties": {"var": {"type": "string"}, "serial": SERIAL_ARG},
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=fastboot_getvar,
        )
    )
    registry.register(
        Tool(
            name="fastboot_flash",
            description="刷写白名单分区。写操作 → 闸三；默认禁止引导链（L4）；boot 镜像 §11.4 校验通过否则绝不刷。",
            input_schema={
                "type": "object",
                "required": ["partition", "image"],
                "properties": {
                    "partition": {"type": "string", "description": "白名单分区"},
                    "image": {"type": "string", "description": "本地镜像，校验存在"},
                    "slot": {"type": "string", "enum": list(_SLOT_VALUES)},
                    "confirmToken": {"type": "string", "description": "确认令牌"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=fastboot_flash,
        )
    )
    registry.register(
        Tool(
            name="fastboot_reboot",
            description="显式目标 reboot。禁止裸 reboot（R2）；target=edl 需 L3 二次审批。",
            input_schema={
                "type": "object",
                "required": ["target"],
                "properties": {
                    "target": {"type": "string", "enum": list(_REBOOT_TARGETS)},
                    "confirmToken": {"type": "string", "description": "recovery/system/edl 需确认"},
                    "secondConfirm": {"type": "boolean", "description": "target=edl 需二次人工确认"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L1",
            handler=fastboot_reboot,
        )
    )
    registry.register(
        Tool(
            name="fastboot_set_active",
            description="设置活动槽。默认禁止（R2）；显式 security.allow_set_active=true 后按 L2 令牌。",
            input_schema={
                "type": "object",
                "required": ["slot"],
                "properties": {
                    "slot": {"type": "string", "enum": list(_SLOT_VALUES)},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=fastboot_set_active,
        )
    )
    registry.register(
        Tool(
            name="recovery_sideload",
            description=(
                "向已进入 sideload 状态的 recovery 推送 OTA/zip 包并触发安装（adb -s <serial> sideload <file>）。"
                "L2 + 确认令牌；**unverified**（标准 AOSP 命令，本项目未实测）。"
            ),
            input_schema={
                "type": "object",
                "required": ["file"],
                "properties": {
                    "file": {"type": "string", "description": "本地 zip/OTA 包（必须存在且非空）"},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌（必填）"},
                    "timeoutMs": {"type": "integer", "description": "默认 transport.sideload_timeout_ms（600000）"},
                    "cancel": {"type": "boolean", "description": "默认 false；true=取消进行中的长传输"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=recovery_sideload,
        )
    )
    registry.register(
        Tool(
            name="recovery_screenshot",
            description=(
                "查看当前画面（L0 只读）：system 域走 screencap；recovery 域走 DRM 探针通道"
                "（drmscreen64 读回 scanout 帧 → PNG）。**unverified**。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "pullLocal": {"type": "string", "description": "PNG 本地保存路径，缺省自动生成"},
                    "maxWidth": {"type": "integer", "description": "等比缩放到最大宽（recovery 探针通道）"},
                    "display": {"type": "integer", "description": "screencap display ID（缺省=默认显示器，system 域）"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=recovery_screenshot,
        )
    )


def fastboot_devices(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    fb = host_tool(ctx, "fastboot_path")
    res = ctx.exec.run_host([fb, "devices"], timeout_ms=15000)
    devices: List[Dict[str, Any]] = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            devices.append({"serial": parts[0], "state": parts[1]})
    return {"devices": devices}


def fastboot_getvar(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    var = arg_str(params, "var", required=True)
    if not _var_allowed(var):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"var 不在白名单: {var}",
            hint="白名单：current-slot / slot-count / partition-type:* / has-slot:* / product / version",
            evidence={"var": var},
            level="L0",
            actionable="blocker",
        )
    fb = host_tool(ctx, "fastboot_path")
    argv = [fb]
    serial = arg_str(params, "serial")
    if serial:
        argv += ["-s", serial]
    argv += ["getvar", var]
    res = ctx.exec.run_host(argv, timeout_ms=15000)
    value = res.stdout.strip()
    if ":" in value:
        value = value.split(":", 1)[-1].strip()
    return {"var": var, "value": value}


def fastboot_flash(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    partition = arg_str(params, "partition", required=True)
    image = arg_str(params, "image", required=True)
    slot = arg_str(params, "slot", choices=list(_SLOT_VALUES))
    confirm_token = arg_str(params, "confirmToken")

    if not os.path.isfile(image):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"镜像不存在: {image}",
            hint="检查 image 是否为本机可读文件",
            evidence={"image": image},
            level="L0",
            actionable="blocker",
        )
    policy = policy_engine(ctx)
    # 闸二：分区白名单/引导链（无需快照，纯策略判定，先于一切命令下发）。
    level = policy.check_partition(partition, action="flash") if policy is not None else "L2"

    # §11.4：boot 镜像校验，通过否则绝不刷（BOOT_IMAGE_INVALID）。
    if partition == "boot":
        _validate_boot_image(image)

    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    plan = {
        "tool": "fastboot_flash", "partition": partition, "image": image, "slot": slot,
        "state": {"serial": serial, "mode": base.get("mode")},
    }
    if policy is not None:
        decision = policy.enforce(
            level,
            tool="fastboot_flash",
            plan=plan,
            dry_run=confirm_token is None,
            confirm_token=confirm_token,
            snapshot=base,
            backup_done=False,
            partition=partition,
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    fb = host_tool(ctx, "fastboot_path")
    argv = [fb, "flash"]
    if slot:
        argv.append(partition + slot)
    else:
        argv.append(partition)
    argv.append(image)
    res = ctx.exec.run_host(argv, timeout_ms=None)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"fastboot flash 失败: {res.stdout.strip() or res.stderr.strip()}",
            hint="检查镜像与分区；fastboot 可见",
            evidence={"exitCode": res.exit_code, "stdout": res.stdout[:256], "stderr": res.stderr[:256]},
            level=level,
            actionable="retryable",
        )
    return {"partition": partition, "slot": slot, "image": image, "sha256": _sha256_file(image), "size": os.path.getsize(image)}


def fastboot_reboot(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    target = arg_str(params, "target", required=True, choices=list(_REBOOT_TARGETS))
    confirm_token = arg_str(params, "confirmToken")
    second_confirm = arg_bool(params, "secondConfirm", False)
    policy = policy_engine(ctx)
    # 闸二：裸 reboot 拒（R2）；显式 target 返回审批级（recovery/system/bootloader=L1，edl=L3）。
    level = policy.check_reboot_target(target) if policy is not None else ("L3" if target == "edl" else "L1")

    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    plan = {"tool": "fastboot_reboot", "target": target, "state": {"serial": serial, "mode": base.get("mode")}}
    if policy is not None:
        # edl 属 L3 二次审批（备份不适用于重启，无分区写入 → backup_done=True）。
        decision = policy.enforce(
            level,
            tool="fastboot_reboot",
            plan=plan,
            dry_run=confirm_token is None,
            confirm_token=confirm_token,
            snapshot=base,
            backup_done=True,
            second_confirm=second_confirm,
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    fb = host_tool(ctx, "fastboot_path")
    argv = [fb, "reboot"]
    if target != "system":
        argv.append(target)
    res = ctx.exec.run_host(argv, timeout_ms=None)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"fastboot reboot {target} 失败: {res.stdout.strip() or res.stderr.strip()}",
            hint="检查 fastboot 可见性与目标",
            evidence={"exitCode": res.exit_code, "stdout": res.stdout[:256], "stderr": res.stderr[:256]},
            level=level,
            actionable="retryable",
        )
    wait_for = {"recovery": "recovery", "system": "system", "bootloader": "fastboot", "edl": "edl"}[target]
    return {"target": target, "waitFor": wait_for}


def fastboot_set_active(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    slot = arg_str(params, "slot", required=True, choices=list(_SLOT_VALUES))
    confirm_token = arg_str(params, "confirmToken")
    policy = policy_engine(ctx)
    # 闸二：改活动槽默认禁止（R2）；显式 allow_set_active=true 后放行。
    if policy is not None:
        policy.check_set_active()
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    plan = {"tool": "fastboot_set_active", "slot": slot, "state": {"serial": serial, "mode": base.get("mode")}}
    if policy is not None:
        decision = policy.enforce(
            "L2", tool="fastboot_set_active", plan=plan, dry_run=confirm_token is None, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]
    fb = host_tool(ctx, "fastboot_path")
    res = ctx.exec.run_host([fb, "set_active", slot], timeout_ms=None)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"set_active 失败: {res.stdout.strip() or res.stderr.strip()}",
            hint="检查 fastboot 可见性与槽位",
            evidence={"exitCode": res.exit_code, "stdout": res.stdout[:256]},
            level="L2",
            actionable="retryable",
        )
    return {"slot": slot}


def recovery_sideload(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    file_ = arg_str(params, "file", required=True)
    confirm_token = arg_str(params, "confirmToken")
    timeout_ms = arg_int(params, "timeoutMs", default=None)
    cancel = arg_bool(params, "cancel", False)

    if not os.path.isfile(file_) or os.path.getsize(file_) == 0:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"文件不存在或为空: {file_}",
            hint="传入本地存在的非空 zip/OTA 包",
            evidence={"file": file_},
            level="L0",
            actionable="blocker",
        )
    if not _looks_like_ota(file_):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"文件非 zip/OTA 包: {file_}",
            hint="zip magic（PK\\x03\\x04）或扩展名 .zip/.ota 且带头部",
            evidence={"file": file_},
            level="L0",
            actionable="blocker",
        )
    if timeout_ms is None:
        timeout_ms = int(ctx.config.get_policy("transport.sideload_timeout_ms"))

    # 只读 mode 校验（recovery）；sideload 子状态（unverified）在 L2 闸后执行时核对。
    base = require_mode_readonly(ctx, ("recovery",), "recovery_sideload", arg_str(params, "serial"))
    serial = base["serial"]
    policy = policy_engine(ctx)
    plan = {
        "tool": "recovery_sideload", "file": file_, "sha256": _sha256_file(file_),
        "timeoutMs": timeout_ms, "state": {"serial": serial, "mode": base.get("mode")},
        "unverified": True,
    }
    if policy is not None:
        decision = policy.enforce(
            "L2", tool="recovery_sideload", plan=plan, dry_run=confirm_token is None, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    # 执行：需设备进入 sideload 状态（state.probe.sideload == "ready"）；unverified。
    sideload_state = _sideload_state(ctx, base)
    if sideload_state != "ready":
        raise MCPError(
            ErrorCode.WRONG_MODE,
            "设备未进入 sideload 状态（state.probe.sideload 非 ready）",
            hint="在 recovery 的 sideload 界面等待；首次使用请自行确认包与设备（unverified）",
            evidence={"sideload": sideload_state, "mode": base.get("mode")},
            level="L2",
            actionable="retryable",
        )

    adb = host_tool(ctx, "adb_path")
    execmod = ctx.exec
    if cancel:
        # 取消进行中的长传输：终止 host 侧 sideload 后台进程（best-effort）。
        cancelled = _cancel_sideload(serial)
        return {"sent": False, "packageBytes": 0, "sha256": _sha256_file(file_), "mode": "recovery", "cancelled": cancelled}
    fd, out_path = tempfile.mkstemp(prefix="adm_sideload_", suffix=".log")
    os.close(fd)
    job = execmod.start_background([adb, "-s", serial, "sideload", file_], out_path)
    done = job.poll()
    while not done["done"]:
        time.sleep(2.0)
        done = job.poll()
    sent = done["exit_code"] == 0
    if not sent:
        raise MCPError(
            ErrorCode.SHELL_TIMEOUT,
            f"sideload 失败（exit={done['exit_code']}）",
            hint="确认包与设备（unverified）；检查 sideload 状态",
            evidence={"exitCode": done["exit_code"], "output": _read_tail(out_path)},
            level="L2",
            actionable="retryable",
        )
    return {"sent": True, "packageBytes": os.path.getsize(file_), "sha256": _sha256_file(file_), "mode": "recovery", "unverified": True}


def recovery_screenshot(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """按设备当前 mode 分派：system→screencap；recovery→按配置选截图通道；其余→WRONG_MODE.

    用户原始诉求：系统域与第三方 recovery 域都要能看当前屏幕。本工具为 L0 只读：
    - system 域直接 `screencap`（与 logs_screenshot 同构）。
    - recovery 域按 `recovery.capture.mode` 配置选通道（`auto`=探测后择优、`skyward_capture`=强制
      内置子命令、`drm_probe`=强制探针）；`skyward_capture` 复用设备侧 recovery 二进制内置的
      帧缓冲截图子命令（raw RGBA→PNG），`drm_probe` 复用 probe.capture_drm_frame（探针须已由
      probe_push 就位，否则 TOOL_MISSING）。绝不假装成功。
    """
    pull_local = arg_str(params, "pullLocal")
    max_width = arg_int(params, "maxWidth", default=None)
    display = arg_int(params, "display", default=None)

    try:
        base = read_only_snapshot(ctx, arg_str(params, "serial"))
    except MCPError as exc:
        if exc.code == ErrorCode.DEVICE_GONE:
            # 设备不在 adb 域（可能处于 fastboot/edl 或未连接）：明确 WRONG_MODE，不假装成功。
            raise MCPError(
                ErrorCode.WRONG_MODE,
                "设备不在 adb 域（可能处于 fastboot/edl 或未连接），无法截图",
                hint="确认设备 adb 可见（system/recovery）；fastboot/edl 域不支持本工具",
                evidence={"tool": "recovery_screenshot", "transportError": exc.code.value, "detail": exc.message},
                level="L0",
                actionable="retryable",
            ) from exc
        raise

    serial = base["serial"]
    mode = base.get("mode")
    if mode == "system":
        return _screencap_screenshot(ctx, serial, pull_local, display)
    if mode == "recovery":
        return _recovery_domain_screenshot(ctx, serial, pull_local, max_width)
    raise MCPError(
        ErrorCode.WRONG_MODE,
        f"recovery_screenshot 需域 ∈ {{system, recovery}}，当前 mode={mode}",
        hint="确认设备 adb 状态；fastboot/edl/offline 域不支持本工具",
        evidence={"tool": "recovery_screenshot", "mode": mode, "allowed": ["system", "recovery"]},
        level="L0",
        actionable="retryable",
    )


def _recovery_domain_screenshot(ctx: Any, serial: str, pull_local: Optional[str],
                                max_width: Optional[int]) -> Dict[str, Any]:
    """recovery 域通道分派（`recovery.capture.mode` 配置驱动，不硬编码设备型号/名称）。

    - `drm_probe`：强制探针通道（不经检测，不额外消耗一次 shell 往返）。
    - `skyward_capture`：强制内置子命令通道；检测不可用 → `TOOL_MISSING`。
    - `auto`：先探测，内置子命令可用则走它，否则回退探针通道。
    - 取值非法 → 配置错误（`INVALID_ARG`，不新增错误码）。
    """
    capture_mode = str(ctx.config.get_policy("recovery.capture.mode")).strip().lower()
    if capture_mode == "drm_probe":
        return _probe_screenshot(ctx, serial, pull_local, max_width)
    if capture_mode not in ("auto", "skyward_capture"):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"recovery.capture.mode 非法: {capture_mode!r}",
            hint="配置应为 auto | skyward_capture | drm_probe（docs/CONFIG.md §2.7）",
            evidence={"tool": "recovery_screenshot", "captureMode": capture_mode,
                      "allowed": ["auto", "skyward_capture", "drm_probe"]},
            level="L0",
            actionable="blocker",
        )
    avail = skyward_capture_available(ctx, serial)
    if avail["available"]:
        return _skyward_screenshot(ctx, serial, pull_local, max_width)
    if capture_mode == "skyward_capture":
        cfg = _skyward_capture_config(ctx)
        raise MCPError(
            ErrorCode.TOOL_MISSING,
            f"设备侧内置截图子命令不可用: {cfg['binary']} {cfg['subcommand']}",
            hint="该 recovery 无此子命令；将 recovery.capture.mode 改为 auto 或 drm_probe 走探针通道",
            evidence={"tool": "recovery_screenshot", "binary": cfg["binary"],
                      "subcommand": cfg["subcommand"], "probe": avail},
            level="L0",
            actionable="retryable",
        )
    # mode=auto 且检测不可用 → 回退 drmscreen64 探针通道。
    return _probe_screenshot(ctx, serial, pull_local, max_width)


def _screencap_screenshot(ctx: Any, serial: str, pull_local: Optional[str], display: Optional[int]) -> Dict[str, Any]:
    """system 域：标准 screencap（参数数组，绝不拼 shell 串）。

    某些 Android 版本的 screencap 用逻辑显示 ID（非物理序号），`-d 0` 反而非法；
    因此 display 缺省（None）时不传 `-d`（= 默认显示器），显式指定才传。
    """
    remote_png = "/tmp/.adm_rec_shot.png"
    argv = ["-s", serial, "shell", "screencap"]
    if display is not None:
        argv += ["-d", str(display)]
    argv.append(remote_png)
    res = ctx.transport.run_adb(argv, timeout_ms=None)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.WRONG_MODE,
            f"screencap 失败（exit={res.exit_code}）",
            hint="recovery 可能无 screencap；仅系统域",
            evidence={"exitCode": res.exit_code, "stderr": res.stderr[:256]},
            level="L0",
            actionable="retryable",
        )
    if not pull_local:
        fd, local = tempfile.mkstemp(prefix="adm_rec_shot_", suffix=".png")
        os.close(fd)
        os.unlink(local)
        pull_local = local
    res_pull = ctx.transport.pull(serial, remote_png, pull_local, timeout_ms=None)
    if res_pull.exit_code != 0:
        raise MCPError(
            ErrorCode.DEVICE_GONE,
            "截图拉取失败",
            hint="检查设备可达性",
            evidence={"remote": remote_png, "stderr": res_pull.stderr[:256]},
            level="L0",
            actionable="retryable",
        )
    width, height = _png_size(pull_local)
    return {
        "localPath": pull_local,
        "bytes": os.path.getsize(pull_local),
        "width": width,
        "height": height,
        "channel": "screencap",
        "verified": False,
    }


def _probe_screenshot(ctx: Any, serial: str, pull_local: Optional[str], max_width: Optional[int]) -> Dict[str, Any]:
    """recovery 域：DRM 探针读回通道（复用 probe.capture_drm_frame）。"""
    from .probe import capture_drm_frame, default_remote_binary, probe_present

    binary = default_remote_binary(ctx)
    present = probe_present(ctx, serial, binary)
    if not (present.get("exists") and present.get("exec")):
        raise MCPError(
            ErrorCode.TOOL_MISSING,
            f"设备侧探针未就位: {binary}",
            hint="先 probe_push（写，确认令牌）推送静态探针到设备，再重试本工具",
            evidence={"tool": "recovery_screenshot", "remotePath": binary, "present": present},
            level="L0",
            actionable="retryable",
        )
    result = capture_drm_frame(
        ctx, serial, probe_binary=binary, pull_local=pull_local, max_width=max_width
    )
    return {
        "localPath": result["localPath"],
        "bytes": result["bytes"],
        "width": result["width"],
        "height": result["height"],
        "remoteTmp": result["remoteTmp"],
        "remoteCleanupOk": result["remoteCleanupOk"],
        "channel": "drm_probe",
        "verified": False,
        "pitch": result["pitch"],
        "bpp": result["bpp"],
        "pixelFormat": result["pixelFormat"],
        "frameLayout": result.get("frameLayout"),
        "fbId": result["fbId"],
        "frame": result["frame"],
    }


# ---- recovery 域 skyward_capture 通道（设备侧 recovery 二进制内置帧缓冲截图子命令） ----

# Skyward 某些构建的 main.rs 在 clap 之前按 argv[0] 分派：进程名基名命中下列任一名字都不会走到
# clap 解析——`recovery` 直接进服务分支（跑 UI、设面板模式→atomic commit，弄黑界面），其余 5 个
# （`7za`/`avbctl`/`resetprop`/`unzip`/`zstd`，安装脚本用的辅助工具名）进安装脚本分支。两者都会
# 绕过 capture 子命令，造成通道不可用甚至弄黑界面。故软链基名命中集合即视为配置错误（INVALID_ARG）。
_SKYWARD_RESERVED_BASENAMES = ("recovery", "7za", "avbctl", "resetprop", "unzip", "zstd")

# capture 输出目录的两种写法：
#   positional = `<OUT>` 作位置参数（MIX4 `skyward 0.6.1` 构建实测：`Usage: recovery capture [OPTIONS] <OUT>`）
#   flag       = 作 `--out <DIR>` 标志（另一 Skyward 构建报告：`--out/--count/--interval/--card`；**未真机验证**）
_SKYWARD_OUTPUT_STYLES = ("positional", "flag")


def _skyward_capture_config(ctx: Any) -> Dict[str, str]:
    """读取 skyward_capture 通道配置（一律经 get_policy，绝不写字面量）。

    `output_style` 取值非法 → 配置错误（`INVALID_ARG`，不新增错误码）：两种写法都只影响
    capture argv 的形态，解析/返回逻辑不变。
    """
    output_style = str(ctx.config.get_policy("recovery.capture.output_style")).strip().lower()
    if output_style not in _SKYWARD_OUTPUT_STYLES:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"recovery.capture.output_style 非法: {output_style!r}",
            hint="配置应为 positional | flag（docs/CONFIG.md）；flag 形态未真机验证",
            evidence={"tool": "recovery_screenshot", "outputStyle": output_style,
                      "allowed": list(_SKYWARD_OUTPUT_STYLES)},
            level="L0",
            actionable="blocker",
        )
    return {
        "binary": str(ctx.config.get_policy("recovery.capture.binary")),
        "subcommand": str(ctx.config.get_policy("recovery.capture.subcommand")),
        "frame_prefix": str(ctx.config.get_policy("recovery.capture.frame_prefix")),
        "remote_dir": str(ctx.config.get_policy("recovery.capture.remote_dir")).rstrip("/"),
        "link_name": str(ctx.config.get_policy("recovery.capture.link_name")),
        "output_style": output_style,
    }


def _skyward_ensure_link(ctx: Any, serial: str, binary: str, link_name: str) -> bool:
    """确保设备侧软链 `link_name` 指向 `binary`（`ln -sf`，argv 数组，绝不拼 shell 串）。

    **argv[0] 加固**：Skyward 某些构建的 `main.rs` 按 argv[0] 分派——进程名基名命中
    `_SKYWARD_RESERVED_BASENAMES` 即绕过 clap：`recovery` 进服务分支（跑 UI、设面板模式→atomic
    commit，弄黑界面），`7za`/`avbctl`/`resetprop`/`unzip`/`zstd` 进安装脚本分支。故检测/执行
    一律改走 `/tmp` 软链调用，使进程名基名（=`link_name` 基名）不落该集合
    （真机验证：软链 `.adm_skyward capture` 正常 exit 0）。
    `ln -sf` 幂等：无则创建、有则覆盖，始终指向 `binary`，可反复调用保持一致。

    返回 `True` 表示软链就绪；`False` 表示设备侧 `ln -sf` 失败（调用方决定处置）。
    """
    if os.path.basename(link_name) in _SKYWARD_RESERVED_BASENAMES:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"recovery.capture.link_name 基名命中 argv[0] 拦截集合: {link_name!r}",
            hint="软链基名不得为 " + "/".join(_SKYWARD_RESERVED_BASENAMES)
                 + "（`recovery` 进服务分支弄黑界面、其余 5 个进安装脚本分支，均绕过 clap）；"
                 "改为如 /tmp/.adm_skyward",
            evidence={"tool": "recovery_screenshot", "linkName": link_name, "binary": binary,
                      "reservedBasename": list(_SKYWARD_RESERVED_BASENAMES)},
            level="L0",
            actionable="blocker",
        )
    res = ctx.transport.run_adb(
        ["-s", serial, "shell", "ln", "-sf", binary, link_name], timeout_ms=None
    )
    return res.exit_code == 0


def skyward_capture_available(ctx: Any, serial: str) -> Dict[str, Any]:
    """检测设备侧 recovery 二进制是否内置帧缓冲截图子命令 → `{available, reason}`。

    检测法（真机已验证）：**先确保 `/tmp` 软链**（`ln -sf`，argv[0] 加固，基名 ≠ `recovery`），
    再运行 `<link_name> <subcommand> --help`；`exit_code == 0` 且 stdout 含帧前缀（如 `cap-`）
    → 可用。子命令不存在时该调用退出码非 0（真机为 2）。纯行为探测，不硬编码任何设备型号/名称。
    """
    cfg = _skyward_capture_config(ctx)
    if not _skyward_ensure_link(ctx, serial, cfg["binary"], cfg["link_name"]):
        return {"available": False, "reason": f"软链创建失败（{cfg['link_name']}）"}
    res = run_shell(ctx, serial, cfg["link_name"], cfg["subcommand"], "--help", timeout_ms=None)
    ok = res.exit_code == 0 and cfg["frame_prefix"] in (res.stdout or "")
    reason = "" if ok else f"exit={res.exit_code}，stdout 不含 {cfg['frame_prefix']!r}"
    return {"available": bool(ok), "reason": reason}


def _skyward_frame_parse(stdout: str, frame_prefix: str) -> Optional[Dict[str, Any]]:
    """从 capture 自报的 stdout 解析实际落盘帧路径与尺寸；解析不到返回 `None`。

    stdout 形如 `<OUT>/cap-000.rgba 1080x2400 in 48 ms`。绝不硬编码文件名/尺寸；
    解析失败由调用方转 `UNSUPPORTED`（不编造尺寸）。
    """
    prefix = re.escape(frame_prefix)
    m = re.search(
        rf"(?P<dir>\S+)/(?P<f>{prefix}\d{{3}}\.rgba)\s+(?P<w>\d+)x(?P<h>\d+)\s+in",
        stdout or "",
    )
    if not m:
        return None
    return {
        "remote": m.group("dir") + "/" + m.group("f"),
        "width": int(m.group("w")),
        "height": int(m.group("h")),
    }


def _skyward_cleanup(ctx: Any, serial: str, remote_dir: str) -> bool:
    """尽力删除设备侧输出目录（`rm -r`，argv 数组，绝不拼 shell 串）。

    **不删软链**（`recovery.capture.link_name`）：软链留 `/tmp` 供检测/执行复用——每次调用前
    `_skyward_ensure_link` 都 `ln -sf` 幂等重建，指向一致，无需删（且删了会多一次往返并破坏
    argv[0] 加固的复用假设）。只清输出目录（唯一性目录名，避免与旧帧冲突/覆盖）。

    失败只记录为 False，不影响已拉回的本地结果。
    """
    try:
        res = run_shell(ctx, serial, "rm", "-r", remote_dir, timeout_ms=None)
        return res.exit_code == 0
    except Exception:
        return False


def _skyward_screenshot(ctx: Any, serial: str, pull_local: Optional[str],
                        max_width: Optional[int]) -> Dict[str, Any]:
    """recovery 域：设备侧 recovery 二进制内置帧缓冲截图通道（raw RGBA → PNG）。

    调用签名按 `recovery.capture.output_style` 二选一：`positional`（MIX4 0.6.1 实测）为
    `recovery capture [--count N] [--interval MS] [--card PATH] <OUT>`（`<OUT>` 位置参数）；
    `flag`（另一 Skyward 构建报告，未真机验证）为 `recovery capture --out <DIR> [--count N] ...`。
    `<OUT>` 是输出**目录**（recovery 态 `/sdcard` 未挂载、不可写，故落 `/tmp`）。帧为 **raw RGBA、
    无文件头、无行 padding**（`pitch = width*4`）。尺寸**从 capture 自报的 stdout 解析**
    （不硬编码 1080x2400）；解析失败 → `UNSUPPORTED`，绝不编造。像素通道序沿用
    `probe.frame_layout`（默认 `rgbx`=R,G,B,X，与探针通道一致）。

    返回键与 `_probe_screenshot` 一致（另加 `captureStdout`）；`fbId`/`frame` 对 skyward
    通道不适用，恒为 `None`（两通道键集合一致，供消费方统一取用）。
    """
    from .probe import raw_to_png

    cfg = _skyward_capture_config(ctx)
    # argv[0] 加固：先确保 /tmp 软链（基名不落拦截集合），再经软链调 capture（否则某些构建按
    # argv[0] 分派直接进服务分支/安装脚本分支、弄黑界面且 clap 不执行）。
    if not _skyward_ensure_link(ctx, serial, cfg["binary"], cfg["link_name"]):
        raise MCPError(
            ErrorCode.DEVICE_GONE,
            f"创建设备侧软链失败: {cfg['link_name']} -> {cfg['binary']}",
            hint="检查 /tmp 是否可写；软链为 argv[0] 加固必需",
            evidence={"tool": "recovery_screenshot", "linkName": cfg["link_name"],
                      "binary": cfg["binary"]},
            level="L0",
            actionable="retryable",
        )
    # 每次唯一输出目录，避免与旧帧冲突/覆盖。
    out_dir = cfg["remote_dir"] + "_" + uuid.uuid4().hex[:8]
    mk = run_shell(ctx, serial, "mkdir", "-p", out_dir, timeout_ms=None)
    if mk.exit_code != 0:
        raise MCPError(
            ErrorCode.DEVICE_GONE,
            f"创建设备侧输出目录失败（exit={mk.exit_code}）",
            hint="检查 /tmp 是否可写；recovery 态 /sdcard 未挂载不可写",
            evidence={"tool": "recovery_screenshot", "outDir": out_dir, "stderr": mk.stderr[:256]},
            level="L0",
            actionable="retryable",
        )
    if cfg["output_style"] == "flag":
        # `--out <DIR>` 标志形态（另一 Skyward 构建报告；未真机验证）。
        argv = [cfg["link_name"], cfg["subcommand"], "--out", out_dir, "--count", "1"]
    else:
        # `<OUT>` 位置参数形态（MIX4 `skyward 0.6.1` 构建实测）。
        argv = [cfg["link_name"], cfg["subcommand"], "--count", "1", out_dir]
    res = run_shell(ctx, serial, *argv, timeout_ms=None)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"capture 子命令执行失败（exit={res.exit_code}）",
            hint="查看 stderr；确认该 recovery 二进制内置 capture 子命令",
            evidence={"exitCode": res.exit_code, "argv": argv, "stderr": res.stderr[:512]},
            level="L0",
            actionable="retryable",
        )
    frame = _skyward_frame_parse(res.stdout, cfg["frame_prefix"])
    if frame is None:
        raise MCPError(
            ErrorCode.UNSUPPORTED,
            "capture stdout 未自报落盘帧（无法确定文件名与尺寸）",
            hint="解析不到尺寸绝不编造；可将 recovery.capture.mode 改为 drm_probe 走探针通道",
            evidence={"tool": "recovery_screenshot", "stdout": (res.stdout or "")[-512:]},
            level="L0",
            actionable="retryable",
        )
    if not pull_local:
        fd, pull_local = tempfile.mkstemp(prefix="adm_rec_shot_", suffix=".png")
        os.close(fd)
        os.unlink(pull_local)
    width, height = frame["width"], frame["height"]
    pitch = width * 4  # 无行 padding
    fd, raw_local = tempfile.mkstemp(prefix="adm_sky_frame_", suffix=".rgba")
    os.close(fd)
    try:
        pull = ctx.transport.pull(serial, frame["remote"], raw_local, timeout_ms=None)
        if pull.exit_code != 0:
            raise MCPError(
                ErrorCode.DEVICE_GONE,
                "帧拉取失败",
                hint="检查设备可达性与落盘路径",
                evidence={"remote": frame["remote"], "stderr": pull.stderr[:256]},
                level="L0",
                actionable="retryable",
            )
        with open(raw_local, "rb") as handle:
            raw = handle.read()
        frame_layout = str(ctx.config.get_policy("probe.frame_layout")).strip().lower()
        png = raw_to_png(
            raw, width, height, pitch, bpp=32, max_width=max_width, frame_layout=frame_layout,
        )
    finally:
        try:
            os.unlink(raw_local)
        except OSError:
            pass
    with open(pull_local, "wb") as handle:
        handle.write(png)
    # pull 成功后尽力删除设备侧输出目录；清理失败只记录，不影响成功结果。
    remote_cleanup_ok = _skyward_cleanup(ctx, serial, out_dir)
    out_w, out_h = struct.unpack(">II", png[16:24])
    return {
        "localPath": pull_local,
        "bytes": os.path.getsize(pull_local),
        "width": out_w,
        "height": out_h,
        "remoteTmp": frame["remote"],
        "remoteCleanupOk": remote_cleanup_ok,
        "channel": "skyward_capture",
        "verified": False,
        "pitch": pitch,
        "bpp": 32,
        "pixelFormat": f"{frame_layout.upper()}8888",
        "frameLayout": frame_layout,
        "fbId": None,
        "frame": None,
        "captureStdout": res.stdout,
    }


# ---- 辅助 ----

def _var_allowed(var: str) -> bool:
    if var in _GETVAR_WHITELIST:
        return True
    return var.startswith("partition-type:") or var.startswith("has-slot:")


def _validate_boot_image(path: str) -> None:
    """§11.4：boot 镜像 AVB 校验（页脚偏移 +12/+20/+28，大端 u64），通过否则绝不刷。"""
    with open(path, "rb") as handle:
        data = handle.read()
    size = len(data)
    if size < 64 + 8:
        raise MCPError(
            ErrorCode.BOOT_IMAGE_INVALID,
            f"镜像过小（{size} 字节），不可能含 AVB 页脚",
            hint="§11.4 定位：检查打包器；boot 镜像需 AVB footer + gzip newc",
            evidence={"size": size, "path": path},
            level="L2",
            actionable="blocker",
        )
    if data[:8] != b"ANDROID!":
        raise MCPError(
            ErrorCode.BOOT_IMAGE_INVALID,
            "头部 magic 非 ANDROID!（A4.3）",
            hint="检查打包器；stock boot 需 AVB footer",
            evidence={"magic": data[:8]},
            level="L2",
            actionable="blocker",
        )
    footer = data[-64:]
    if footer[:8] != b"AVBf":
        raise MCPError(
            ErrorCode.BOOT_IMAGE_INVALID,
            "末尾 64 字节起始 4 字节非 AVBf（A4.2）",
            hint="检查打包器；AVB 页脚缺失",
            evidence={"footerMagic": footer[:8]},
            level="L2",
            actionable="blocker",
        )
    image_size = _be_u64(footer[12:20])
    vbmeta_offset = _be_u64(footer[20:28])
    vbmeta_size = _be_u64(footer[28:36])
    if image_size != vbmeta_offset:
        raise MCPError(
            ErrorCode.BOOT_IMAGE_INVALID,
            f"image_size({image_size}) != vbmeta_offset({vbmeta_offset})（A4.4）",
            hint="§11.4 +12/+20/+28；旧偏移 +8/+16/+24 在 img_size=0 时断言恒真（G20）",
            evidence={"image_size": image_size, "vbmeta_offset": vbmeta_offset, "vbmeta_size": vbmeta_size},
            level="L2",
            actionable="blocker",
        )
    if vbmeta_offset + vbmeta_size > size:
        raise MCPError(
            ErrorCode.BOOT_IMAGE_INVALID,
            f"vbmeta 超出文件（offset+size={vbmeta_offset + vbmeta_size} > {size}）（A4.4）",
            hint="检查打包器；vbmeta 位置/大小非法",
            evidence={"vbmeta_offset": vbmeta_offset, "vbmeta_size": vbmeta_size, "size": size},
            level="L2",
            actionable="blocker",
        )
    if data[vbmeta_offset:vbmeta_offset + 4] != b"AVB0":
        raise MCPError(
            ErrorCode.BOOT_IMAGE_INVALID,
            "vbmeta 头部 magic 非 AVB0（A4.4）",
            hint="检查打包器；AVB vbmeta 缺失",
            evidence={"vbmetaMagic": data[vbmeta_offset:vbmeta_offset + 4]},
            level="L2",
            actionable="blocker",
        )


def _be_u64(b: bytes) -> int:
    try:
        return struct.unpack(">Q", b)[0]
    except struct.error:
        return 0


def _sha256_file(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _looks_like_ota(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            head = handle.read(4)
    except OSError:
        return False
    if head[:2] == b"PK\x03\x04":
        return True
    lower = str(path).lower()
    return (lower.endswith(".zip") or lower.endswith(".ota")) and bool(head)


def _sideload_state(ctx: Any, base: Dict[str, Any]) -> str:
    """sideload 子状态探测（unverified）：实现时探测 state.probe.sideload；本轮按配置默认。"""
    try:
        return str(ctx.config.get_policy("state.probe.sideload"))
    except Exception:
        return "unknown"


def _cancel_sideload(serial: str) -> bool:
    return False


def _read_tail(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()[-512:]
    except OSError:
        return ""


def _png_size(path: str) -> tuple:
    """读 PNG 尺寸（IHDR width/height），非 PNG 或不可读返回 (None, None)。"""
    try:
        with open(path, "rb") as handle:
            head = handle.read(24)
        if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", head[16:24])
    except OSError:
        pass
    return None, None
