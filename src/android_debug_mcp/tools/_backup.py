"""会话级备份登记（§8 闸三共享状态）。

修复背景（真机发现）：`fastboot_flash` 此前把 ``backup_done=False`` 硬编码进策略闸，
导致 boot/system/recovery 永远 BACKUP_REQUIRED，且即使做了 EDL 整闪存备份也不被识别。
本模块把「哪些分区已备份」提升为**会话级、按 (serial, partition, slot) 键控**的登记，供
fastboot / edl 两域共用：

- ``mark_backup``：登记某个 (serial, partition, slot) 已备份（来源：外部 backupPath 校验通过，
  或 ``fastboot_backup_partition`` 拉取成功，或 EDL 整闪存备份）。返回值标记
  **兄弟槽位同内容**（同 serial、同 partition、不同 slot 已有登记且 sha256 相同）——只标记，
  绝不删除/合并文件（删文件是调用方的工作区约定，工具不越权）。
- ``mark_write``：分区被写后**作废**其备份登记（备份代表写前内容，再写同一分区须重新备份）。
- ``is_backed_up``：判定闸三是否放行。整闪存 EDL 备份（``EdlSession.backup_done``）视为
  覆盖所有分区，但**已被写过的分区不豁免**。
- ``clear_writes``：EDL 整闪存备份完成时调用——新备份覆盖全部写后作废标记。

键控按 ``(serial, partition, slot)``（partition 不含槽位后缀；slot 为槽位后缀 ``_a``/``_b``，
空串=无槽位/未知）。备份与刷写须指向**同一 (partition, slot)** 才算登记命中：写某
(serial, partition, slot) 后其备份登记作废（mark_write），跨槽刷写（不同 slot）需自行重新备份。
"""

from __future__ import annotations

import time
from typing import Any, Dict, Tuple


def backup_registry(ctx: Any) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    """会话级备份登记（键 ``(serial, partition, slot)`` → 元信息）；懒初始化挂到 ctx。"""
    reg = getattr(ctx, "backup_registry", None)
    if reg is None:
        reg = {}
        ctx.backup_registry = reg
    return reg


def _writes(ctx: Any) -> set:
    """会话级「已写分区」集合（键 ``(serial, partition, slot)``；用于作废备份的覆盖）。"""
    writes = getattr(ctx, "backup_writes", None)
    if writes is None:
        writes = set()
        ctx.backup_writes = writes
    return writes


def mark_backup(
    ctx: Any, serial: str, partition: str, slot: str = "", **meta: Any
) -> bool:
    """登记某 (serial, partition, slot) 已备份（并清除其写后作废标记）。

    ``meta`` 至少含 ``sha256`` / ``size`` / ``source`` / ``mode``；可含附加键
    （如 ``partitionSize``、``sizeCheck``），原样存储供审计。
    返回 True 表示**兄弟槽位**（同 serial、同 partition、不同 slot）已有登记且 sha256 相同
    （只标记，绝不删除/合并文件）。
    """
    for key in ("sha256", "size", "source", "mode"):
        if key not in meta:
            raise ValueError(f"mark_backup 缺必填元键 {key}")
    meta = dict(meta)
    meta["size"] = int(meta["size"])
    meta["at"] = time.time()
    reg = backup_registry(ctx)
    slots_same = False
    for (s, p, sl), m in reg.items():
        if s == serial and p == partition and sl != slot and m.get("sha256") == meta["sha256"]:
            slots_same = True
            break
    reg[(serial, partition, slot)] = meta
    _writes(ctx).discard((serial, partition, slot))
    return slots_same


def mark_write(ctx: Any, serial: str, partition: str, slot: str = "") -> None:
    """记录某 (serial, partition, slot) 被写：作废其备份登记（含整闪存备份对该分区的覆盖）。"""
    backup_registry(ctx).pop((serial, partition, slot), None)
    _writes(ctx).add((serial, partition, slot))


def clear_writes(ctx: Any) -> None:
    """EDL 整闪存备份完成：新备份覆盖全部分区，清空写后作废标记。"""
    _writes(ctx).clear()


def is_backed_up(ctx: Any, serial: str, partition: str, slot: str = "") -> bool:
    """闸三放行判定：分区级登记命中 → True；已被写 → False；整闪存 EDL 备份 → True。

    ``slot`` 必须与写目标一致（跨槽写不命中登记）。
    """
    if (serial, partition, slot) in backup_registry(ctx):
        return True
    if (serial, partition, slot) in _writes(ctx):
        return False
    sess = getattr(ctx, "edl_session", None)
    if sess is not None and getattr(sess, "backup_done", False):
        return True
    return False
