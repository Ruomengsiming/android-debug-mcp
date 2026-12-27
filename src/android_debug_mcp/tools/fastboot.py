"""fastboot 工具族（§2.8）与 recovery 域工具。

- fastboot_devices / getvar：只读（L0）。
- fastboot_flash：**白名单分区**；boot/system/recovery（带前置备份）= L1；其余可逆白名单 = L2；
  引导链分区 = L4（REDLINE，需 allow_bootloader_flash + 硬开关 + 物理授权）。
  boot 镜像 §11.4 校验（AVB 页脚 +12/+20/+28）通过否则**绝不刷**（BOOT_IMAGE_INVALID）。
  ``slots`` ∈ {active,a,b,both}：both 优先刷逻辑 ``partition_ab``（getvar partition-type 有效），
  否则按 ``_a`` 再 ``_b`` 槽对两条命令；槽对**两个槽都必须已备份**，部分失败如实
  partial:true + flashed/failed（绝不冒充全部成功）。
- fastboot_reboot：**显式 target 必填**；裸 reboot 拒（R2）；target=edl 需 L3 二次审批。
  wait=true（默认）下发成功后等目标态出现并确认（confirmed/mode/elapsedMs），超时 confirmed:false。
- fastboot_set_active：**默认禁止**（R2）；显式 security.allow_set_active=true 后按 L2 令牌。
- recovery_sideload：`adb -s <serial> sideload <file>`（recovery 域）；L2 + 确认令牌；标 **unverified**。
- recovery_screenshot：按设备 mode 分派（system→`screencap`；recovery→按 `recovery.capture.mode`
  配置选通道：`skyward_capture`（设备侧 recovery 二进制内置帧缓冲截图子命令，raw RGBA→PNG，
  帧落设备侧 `/tmp` 后 pull）/ `drm_probe`（drmscreen64 探针）；`auto` 先探测再择优、不可用回退探针）；
  `skyward_capture` 通道做 **argv[0] 加固**：检测/执行一律改走 `/tmp` 软链（`recovery.capture.link_name`，
  `ln -sf` 幂等），使进程名基名不落拦截集合 {recovery, 7za, avbctl, resetprop, unzip, zstd}
  （Skyward 某些构建的 main.rs 在 clap 前按 argv[0] 分派：`recovery` 直接进服务分支把 recovery
  界面弄黑且 clap 不执行，其余 5 个进安装脚本分支）；capture 输出目录为**位置参数**形态
  （`recovery capture [OPTIONS] <OUT>`，MIX4 `skyward 0.6.1` 构建实测；无 `--out`/flag 形态，
  对端 Rust 源码确认 `out` 为位置参数）。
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
from typing import Any, Dict, List, Optional, Tuple

from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from ._backup import is_backed_up, mark_backup, mark_write
from ._common import (
    ANNOT_READ,
    ANNOT_WRITE,
    SERIAL_ARG,
    _wait_for_mode,
    arg_bool,
    arg_int,
    arg_str,
    command_output,
    fastboot_snapshot,
    full_snapshot,
    host_tool,
    policy_engine,
    read_only_snapshot,
    reboot_wait_timeout_ms,
    require_mode_readonly,
    run_shell,
    state_mgr,
)

_GETVAR_WHITELIST = ("current-slot", "slot-count", "product", "version")
_REBOOT_TARGETS = ("recovery", "system", "bootloader", "edl")
_SLOT_VALUES = ("_a", "_b")
_SLOTS_VALUES = ("active", "a", "b", "both")
# 逻辑分区类型名判定：单 token、字符集内、非已知否定值 → 有效（否则如实「无逻辑分区」，绝不编造）。
_LOGICAL_TYPE_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
_LOGICAL_TYPE_NEGATIVE = ("error", "warning", "not found", "unknown", "no such", "not supported", "invalid")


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
            description="fastboot getvar <var>（var 白名单：current-slot / slot-count / partition-type:* / partition-size:* / has-slot:* / product / version）。",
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
            description="刷写白名单分区。写操作 → 闸三（L1 敏感分区 boot/system/recovery 需前置备份 + 确认令牌）；"
                        "默认禁止引导链（L4）；boot 镜像 §11.4 校验通过否则绝不刷。"
                        "slots ∈ {active,a,b,both}：both 优先刷逻辑 partition_ab，否则按 _a 再 _b 槽对两条命令；"
                        "槽对两槽都必须已备份，部分失败如实 partial:true。",
            input_schema={
                "type": "object",
                "required": ["partition", "image"],
                "properties": {
                    "partition": {"type": "string", "description": "白名单分区"},
                    "image": {"type": "string", "description": "本地镜像，校验存在"},
                    "slots": {"type": "string", "enum": list(_SLOTS_VALUES),
                              "description": "默认 active（刷 partition 无后缀）；a/b 刷 partition_a/_b；"
                                             "both 优先逻辑 partition_ab，否则 _a+_b 槽对两条命令"},
                    "slot": {"type": "string", "enum": list(_SLOT_VALUES),
                             "description": "旧参数（向后兼容）：_a→slots=a，_b→slots=b；与 slots 都传且不一致 → INVALID_ARG"},
                    "backupPath": {"type": "string", "description": "该分区当前内容的分区级备份（本地文件）；"
                                                                  "与 backupSha256 成对，校验通过即视为已备份"},
                    "backupSha256": {"type": "string", "description": "backupPath 的 sha256，与文件实际哈希一致才放行"},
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
            name="fastboot_backup_partition",
            description="分区级备份（§8 闸三前置）。新机型设计限制：fastboot 态禁止读/备份分区，"
                        "仅支持系统态 adb root 或三方 recovery 下拉取 /dev/block/by-name/<partition>；"
                        "fastboot 态显式 UNSUPPORTED。成功后登记会话级备份，供 fastboot_flash 过闸。"
                        "省略 localPath 走规范名 <backup.dir>/<serial>/<partition>[_<slot>].img 并原地覆盖（防堆积）。",
            input_schema={
                "type": "object",
                "required": ["partition"],
                "properties": {
                    "partition": {"type": "string", "description": "分区名（by-name/<partition>，活动槽）"},
                    "localPath": {"type": "string", "description": "本机保存路径（整分区原始镜像）。"
                                                                      "省略 = 按规范名推导并原地覆盖，防堆积；"
                                                                      "显式传 = 覆盖调用方指定文件"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=fastboot_backup_partition,
        )
    )
    registry.register(
        Tool(
            name="fastboot_reboot",
            description="显式目标 reboot。禁止裸 reboot（R2）；L2 确认令牌，默认 dry-run（无令牌只回计划，绝不下发）；"
                        "target=edl 需 L3 二次审批（secondConfirm）。"
                        "wait=true（默认）下发成功后等目标态出现并确认（confirmed/mode/elapsedMs）。",
            input_schema={
                "type": "object",
                "required": ["target"],
                "properties": {
                    "target": {"type": "string", "enum": list(_REBOOT_TARGETS)},
                    "wait": {"type": "boolean",
                             "description": "默认 true：reboot 下发成功后等目标态出现并确认；"
                                            "false=立即返回 {target, waitFor}（不加等待字段）"},
                    "timeoutMs": {"type": "integer",
                                  "description": "等目标态出现的总超时；默认 transport.reboot_wait_timeout_ms（120000）"},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌；默认 dry-run（无令牌只回计划）"},
                    "secondConfirm": {"type": "boolean", "description": "target=edl 需二次人工确认"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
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
                "查看当前画面（L0 只读，recovery 域）：DRM 探针通道读回 scanout 帧 → PNG。"
                "system 域请用 logs_screenshot。**unverified**。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "pullLocal": {"type": "string", "description": "PNG 本地保存路径，缺省自动生成"},
                    "maxWidth": {"type": "integer", "description": "等比缩放到最大宽（recovery 探针通道）"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=recovery_screenshot,
        )
    )


def _fastboot_list_devices(ctx: Any, fb: str) -> List[Dict[str, Any]]:
    """`fastboot devices` 列表；失败即报错（不静默返回空表，否则上层误判「无设备」）。"""
    res = ctx.exec.run_host([fb, "devices"], timeout_ms=15000)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"fastboot devices 失败（exit={res.exit_code}）",
            hint="检查 fastboot 工具与 USB 连接；空表不等于无设备",
            evidence={"exitCode": res.exit_code, "stderr": res.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    listed: List[Dict[str, Any]] = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            listed.append({"serial": parts[0], "state": parts[1]})
    return listed


def fastboot_devices(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    fb = host_tool(ctx, "fastboot_path")
    return {"devices": _fastboot_list_devices(ctx, fb)}


def fastboot_getvar(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    var = arg_str(params, "var", required=True)
    if not _var_allowed(var):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"var 不在白名单: {var}",
            hint="白名单：current-slot / slot-count / partition-type:* / partition-size:* / has-slot:* / product / version",
            evidence={"var": var},
            level="L0",
            actionable="blocker",
        )
    fb = host_tool(ctx, "fastboot_path")
    # 先确认设备在场并解析目标（fastboot_snapshot，经 `fastboot devices` 预检）：
    # 无设备 → DEVICE_GONE 快失败（否则 `fastboot getvar` 会阻塞到超时，表现为 SHELL_TIMEOUT，
    # 让上层误判「命令慢」——该预检行为必须保持）；多台未指定 → MULTIPLE_DEVICES（绝不硬选）；
    # 显式 serial / device.expected_serial / 唯一一台 → 解析出的 serial 一律 `-s` 透传。
    base = fastboot_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    argv = [fb, "-s", serial, "getvar", var]
    res = ctx.exec.run_host(argv, timeout_ms=15000)
    if res.exit_code != 0:
        # 预检后设备离开 fastboot（USB 断连/自动重启）会非零退出且 stdout 为空；
        # 不校验退出码会静默返回 value:""——比报错更误导（本项目「绝不静默空返回」原则）。
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"fastboot getvar {var} 失败（exit={res.exit_code}）",
            hint="设备可能在预检后离开 fastboot 态；先 fastboot_devices 确认，并显式传 serial 指定目标",
            evidence={"var": var, "exitCode": res.exit_code, "stderr": (res.stderr or "")[:256]},
            level="L0",
            actionable="retryable",
        )
    return {"var": var, "value": _parse_getvar(command_output(res))}


def _partition_size(ctx: Any, serial: str, partition_name: str) -> Optional[int]:
    """`fastboot getvar partition-size:<p>` 尽力查分区字节数；查不到/不支持 → None（不抛出）。

    新机型 fastboot 态可能不允许读分区属性 → 返回 None，由调用方如实记为 sizeCheck=skipped。
    """
    try:
        fb = host_tool(ctx, "fastboot_path")
        argv = [fb]
        if serial:
            argv += ["-s", serial]
        argv += ["getvar", f"partition-size:{partition_name}"]
        res = ctx.exec.run_host(argv, timeout_ms=15000)
        if res.exit_code != 0:
            return None
        val = _parse_getvar(command_output(res))
        return int(val) if val.isdigit() else None
    except Exception:
        return None


def _validate_backup_input(
    ctx: Any, serial: str, partition: str, slot: Optional[str],
    backup_path: Optional[str], backup_sha256: Optional[str],
) -> Dict[str, Any]:
    """B 方案：调用方声明「已有该分区当前内容备份」→ 本地校验通过才放行（并登记）。

    - backupPath / backupSha256 必须成对；
    - backupPath 必须为本机可读文件；
    - sha256(backupPath) 必须等于 backupSha256（**硬校验**）；
    - 分区实际大小尽力查（fastboot getvar partition-size:<p>）：取得到 → 文件大小必须一致；
      取不到 → sizeCheck=skipped（如实记录，绝不冒充成功）。
    """
    if not backup_path or not backup_sha256:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            "backupPath 与 backupSha256 必须成对提供",
            hint="两者都要传；或两者省略走会话级备份登记（fastboot_backup_partition / edl_backup_full）",
            level="L0",
            actionable="blocker",
        )
    if not os.path.isfile(backup_path):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"备份文件不存在: {backup_path}",
            hint="检查 backupPath 为本机可读文件",
            evidence={"backupPath": backup_path},
            level="L0",
            actionable="blocker",
        )
    actual_sha = _sha256_file(backup_path)
    if actual_sha.lower() != str(backup_sha256).lower():
        raise MCPError(
            ErrorCode.INVALID_ARG,
            "备份 sha256 不匹配（备份文件不是该分区当前内容）",
            hint="重新做备份并传其真实 sha256；禁止用任意文件冒充已备份",
            evidence={"expected": backup_sha256, "actual": actual_sha},
            level="L0",
            actionable="blocker",
        )
    size = os.path.getsize(backup_path)
    meta: Dict[str, Any] = {"sha256": actual_sha, "size": size, "source": backup_path, "mode": "external"}
    part_size = _partition_size(ctx, serial, partition + (slot or ""))
    if part_size is not None:
        if size != part_size:
            raise MCPError(
                ErrorCode.INVALID_ARG,
                f"备份大小 {size} 与分区 {partition}{slot or ''} 实际大小 {part_size} 不符",
                hint=f"需该分区整分区原始镜像（大小 {part_size} 字节）",
                evidence={"backupSize": size, "partitionSize": part_size, "partition": partition + (slot or "")},
                level="L0",
                actionable="blocker",
            )
        meta["partitionSize"] = part_size
    else:
        meta["sizeCheck"] = "skipped"
    return meta


def _logical_partition_type(ctx: Any, serial: str, name: str) -> Optional[str]:
    """`fastboot getvar partition-type:<name>`；返回有效类型名（如 ``super``）或 None（无此逻辑分区）。

    有效类型 = 单 token、字符集内、非已知否定值；其余（``(unknown)`` / ``not found`` / …）
    → None（如实当作「无逻辑分区」，绝不编造）。getvar 失败（设备离开 fastboot 态）→ None，
    由调用方回退槽对处理。
    """
    try:
        fb = host_tool(ctx, "fastboot_path")
        argv = [fb]
        if serial:
            argv += ["-s", serial]
        argv += ["getvar", f"partition-type:{name}"]
        res = ctx.exec.run_host(argv, timeout_ms=15000)
        if res.exit_code != 0:
            return None
        value = _parse_getvar(command_output(res)).strip()
        if not value or not _LOGICAL_TYPE_RE.match(value):
            return None
        if value.lower().startswith(_LOGICAL_TYPE_NEGATIVE):
            return None
        return value
    except Exception:
        return None


def _flash_targets(ctx: Any, serial: str, partition: str, slots: str) -> Tuple[List[str], List[str]]:
    """``slots`` → (刷写目标名列表, 对应备份登记槽位键列表)。

    - ``active`` → [partition]（键空串）；
    - ``a``/``b`` → [partition_a] / [partition_b]；
    - ``both`` → 优先逻辑分区：``getvar partition-type:<partition>_ab`` 有效 → 一次刷
      [partition_ab]（键空串）；否则槽对 [partition_a, partition_b]（两条命令）。
      绝不猜：探测不到有效类型即按槽对处理。
    """
    if slots == "a":
        return [partition + "_a"], ["_a"]
    if slots == "b":
        return [partition + "_b"], ["_b"]
    if slots == "both":
        if _logical_partition_type(ctx, serial, partition + "_ab"):
            return [partition + "_ab"], [""]
        return [partition + "_a", partition + "_b"], ["_a", "_b"]
    return [partition], [""]


def fastboot_flash(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """刷写白名单分区（闸三）。

    ``slots`` ∈ {active,a,b,both} 解析刷写目标：
    - ``active`` → [partition]（无后缀；向后兼容旧 ``slot`` 缺省）；
    - ``a``/``b`` → [partition_a] / [partition_b]；
    - ``both`` → ``getvar partition-type:<partition>_ab`` 有效 → 逻辑 [partition_ab]（一次，键空串）；
      否则槽对 [partition_a, partition_b]（两条命令，按 _a 再 _b）。
    槽对**两个槽都必须已备份**（会话级登记，或 EDL 整闪存）；显式 backupPath/backupSha256
    在槽对分支被拒（一个文件代表不了两槽）。每条命令各自检查 exit_code：
    全部成功 → partial:false；部分失败 → partial:true + flashed/failed（绝不冒充全部成功）；
    全部失败 → 抛错（与旧的单条失败语义一致）。
    """
    partition = arg_str(params, "partition", required=True)
    image = arg_str(params, "image", required=True)
    slots = arg_str(params, "slots", default="active", choices=list(_SLOTS_VALUES))
    slot = arg_str(params, "slot", choices=list(_SLOT_VALUES))
    confirm_token = arg_str(params, "confirmToken")
    backup_path = arg_str(params, "backupPath")
    backup_sha256 = arg_str(params, "backupSha256")

    # 向后兼容：旧 slot="_a" → slots="a"；两者都传且不一致 → INVALID_ARG（绝不猜）。
    if slot is not None:
        legacy = slot[1:]  # "_a" -> "a"
        slots_given = "slots" in params
        if slots_given and slots != legacy:
            raise MCPError(
                ErrorCode.INVALID_ARG,
                f"slot={slot!r} 与 slots={slots!r} 不一致",
                hint="只传其一：slot（_a/_b）是旧参数，slots ∈ {active,a,b,both} 是新参数；两者都传必须一致",
                evidence={"slot": slot, "slots": slots},
                level="L0",
                actionable="blocker",
            )
        if not slots_given:
            slots = legacy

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

    # fastboot 态 adb 不可见（§5.2 交叉验证）→ 必须经 fastboot devices 解析目标，不可走 adb 快照。
    base = fastboot_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]

    # 解析刷写目标（both 需 getvar 探测逻辑分区；无逻辑分区 → 槽对）。
    targets, slot_keys = _flash_targets(ctx, serial, partition, slots)
    slot_pair = len(targets) == 2 and slot_keys == ["_a", "_b"]

    # §8 闸三前置：敏感分区（boot/system/recovery）写前必须「该分区当前内容」的备份。
    # ① 显式 backupPath+backupSha256：本地校验（sha256 硬 + 分区大小尽力查），通过即登记；
    # ② 否则查会话级登记（含 EDL 整闪存备份）。
    # 备份登记按 (serial, partition, slot) 键控；写目标带槽时必须同槽命中（跨槽不豁免）。
    if slot_pair:
        if backup_path or backup_sha256:
            raise MCPError(
                ErrorCode.INVALID_ARG,
                "slots=both 刷槽对（partition_a + partition_b）需两个槽都备份，单个 backupPath 代表不了两槽",
                hint=f"用 fastboot_backup_partition 分别备份 {partition}_a 与 {partition}_b；"
                     f"或显式 slots=active/a/b 只刷一个槽（此时 backupPath 才有效）",
                evidence={"partition": partition, "slots": "both", "targets": targets},
                level="L0",
                actionable="needs_backup",
            )
        backup_ok = is_backed_up(ctx, serial, partition, "_a") and is_backed_up(ctx, serial, partition, "_b")
    else:
        resolved_slot = slot_keys[0]
        if backup_path or backup_sha256:
            backup_meta = _validate_backup_input(ctx, serial, partition, resolved_slot, backup_path, backup_sha256)
            mark_backup(ctx, serial, partition, slot=resolved_slot, **backup_meta)
            backup_ok = True
        else:
            backup_ok = is_backed_up(ctx, serial, partition, resolved_slot)

    plan = {
        "tool": "fastboot_flash", "partition": partition, "image": image, "slots": slots,
        "targets": targets, "slot": slot,
        "state": {"serial": serial, "mode": base.get("mode")},
    }
    if policy is not None:
        # 敏感分区（L1）写走闸三令牌（require_token），非敏感（L2）/引导链（L4）维持原分级。
        decision = policy.enforce(
            level,
            tool="fastboot_flash",
            plan=plan,
            dry_run=confirm_token is None,
            confirm_token=confirm_token,
            snapshot=base,
            backup_done=backup_ok,
            partition=partition,
            require_token=level == "L1",
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    fb = host_tool(ctx, "fastboot_path")
    flashed: List[str] = []
    failed: List[Dict[str, Any]] = []
    for target_name, slot_key in zip(targets, slot_keys):
        # 目标 serial 经 fastboot_snapshot 解析（多台未指定 → MULTIPLE_DEVICES），一律 `-s` 透传。
        argv = [fb, "-s", serial, "flash", target_name, image]
        # 刷写是长操作：timeout_ms=None = 显式不设超时（exec.run_host 语义），非默认值。
        res = ctx.exec.run_host(argv, timeout_ms=None)
        if res.exit_code != 0:
            failed.append({
                "target": target_name, "slot": slot_key, "exitCode": res.exit_code,
                "stdout": (res.stdout or "")[:256], "stderr": (res.stderr or "")[:256],
            })
            continue
        mark_write(ctx, serial, partition, slot_key)
        flashed.append(target_name)

    if not flashed:
        first = failed[0]
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"fastboot flash 失败: {first['stdout'].strip() or first['stderr'].strip()}",
            hint="检查镜像与分区；fastboot 可见",
            evidence={"exitCode": first["exitCode"], "targets": targets,
                      "stdout": first["stdout"], "stderr": first["stderr"]},
            level=level,
            actionable="retryable",
        )
    result = {
        "partition": partition,
        "slots": slots,
        "slot": "_a/_b" if slot_pair else slot_keys[0],
        "targets": targets,
        "image": image,
        "sha256": _sha256_file(image),
        "size": os.path.getsize(image),
        "flashed": flashed,
        "partial": bool(failed),
    }
    if failed:
        result["failed"] = failed
    return result


def _device_in_fastboot(ctx: Any, serial: Optional[str]) -> bool:
    """探测目标是否在 fastboot 设备列表（adb 枚举不到时用于区分「fastboot 态」与「设备缺失」）。"""
    try:
        fb = host_tool(ctx, "fastboot_path")
        res = ctx.exec.run_host([fb, "devices"], timeout_ms=15000)
        listed = [ln.split()[0] for ln in (res.stdout or "").splitlines() if len(ln.split()) >= 2]
    except Exception:
        return False
    if serial:
        return serial in listed
    return bool(listed)


def _active_slot(*snapshots: Any) -> str:
    """从状态快照取设备活动槽（``_a``/``_b``）；取不到返回空串（绝不编造）。"""
    for snap in snapshots:
        if not snap:
            continue
        value = str(snap.get("slot") or "")
        if value in _SLOT_VALUES:
            return value
    return ""


def _canonical_backup_path(ctx: Any, serial: str, partition: str, slot: str) -> str:
    """备份规范名：``<backup.dir>/<serial>/<partition>[_<slot>].img``（相对 cwd）。

    目的：每分区只留一份工具产出的快照 —— 原地覆盖而非每次新建带时间戳的文件（防堆积）。
    """
    root = str(ctx.config.get_policy("backup.dir") or "backups").strip() or "backups"
    return os.path.join(root, str(serial), f"{partition}{slot or ''}.img")


def fastboot_backup_partition(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """分区级备份（§8 闸三前置）。

    新机型设计限制：fastboot 模式**禁止**读/备份分区，只能：
    - 系统态 + `adb root`（`adb pull /dev/block/by-name/<partition>`）；
    - 三方 recovery（adbd 默认 root，可直接拉）。
    fastboot 态显式返回 UNSUPPORTED + 两条可行路径，绝不含糊报错。
    成功后登记到会话级备份 registry，供 fastboot_flash 过闸。

    ``localPath`` 可选：省略 = 按规范名 ``<backup.dir>/<serial>/<partition>[_<slot>].img``
    推导并**原地覆盖**（防堆积）；显式传 = 覆盖调用方指定文件。
    """
    partition = arg_str(params, "partition", required=True)
    local_path = arg_str(params, "localPath")
    serial_arg = arg_str(params, "serial")
    canonical = not bool(local_path)

    try:
        base = read_only_snapshot(ctx, serial_arg)
    except MCPError as exc:
        # read_only_snapshot 对「仅在 fastboot 快照」的设备报 WRONG_MODE（域错误），此处两类码都收：
        # 都表示 adb 侧拿不到该设备，经 _device_in_fastboot 证实后给 UNSUPPORTED（fastboot 态禁读分区）。
        if exc.code in (ErrorCode.DEVICE_GONE, ErrorCode.WRONG_MODE) and _device_in_fastboot(ctx, serial_arg):
            raise MCPError(
                ErrorCode.UNSUPPORTED,
                "fastboot 态不支持读/备份分区（新机型设计限制）",
                hint="切到系统态 adb root，或进三方 recovery，再走本工具；或走 EDL 域 edl_backup_full",
                evidence={"mode": "fastboot", "partition": partition},
                level="L0",
                actionable="retryable",
            )
        raise

    mode = base.get("mode")
    serial = base["serial"]
    full_snap = None
    if mode == "system":
        # 系统态读 /dev/block/by-name/* 需 root（非 root → NO_ROOT，明确提示而非静默空拉）。
        full_snap = full_snapshot(ctx, for_write=True, serial=serial)
        state = state_mgr(ctx)
        if state is not None:
            state.require_root(full_snap, "fastboot_backup_partition")

    # 活动槽（快照可得则用；取不到就用不带后缀的名，绝不编造）。
    slot = _active_slot(full_snap, base)
    if canonical:
        local_path = _canonical_backup_path(ctx, serial, partition, slot)
        os.makedirs(os.path.dirname(local_path), exist_ok=True)

    remote = f"/dev/block/by-name/{partition}"
    res = ctx.transport.pull(serial, remote, local_path, timeout_ms=None)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"拉取分区失败: {partition}（设备在场，pull 未成功）",
            hint="检查域与权限：system 需 adb root；recovery 通常可直接读；确认 /dev/block/by-name/ 存在该分区",
            evidence={"remotePath": remote, "localPath": local_path, "stderr": (res.stderr or "")[:256]},
            level="L0",
            actionable="blocker",
        )
    sha = _sha256_file(local_path)
    size = os.path.getsize(local_path)
    slots_same = mark_backup(
        ctx, serial, partition, slot=slot, sha256=sha, size=size, source=local_path, mode="block_pull"
    )
    return {
        "partition": partition,
        "localPath": local_path,
        "sha256": sha,
        "size": size,
        "mode": mode,
        "slot": slot,
        "canonical": canonical,
        "slotsSame": slots_same,
    }


def fastboot_reboot(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """显式目标 reboot（`fastboot reboot <target>`）。

    wait=true（默认）：reboot 下发成功后轮询直到目标态出现并确认，返回
    {target, waitFor, confirmed, mode, elapsedMs}；超时 → confirmed:false（绝不抛错）。
    wait=false：立即返回 {target, waitFor}（不加等待字段）。
    """
    target = arg_str(params, "target", required=True, choices=list(_REBOOT_TARGETS))
    confirm_token = arg_str(params, "confirmToken")
    second_confirm = arg_bool(params, "secondConfirm", False)
    wait = arg_bool(params, "wait", True)
    timeout_ms = arg_int(params, "timeoutMs", default=None, min=1)
    if timeout_ms is None:
        timeout_ms = reboot_wait_timeout_ms(ctx)
    policy = policy_engine(ctx)
    # 闸二：裸 reboot 拒（R2）；显式 target 返回审批级（recovery/system/bootloader=L1，edl=L3）。
    level = policy.check_reboot_target(target) if policy is not None else ("L3" if target == "edl" else "L2")
    # 契约：reboot 是写操作 → L2 确认令牌 + 默认 dry-run。L1 的「立即执行」分支会让无令牌的
    # recovery/system/bootloader 重启绕过闸三直接下发（live smoke 实机实证），故统一升 L2 走令牌门。
    if level == "L1":
        level = "L2"

    # fastboot 态 adb 不可见 → 经 fastboot devices 解析目标（否则永远「不在可连接状态」）。
    base = fastboot_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    plan = {"tool": "fastboot_reboot", "target": target, "wait": wait, "timeoutMs": timeout_ms,
            "state": {"serial": serial, "mode": base.get("mode")}}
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
    # 目标 serial 经 fastboot_snapshot 解析（多台未指定 → MULTIPLE_DEVICES），一律 `-s` 透传。
    argv = [fb, "-s", serial, "reboot"]
    if target != "system":
        argv.append(target)
    res = ctx.exec.run_host(argv, timeout_ms=15000)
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


def fastboot_set_active(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    slot = arg_str(params, "slot", required=True, choices=list(_SLOT_VALUES))
    confirm_token = arg_str(params, "confirmToken")
    policy = policy_engine(ctx)
    # 闸二：改活动槽默认禁止（R2）；显式 allow_set_active=true 后放行。
    if policy is not None:
        policy.check_set_active()
    # fastboot 态 adb 不可见 → 经 fastboot devices 解析目标（否则永远「不在可连接状态」）。
    base = fastboot_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    plan = {"tool": "fastboot_set_active", "slot": slot, "state": {"serial": serial, "mode": base.get("mode")}}
    if policy is not None:
        decision = policy.enforce(
            "L2", tool="fastboot_set_active", plan=plan, dry_run=confirm_token is None, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]
    fb = host_tool(ctx, "fastboot_path")
    # 目标 serial 经 fastboot_snapshot 解析（多台未指定 → MULTIPLE_DEVICES），一律 `-s` 透传。
    res = ctx.exec.run_host([fb, "-s", serial, "set_active", slot], timeout_ms=15000)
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
    """recovery 域专用截图（L0 只读）：按 `recovery.capture.mode` 配置选通道。

    - 仅 recovery 域；system 域请用 logs_screenshot（screencap），本工具不接管（职责单一）。
    - `auto`=探测后择优、`skyward_capture`=强制内置子命令、`drm_probe`=强制探针；
      `skyward_capture` 复用设备侧 recovery 二进制内置的帧缓冲截图子命令（raw RGBA→PNG），
      `drm_probe` 复用 probe.capture_drm_frame（探针须已由 probe_push 就位，否则 TOOL_MISSING）。
      绝不假装成功。
    """
    pull_local = arg_str(params, "pullLocal")
    max_width = arg_int(params, "maxWidth", default=None)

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
    if mode != "recovery":
        raise MCPError(
            ErrorCode.WRONG_MODE,
            f"recovery_screenshot 需域 ∈ {{recovery}}，当前 mode={mode}",
            hint="system 域请用 logs_screenshot（screencap）；recovery 域才用本工具（DRM 探针读回）",
            evidence={"tool": "recovery_screenshot", "mode": mode, "allowed": ["recovery"]},
            level="L0",
            actionable="retryable",
        )
    return _recovery_domain_screenshot(ctx, serial, pull_local, max_width)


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
            hint="把 recovery.capture.mode 改成 auto、skyward_capture 或 drm_probe 后重试",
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

def _skyward_capture_config(ctx: Any) -> Dict[str, str]:
    """读取 skyward_capture 通道配置（一律经 get_policy，绝不写字面量）。

    输出目录固定为**位置参数**形态（`recovery capture [OPTIONS] <OUT>`，MIX4 `skyward 0.6.1`
    构建实测；对端 Rust 源码确认 `out` 为位置参数，无 `--out`/flag 形态）。
    """
    return {
        "binary": str(ctx.config.get_policy("recovery.capture.binary")),
        "subcommand": str(ctx.config.get_policy("recovery.capture.subcommand")),
        "frame_prefix": str(ctx.config.get_policy("recovery.capture.frame_prefix")),
        "remote_dir": str(ctx.config.get_policy("recovery.capture.remote_dir")).rstrip("/"),
        "link_name": str(ctx.config.get_policy("recovery.capture.link_name")),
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

    调用签名固定为**位置参数**形态 `recovery capture [--count N] [--interval MS] [--card PATH] <OUT>`
    （`<OUT>` 位置参数；MIX4 `skyward 0.6.1` 构建实测 `Usage: recovery capture [OPTIONS] <OUT>`，
    对端 Rust 源码确认 `out` 为位置参数，无 `--out`/flag 形态）。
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
            ErrorCode.BUSINESS_FAILURE,
            f"创建设备侧软链失败: {cfg['link_name']} -> {cfg['binary']}（设备在场，ln -sf 未成功）",
            hint="检查 /tmp 是否可写；软链为 argv[0] 加固必需",
            evidence={"tool": "recovery_screenshot", "linkName": cfg["link_name"],
                      "binary": cfg["binary"]},
            level="L0",
            actionable="blocker",
        )
    # 每次唯一输出目录，避免与旧帧冲突/覆盖。
    out_dir = cfg["remote_dir"] + "_" + uuid.uuid4().hex[:8]
    mk = run_shell(ctx, serial, "mkdir", "-p", out_dir, timeout_ms=None)
    if mk.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"创建设备侧输出目录失败（exit={mk.exit_code}，设备在场，mkdir 未成功）",
            hint="检查 /tmp 是否可写；recovery 态 /sdcard 未挂载不可写",
            evidence={"tool": "recovery_screenshot", "outDir": out_dir, "stderr": mk.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    # `<OUT>` 位置参数形态（MIX4 `skyward 0.6.1` 构建实测；无 flag/`--out` 形态）。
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
                ErrorCode.BUSINESS_FAILURE,
                f"帧拉取失败（设备在场，pull 未成功）: {frame['remote']}",
                hint="检查设备可达性与落盘路径；capture 已执行但帧文件未能取回",
                evidence={"remote": frame["remote"], "stderr": pull.stderr[:256]},
                level="L0",
                actionable="blocker",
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
    return (
        var.startswith("partition-type:")
        or var.startswith("partition-size:")
        or var.startswith("has-slot:")
    )


def _parse_getvar(raw: str) -> str:
    """解析 `fastboot getvar` 输出的取值行。

    输出为 `<variable>: <value>`，随后跟 `Finished. Total time: ...` 汇总行，
    故只取第一非空行。var 名本身可含冒号（白名单 partition-type:* / has-slot:*），
    故按 `": "`（冒号+空格）切分，不能按第一个冒号（MIX4 实机输出验证）。
    """
    line = next((ln for ln in (raw or "").splitlines() if ln.strip()), "")
    idx = line.find(": ")
    if idx != -1:
        return line[idx + 2:].strip()
    return line.split(":", 1)[-1].strip() if ":" in line else line.strip()


def _validate_boot_image(path: str) -> None:
    """§11.4：boot 镜像 AVB 校验（页脚偏移 +12/+20/+28，大端 u64），通过否则绝不刷。"""
    with open(path, "rb") as handle:
        data = handle.read()
    size = len(data)
    if size < 64 + 8:
        raise MCPError(
            ErrorCode.BOOT_IMAGE_INVALID,
            f"镜像过小（{size} 字节），不可能含 AVB 页脚",
            hint="这个文件连 AVB 页脚的空间都不够，不是完整 boot 镜像；换一份原始 boot.img，或从厂商 ROM 重新提取 boot 分区镜像",
            evidence={"size": size, "path": path},
            level="L2",
            actionable="blocker",
        )
    if data[:8] != b"ANDROID!":
        raise MCPError(
            ErrorCode.BOOT_IMAGE_INVALID,
            "头部 magic 非 ANDROID!（A4.3）",
            hint="头部 8 字节不是 ANDROID!，这不是 boot.img 格式；换一份原始 boot.img，或从厂商 ROM 重新提取 boot 分区（不要传 zip/OTA 包）",
            evidence={"magic": data[:8]},
            level="L2",
            actionable="blocker",
        )
    footer = data[-64:]
    if footer[:4] != b"AVBf":
        raise MCPError(
            ErrorCode.BOOT_IMAGE_INVALID,
            "末尾 64 字节起始 4 字节非 AVBf（A4.2）",
            hint="末尾 64 字节不是 AVBf（AVB 页脚缺失），这份镜像没有 AVB 校验信息；换一份带 AVB 页脚的原始 boot.img",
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
            hint="页脚里 image_size 与 vbmeta_offset 不一致，打包器的页脚布局不对；重新打包 boot 镜像，或换厂商原始 boot.img",
            evidence={"image_size": image_size, "vbmeta_offset": vbmeta_offset, "vbmeta_size": vbmeta_size},
            level="L2",
            actionable="blocker",
        )
    if vbmeta_offset + vbmeta_size > size:
        raise MCPError(
            ErrorCode.BOOT_IMAGE_INVALID,
            f"vbmeta 超出文件（offset+size={vbmeta_offset + vbmeta_size} > {size}）（A4.4）",
            hint="页脚指向的 vbmeta 超出文件范围，页脚数据不可信；换一份完整的原始 boot.img",
            evidence={"vbmeta_offset": vbmeta_offset, "vbmeta_size": vbmeta_size, "size": size},
            level="L2",
            actionable="blocker",
        )
    if data[vbmeta_offset:vbmeta_offset + 4] != b"AVB0":
        raise MCPError(
            ErrorCode.BOOT_IMAGE_INVALID,
            "vbmeta 头部 magic 非 AVB0（A4.4）",
            hint="vbmeta 段开头不是 AVB0，vbmeta 缺失或镜像被裁切；换一份完整的原始 boot.img",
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

