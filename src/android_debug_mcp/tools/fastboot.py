"""fastboot 工具族（§2.8）与 recovery 域工具。

- fastboot_devices / getvar：只读（L0）。
- fastboot_flash：**白名单分区**；boot/system/recovery（带前置备份）= L1；其余可逆白名单 = L2；
  引导链分区 = L4（REDLINE，需 allow_bootloader_flash + 硬开关 + 物理授权）。
  boot 镜像 §11.4 校验（AVB 页脚 +12/+20/+28）通过否则**绝不刷**（BOOT_IMAGE_INVALID）。
- fastboot_reboot：**显式 target 必填**；裸 reboot 拒（R2）；target=edl 需 L3 二次审批。
- fastboot_set_active：**默认禁止**（R2）；显式 security.allow_set_active=true 后按 L2 令牌。
- recovery_sideload：`adb -s <serial> sideload <file>`（recovery 域）；L2 + 确认令牌；标 **unverified**。
- recovery_screenshot：按设备 mode 分派（system→`screencap`；recovery→DRM 探针，帧落设备侧 `/tmp` 后 pull）；L0 只读；标 **unverified**（§12 泛化）。
"""

from __future__ import annotations

import hashlib
import os
import struct
import tempfile
import time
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
    """按设备当前 mode 分派：system→screencap；recovery→DRM 探针；其余→WRONG_MODE。

    用户原始诉求：系统域与第三方 recovery 域都要能看当前屏幕。本工具为 L0 只读：
    recovery 域复用 probe.capture_drm_frame（探针须已由 probe_push 就位，否则 TOOL_MISSING），
    system 域直接 screencap（与 logs_screenshot 同构）。绝不假装成功。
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
        return _probe_screenshot(ctx, serial, pull_local, max_width)
    raise MCPError(
        ErrorCode.WRONG_MODE,
        f"recovery_screenshot 需域 ∈ {{system, recovery}}，当前 mode={mode}",
        hint="确认设备 adb 状态；fastboot/edl/offline 域不支持本工具",
        evidence={"tool": "recovery_screenshot", "mode": mode, "allowed": ["system", "recovery"]},
        level="L0",
        actionable="retryable",
    )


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
