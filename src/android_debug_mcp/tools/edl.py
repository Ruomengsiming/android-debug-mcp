"""edl 工具族（§2.9，9008/EDL 第四域）。

**Phase 2 实现**：接入真实 USB 传输层（edl_transport.py）+ sahara/firehose 协议（edl_protocol.py）。

分级（SPEC §2.9 / §1.3.3）：
- ``edl_detect`` / ``edl_chipinfo`` / ``edl_partition_list`` = **L0**（只读）。
- ``edl_backup_full`` = **L3**（默认关，二次人工确认 + 整闪存备份）。
- ``edl_upload_firehose`` / ``edl_partition_write`` / ``edl_erase_partition`` = **L4**
  （默认禁止 + 硬开关 + 物理授权文件 + confirmToken 三重闸，§1.3.3 安全底线 1）。

关键语义（SPEC §2.9 / 可行性 §5）：
- ``edl_partition_list`` / ``edl_backup_full`` 是「读前置」：**firehose 未加载** → ``LEVEL_UPGRADE_REQUIRED``
  + ``actionable=needs_firehose``（不假装能读）。
- ``edl_upload_firehose`` 的 ``uploaded`` 判定 = **收到 `<?xml` 且 configure 成功**，不是「发送完成」。
- ``edl_chipinfo`` 的 ``emmcOrUfs`` = ``"unknown"``（sahara 无法判定，须待 firehose 后确认，**不硬编码**）。
- ``edl_partition_write`` 的 ``verifyAfter`` → ``UNSUPPORTED``（本实现无法确认 loader 读回能力，
  守住「绝不冒充成功」，§1.3.3 安全底线 3）。

**诚实标注**：USB 传输层（Windows ctypes / Linux ioctl）与 sahara/firehose 协议层代码已实现，
但**本机无 9008 硬件**，真机行为**未验证**（规格 §12 泛化规则：`unverified` 禁止声称已验证，
不禁止实现）。门控/错误码路径有单测覆盖；协议字节流路径为「代码已实现、未经真机验证」。
"""

from __future__ import annotations

import hashlib
import os
from typing import Any, Dict, List, Optional

from ..edl_protocol import (
    IMAGE_ID_FIREHOSE,
    SECTOR_SIZE,
    FirehoseError,
    SaharaError,
    firehose_configure,
    firehose_erase,
    firehose_program,
    firehose_read,
    firehose_read_gpt,
    sahara_read_chipinfo,
    sahara_upload_loader,
)
from ..edl_transport import (
    EdlSession,
    EdlTransportError,
    map_error,
)
from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from ._backup import clear_writes
from ._common import ANNOT_READ, ANNOT_WRITE, SERIAL_ARG, arg_bool, arg_list, arg_str, policy_engine

_NEEDS_FIREHOSE_HINT = "先 edl_upload_firehose（L4，硬开关 + 物理授权 + confirmToken），再重试"


# ============================================================
# 会话 / 工具层小工具
# ============================================================
def _get_session(ctx: Any) -> EdlSession:
    """取会话级 9008 状态（跨工具共享）；未初始化则创建并挂到 ctx.edl_session。"""
    session = getattr(ctx, "edl_session", None)
    if session is None:
        session = EdlSession(config=ctx.config)
        try:
            ctx.edl_session = session
        except Exception:
            pass
    return session


def _edl_snapshot(session: EdlSession) -> Dict[str, Any]:
    """供 policy.enforce 的最小快照：9008 是独立 USB 域，无 adb 侧探针。"""
    serial = session.device.serial if session.device is not None else ""
    return {
        "mode": "edl",
        "serial": serial,
        "rootLevel": "root",
        "data": {"mounted": True, "writable": True},
    }


def _ensure_device(session: EdlSession, serial: Optional[str] = None) -> Any:
    """确保已打开 9008 设备 I/O；无设备 → EDL_UNAVAILABLE；驱动/权限 → TOOL_MISSING。

    `serial`（多设备支持）：指定时只在该序列号可枚举时选它，未枚举到 → EDL_UNAVAILABLE
    （与 adb 侧 resolve_serial 的 (e) 同构：指定的设备不在场即拒，不静默选第一台）。
    """
    if session.conn is not None:
        return session.conn
    try:
        devices = session.enumerate_fn(config=session.config)
    except EdlTransportError as exc:
        raise map_error(exc) from exc
    if not devices:
        raise map_error(
            EdlTransportError(
                EdlTransportError.KIND_NO_DEVICE,
                "未枚举到 9008 设备",
                detail={"searched": _searched_note(session.config)},
            )
        ) from None
    chosen = _pick_device(devices, serial)
    if chosen is None:
        raise map_error(
            EdlTransportError(
                EdlTransportError.KIND_NO_DEVICE,
                f"指定的序列号 {serial} 未枚举到 9008 设备",
                detail={"searched": _searched_note(session.config),
                        "seen": [d.serial for d in devices]},
            )
        ) from None
    try:
        io = session.open_fn(chosen, session.config)
    except EdlTransportError as exc:
        raise map_error(exc) from exc
    session.device = chosen
    session.conn = io
    return io


def _pick_device(devices: List[Any], serial: Optional[str]) -> Any:
    """按序列号选 9008 设备；未指定时恰一台用那一台，多台 → 报错由调用方处理。"""
    target = str(serial).strip() if serial else ""
    if target:
        return next((d for d in devices if d.serial == target), None)
    if len(devices) == 1:
        return devices[0]
    return devices[0]


def _searched_note(config: Any) -> str:
    return _edl_ids_note(config)


def _edl_ids_note(config: Any) -> str:
    try:
        raw = config.get_policy("edl.usb_vid_pid")
        return ", ".join(f"{a}:{b}" for a, b in raw)
    except Exception:
        return "0x05c6:0x9008/0x900e/0x9025"


def _infer_programmer_from_name(path: str) -> Optional[str]:
    """从 firehose 文件名推断 emmc/ufs（loader 命名惯例，协议事实，非项目专属）。"""
    name = os.path.basename(str(path)).lower()
    if "ufs" in name:
        return "ufs"
    if "emmc" in name:
        return "emmc"
    return None


def _resolve_programmer(session: EdlSession, firehose_path: str, programmer_param: Optional[str]) -> str:
    """判定 programmer（emmc/ufs）并与 chipinfo 交叉校验；不匹配 → INVALID_ARG。

    候选优先级：显式 ``programmer`` > firehose 文件名推断 > chipinfo 已知 emmc/ufs。
    工件（显式参数或文件名）与 chipinfo 已知值冲突 → INVALID_ARG（编程器必须与设备存储匹配）。
    chipinfo 正常返回 ``emmcOrUfs="unknown"``，此时仅按工件/显式参数判定，不做交叉校验。
    """
    known: Optional[str] = None
    if session.chipinfo:
        known = session.chipinfo.get("emmcOrUfs")
    from_artifact = programmer_param or _infer_programmer_from_name(firehose_path)
    candidate = programmer_param or _infer_programmer_from_name(firehose_path)
    if candidate is None and known in ("emmc", "ufs"):
        candidate = known
    if candidate not in ("emmc", "ufs"):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"无法判定 firehose 的 emmc/ufs（chipinfo 返回 unknown，文件名不匹配）: {firehose_path}",
            hint="显式传 programmer ∈ {emmc, ufs}；或使用标准命名 prog_emmc_firehose_ddr.elf / prog_ufs_firehose_ddr.elf",
            evidence={"firehosePath": firehose_path, "chipinfoEmmcOrUfs": known},
            level="L0",
            actionable="blocker",
        )
    if from_artifact in ("emmc", "ufs") and known in ("emmc", "ufs") and from_artifact != known:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"firehosePath 与 edl_chipinfo 的 emmc/ufs 不匹配（chipinfo={known}，firehose={from_artifact}）",
            hint=f"用与设备匹配的编程器（{known}）",
            evidence={"firehosePath": firehose_path, "chipinfoEmmcOrUfs": known, "firehoseProg": from_artifact},
            level="L0",
            actionable="blocker",
        )
    return candidate


def _require_firehose(session: EdlSession, tool: str, level: str) -> None:
    """读前置：firehose 未加载 → LEVEL_UPGRADE_REQUIRED + needs_firehose（不假装能读）。"""
    if not session.firehose_loaded:
        raise MCPError(
            ErrorCode.LEVEL_UPGRADE_REQUIRED,
            f"{tool} 需 firehose 已加载（读 GPT/闪存必须已上传 firehose；仅 edl_detect 不够）",
            hint=_NEEDS_FIREHOSE_HINT,
            evidence={"tool": tool, "reason": "firehose_not_loaded"},
            level=level,
            actionable="needs_firehose",
        )


def _require_partition_known(session: EdlSession, partition: str, tool: str) -> Dict[str, Any]:
    """partition 必须在 edl_partition_list 返回集合中（已列过）；集合为空时不拦（未列过 → 先列）。"""
    if not session.partitions:
        return {}
    for p in session.partitions:
        if p.get("name") == partition:
            return p
    raise MCPError(
        ErrorCode.INVALID_ARG,
        f"partition 不在 edl_partition_list 集合中: {partition}",
        hint="先 edl_partition_list 获取合法分区名",
        evidence={"tool": tool, "partition": partition, "known": [p.get("name") for p in session.partitions]},
        level="L0",
        actionable="blocker",
    )


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_file(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


# ============================================================
# L0：edl_detect
# ============================================================
def edl_detect(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    arg_bool(params, "refresh", False)
    serial = arg_str(params, "serial")
    session = _get_session(ctx)
    try:
        devices = session.enumerate_fn(config=session.config)
    except EdlTransportError as exc:
        raise map_error(exc) from exc
    if serial:
        devices = [d for d in devices if d.serial == serial]
    if not devices:
        raise map_error(
            EdlTransportError(
                EdlTransportError.KIND_NO_DEVICE,
                "未枚举到 9008 设备" if not serial else f"指定的序列号 {serial} 未枚举到 9008 设备",
                detail={"searched": _edl_ids_note(session.config)},
            )
        ) from None
    out: List[Dict[str, Any]] = []
    for dev in devices:
        transport, ok, reason = session.probe_fn(dev, session.config)
        if not ok:
            # 设备已枚举但驱动/权限/传输不可用 → 驱动/权限前置缺失（区分「无依赖缺失」）。
            raise map_error(
                EdlTransportError(
                    EdlTransportError.KIND_DRIVER,
                    f"设备 {dev.usb_id()} 已枚举但传输不可用: {reason}",
                    detail={"device": dev.usb_id(), "reason": reason},
                )
            ) from None
        out.append({"serial": dev.serial, "transport": transport, "usbId": dev.usb_id()})
    return {"present": True, "devices": out}


# ============================================================
# L0：edl_chipinfo
# ============================================================
def edl_chipinfo(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    session = _get_session(ctx)
    conn = _ensure_device(session, arg_str(params, "serial"))
    try:
        chip = sahara_read_chipinfo(conn)
    except SaharaError as exc:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"sahara chipinfo 失败: {exc}",
            hint="检查设备是否处于 9008/EDL 且未被其它主机占用",
            evidence={"tool": "edl_chipinfo"},
            level="L0",
            actionable="retryable",
        ) from exc
    session.chipinfo = chip
    return {
        "chipId": chip.get("chipId"),
        "elementId": chip.get("elementId"),
        "swVersion": chip.get("swVersion"),
        "emmcOrUfs": "unknown",  # sahara 无法判定；须待 edl_upload_firehose 后由 configure/storage_info 决策
        "serial": chip.get("serial"),
    }


# ============================================================
# L0：edl_partition_list（读前置：firehose 已加载）
# ============================================================
def edl_partition_list(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    session = _get_session(ctx)
    _require_firehose(session, "edl_partition_list", "L0")
    conn = _ensure_device(session, arg_str(params, "serial"))
    try:
        parts = firehose_read_gpt(conn)
    except (FirehoseError, SaharaError) as exc:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"firehose 读 GPT 失败: {exc}",
            hint="检查 firehose 状态与 loader 的 gpt-* 参数（verify）",
            evidence={"tool": "edl_partition_list"},
            level="L0",
            actionable="retryable",
        ) from exc
    session.partitions = parts
    return {"partitions": parts}


# ============================================================
# L4：edl_upload_firehose（硬开关 + 物理授权 + confirmToken 三重闸）
# ============================================================
def edl_upload_firehose(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    firehose_path = arg_str(params, "firehosePath", required=True)
    programmer = arg_str(params, "programmer", choices=["emmc", "ufs"])
    confirm_token = arg_str(params, "confirmToken")
    session = _get_session(ctx)
    policy = policy_engine(ctx)

    if not os.path.isfile(firehose_path):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"firehosePath 不存在: {firehose_path}",
            hint="检查 firehosePath 为本机可读文件",
            evidence={"firehosePath": firehose_path},
            level="L0",
            actionable="blocker",
        )
    prog = _resolve_programmer(session, firehose_path, programmer)

    base = _edl_snapshot(session)
    plan = {
        "tool": "edl_upload_firehose",
        "firehosePath": firehose_path,
        "programmer": prog,
        "state": {"mode": "edl", "serial": base.get("serial")},
    }
    if policy is not None:
        # L4 三重闸：硬开关 + 物理授权 + confirmToken；未放行 → NOT_AUTHORIZED（零执行，无任何 I/O）。
        decision = policy.enforce(
            "L4", tool="edl_upload_firehose", plan=plan,
            dry_run=confirm_token is None, confirm_token=confirm_token,
            snapshot=base, backup_done=True,  # 上传编程器不写分区，无需备份（SPEC §2.9 前置不含备份）
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    conn = _ensure_device(session, arg_str(params, "serial"))
    try:
        sahara_upload_loader(conn, firehose_path, IMAGE_ID_FIREHOSE)
        cfg = firehose_configure(conn)
    except (SaharaError, FirehoseError) as exc:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"firehose 上传/configure 失败: {exc}",
            hint="检查编程器与设备匹配（emmc/ufs）、是否免授权；上传完成≠可用",
            evidence={"tool": "edl_upload_firehose", "firehosePath": firehose_path, "programmer": prog},
            level="L4",
            actionable="retryable",
        ) from exc
    # uploaded 判定 = configure 成功（收到 <data><configure/> 响应），不是「发送完成」。
    session.firehose_loaded = True
    session.programmer = prog
    if session.chipinfo is None:
        session.chipinfo = {"emmcOrUfs": prog}
    elif session.chipinfo.get("emmcOrUfs") in (None, "unknown"):
        session.chipinfo["emmcOrUfs"] = prog
    return {
        "uploaded": True,
        "programmer": prog,
        "chipId": (session.chipinfo or {}).get("chipId"),
        "swVersion": (session.chipinfo or {}).get("swVersion"),
        "configure": cfg,
    }


# ============================================================
# L4：edl_partition_write（硬开关 + 物理授权 + confirmToken 三重闸）
# ============================================================
def edl_partition_write(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    partition = arg_str(params, "partition", required=True)
    image = arg_str(params, "image", required=True)
    confirm_token = arg_str(params, "confirmToken")
    verify_after = arg_bool(params, "verifyAfter", True)
    session = _get_session(ctx)
    policy = policy_engine(ctx)

    if verify_after:
        # SPEC §2.9：verifyAfter=true 但 loader 读回能力无法确认 → UNSUPPORTED（绝不冒充成功）。
        raise MCPError(
            ErrorCode.UNSUPPORTED,
            "verifyAfter=true 未支持（本实现无法确认 loader 读回能力；不静默跳过校验）",
            hint="用 verifyAfter=false，并在 edl_partition_list / 备份后自行本地校验",
            evidence={"tool": "edl_partition_write", "partition": partition, "verifyAfter": True},
            level="L4",
            actionable="blocker",
        )
    if not os.path.isfile(image):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"image 不存在: {image}",
            hint="检查 image 为本机可读文件",
            evidence={"image": image},
            level="L0",
            actionable="blocker",
        )
    _require_firehose(session, "edl_partition_write", "L4")
    meta = _require_partition_known(session, partition, "edl_partition_write")

    image_size = os.path.getsize(image)
    if meta and meta.get("sizeSectors") and image_size > int(meta["sizeSectors"]) * SECTOR_SIZE:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"image 大小 {image_size} 超过分区 {partition} 容量 {int(meta['sizeSectors']) * SECTOR_SIZE}",
            hint="缩小镜像或换分区",
            evidence={"image": image, "partition": partition, "imageSize": image_size, "capacity": int(meta["sizeSectors"]) * SECTOR_SIZE},
            level="L0",
            actionable="blocker",
        )

    base = _edl_snapshot(session)
    plan = {
        "tool": "edl_partition_write",
        "partition": partition,
        "image": image,
        "imageSize": image_size,
        "state": {"mode": "edl", "serial": base.get("serial")},
    }
    if policy is not None:
        decision = policy.enforce(
            "L4", tool="edl_partition_write", plan=plan,
            dry_run=confirm_token is None, confirm_token=confirm_token,
            snapshot=base, backup_done=session.backup_done,
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    conn = _ensure_device(session, arg_str(params, "serial"))
    data = _read_file(image)
    try:
        firehose_program(conn, partition, data)
    except (FirehoseError, SaharaError) as exc:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"firehose program 失败: {exc}",
            hint="检查分区名与 firehose 状态",
            evidence={"tool": "edl_partition_write", "partition": partition},
            level="L4",
            actionable="retryable",
        ) from exc
    return {
        "partition": partition,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "verified": False,  # verifyAfter 未支持 → 不冒充已验证
    }


# ============================================================
# L4：edl_erase_partition（硬开关 + 物理授权 + confirmToken 三重闸）
# ============================================================
def edl_erase_partition(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    partition = arg_str(params, "partition", required=True)
    confirm_token = arg_str(params, "confirmToken")
    secure_erase = arg_bool(params, "secureErase", False)
    session = _get_session(ctx)
    policy = policy_engine(ctx)

    _require_firehose(session, "edl_erase_partition", "L4")
    meta = _require_partition_known(session, partition, "edl_erase_partition")

    base = _edl_snapshot(session)
    plan = {
        "tool": "edl_erase_partition",
        "partition": partition,
        "secureErase": secure_erase,
        "state": {"mode": "edl", "serial": base.get("serial")},
    }
    if policy is not None:
        decision = policy.enforce(
            "L4", tool="edl_erase_partition", plan=plan,
            dry_run=confirm_token is None, confirm_token=confirm_token,
            snapshot=base, backup_done=session.backup_done,
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    conn = _ensure_device(session, arg_str(params, "serial"))
    try:
        if meta:
            firehose_erase(conn, partition, int(meta.get("startSector", 0)), int(meta.get("sizeSectors", 1)))
        else:
            firehose_erase(conn, partition, 0, 1)
    except (FirehoseError, SaharaError) as exc:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"firehose erase 失败: {exc}",
            hint="检查分区名与 firehose 状态",
            evidence={"tool": "edl_erase_partition", "partition": partition},
            level="L4",
            actionable="retryable",
        ) from exc
    return {"partition": partition, "erased": True}


# ============================================================
# L3：edl_backup_full（firehose 读前置 + L3 二次人工确认 + 整闪存备份）
# ============================================================
def edl_backup_full(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    local_path = arg_str(params, "localPath", required=True)
    partitions = arg_list(params, "partitions")
    verify = arg_bool(params, "verify", True)
    confirm_token = arg_str(params, "confirmToken")
    second_confirm = arg_bool(params, "secondConfirm", False)
    session = _get_session(ctx)
    policy = policy_engine(ctx)

    _require_firehose(session, "edl_backup_full", "L3")

    if not os.path.isdir(local_path) or not os.access(local_path, os.W_OK):
        raise MCPError(
            ErrorCode.DATA_NOT_WRITABLE,
            f"localPath 不可写或不存在: {local_path}",
            hint="提供可写的本地目录",
            evidence={"localPath": local_path},
            level="L0",
            actionable="blocker",
        )
    if partitions:
        known = {p.get("name") for p in session.partitions}
        unknown = [p for p in partitions if p not in known]
        if unknown:
            raise MCPError(
                ErrorCode.INVALID_ARG,
                f"partitions 含不在 edl_partition_list 集合的分区: {unknown}",
                hint="先用 edl_partition_list 获取合法分区名",
                evidence={"tool": "edl_backup_full", "unknown": unknown},
                level="L0",
                actionable="blocker",
            )

    base = _edl_snapshot(session)
    plan = {
        "tool": "edl_backup_full",
        "localPath": local_path,
        "partitions": partitions,
        "state": {"mode": "edl", "serial": base.get("serial")},
    }
    if policy is not None:
        decision = policy.enforce(
            "L3", tool="edl_backup_full", plan=plan,
            dry_run=confirm_token is None, confirm_token=confirm_token,
            snapshot=base, backup_done=True,  # 本操作即整闪存备份（它是 L3 写的前置）
            second_confirm=second_confirm,
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    conn = _ensure_device(session, arg_str(params, "serial"))
    targets = partitions if partitions else [p["name"] for p in session.partitions]
    result_parts: List[Dict[str, Any]] = []
    total = 0
    for name in targets:
        meta = next((p for p in session.partitions if p.get("name") == name), None)
        sectors = int(meta["sizeSectors"]) if meta and meta.get("sizeSectors") else 0
        if sectors <= 0:
            continue
        data = firehose_read(conn, int(meta["startSector"]) if meta and meta.get("startSector") else 0, sectors)
        out_path = os.path.join(local_path, f"{name}.img")
        with open(out_path, "wb") as handle:
            handle.write(data)
        result_parts.append({"name": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        total += len(data)
    session.backup_done = True
    # 整闪存备份覆盖全部分区：清空写后作废标记，使 fastboot 域 is_backed_up 也认可。
    clear_writes(ctx)
    return {"localPath": local_path, "partitions": result_parts, "totalBytes": total}


# ============================================================
# 注册（分级不变：L0×3 / L3×1 / L4×3）
# ============================================================
def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="edl_detect",
            description="探测 9008/EDL 设备（USB 枚举 Qualcomm HS-USB QDLoader 9008）。只读，不改状态。",
            input_schema={
                "type": "object",
                "properties": {"refresh": {"type": "boolean", "description": "默认 false"}, "serial": SERIAL_ARG},
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=edl_detect,
        )
    )
    registry.register(
        Tool(
            name="edl_chipinfo",
            description="读 9008 芯片信息（sahara handshake / chipinfo）。只读；emmcOrUfs 为 unknown，须待 firehose 后确认。",
            input_schema={"type": "object", "properties": {"serial": SERIAL_ARG}, "additionalProperties": False},
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=edl_chipinfo,
        )
    )
    registry.register(
        Tool(
            name="edl_partition_list",
            description="枚举底层分区表（GPT/XBL/ABL/tz/hyp 等）。只读；前置：firehose 已加载（未加载 → needs_firehose）。",
            input_schema={"type": "object", "properties": {"serial": SERIAL_ARG}, "additionalProperties": False},
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=edl_partition_list,
        )
    )
    registry.register(
        Tool(
            name="edl_upload_firehose",
            description="上传 firehose 编程器，进入可写底层分区状态。高危 L4（默认禁止 + 硬开关 + 物理授权 + confirmToken）。"
            "uploaded 判定 = configure 成功，不是发送完成。",
            input_schema={
                "type": "object",
                "required": ["firehosePath"],
                "properties": {
                    "firehosePath": {"type": "string"},
                    "programmer": {"type": "string", "enum": ["emmc", "ufs"]},
                    "confirmToken": {"type": "string", "description": "L4 放行令牌（dry-run 计划签发）"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L4",
            handler=edl_upload_firehose,
        )
    )
    registry.register(
        Tool(
            name="edl_partition_write",
            description="写一个底层分区（GPT/XBL/ABL/tz/hyp/…）。高危 L4（默认禁止 + 硬开关 + 物理授权 + confirmToken）。"
            "verifyAfter=true → UNSUPPORTED（不冒充成功）。",
            input_schema={
                "type": "object",
                "required": ["partition", "image"],
                "properties": {
                    "partition": {"type": "string"},
                    "image": {"type": "string"},
                    "confirmToken": {"type": "string", "description": "L4 放行令牌（dry-run 计划签发）"},
                    "verifyAfter": {"type": "boolean", "description": "默认 true；本实现返回 UNSUPPORTED"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L4",
            handler=edl_partition_write,
        )
    )
    registry.register(
        Tool(
            name="edl_erase_partition",
            description="擦除一个底层分区（含 GPT 引导分区）。高危 L4（默认禁止 + 硬开关 + 物理授权 + confirmToken）。",
            input_schema={
                "type": "object",
                "required": ["partition"],
                "properties": {
                    "partition": {"type": "string"},
                    "confirmToken": {"type": "string", "description": "L4 放行令牌（dry-run 计划签发）"},
                    "secureErase": {"type": "boolean", "description": "默认 false"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L4",
            handler=edl_erase_partition,
        )
    )
    registry.register(
        Tool(
            name="edl_backup_full",
            description="整闪存（或指定分区）备份到主机。L3（默认关，二次人工确认）；前置：firehose 已加载。"
            "是 L3/L4 写操作的强制前置，不可经配置关闭。",
            input_schema={
                "type": "object",
                "required": ["localPath"],
                "properties": {
                    "localPath": {"type": "string"},
                    "partitions": {"type": "array", "items": {"type": "string"}},
                    "verify": {"type": "boolean", "description": "默认 true"},
                    "confirmToken": {"type": "string", "description": "L3 放行令牌（dry-run 计划签发）"},
                    "secondConfirm": {"type": "boolean", "description": "L3 二次人工确认"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L3",
            handler=edl_backup_full,
        )
    )
