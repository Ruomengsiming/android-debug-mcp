"""state.py —— 状态判别（§5 状态矩阵 / §9 核心能力四：判不出就拒）。

分层要点（§13）：state.py 是「现在是什么状态」。
- **单一入口**（§9.1）：状态只经本模块获取；工具不得各自零散 getprop/cat。
- **判不出就拒**（§9.2）：mode==unknown → 写操作 STATE_UNKNOWN，绝不猜。
- **交叉验证优先于单字段**（§9.5）：mode↔slot、mounted↔writable、id↔magisk 两两交叉。
- **`is_mount_point` 而非「能写」**（§5.5）：只看能写一定误判（F19 影子写入）。
- **快照过期即未知**（§9.3）：> refresh_stale_ms 的快照视为未知 → 拒。
- 重连/超时/退避**不重复实现**：一律复用 transport（§6）与 exec（§1.2/§13）。
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .errors import ErrorCode, MCPError
from .tools._common import _SYSTEM_TMP, remote_tmp_path

_PACKAGE_ROOT = Path(__file__).resolve().parents[2]
# 状态探针脚本解析顺序（高→低）：显式 path → 包内 data/resources/scripts/state_probe.sh
#（wheel 自包含）→ 源码树 resources/scripts/state_probe.sh（editable/开发树回退）。
_DATA_PROBE_SCRIPT_PATH = (
    Path(__file__).resolve().parent / "data" / "resources" / "scripts" / "state_probe.sh"
)
_PROBE_SCRIPT_PATH = _PACKAGE_ROOT / "resources" / "scripts" / "state_probe.sh"

# 设备侧探针落盘位置：**域感知**（见 tools._common.remote_tmp_dir）。
# system 态无 /tmp（Android 正常开机），必须 /data/local/tmp；recovery 态 tmpfs /tmp 恒存在。
# 由 _run_probe 按 modeEvidence.adbTransport 现算，不再硬编码 /tmp（MIX4 实机 bug 根因）。

# 探针输出协议版本
_PROBE_VERSION = "PROBE_V1"

_DEFAULT_ROUTE_HEX = "00000000"  # /proc/net/route 默认路由的 Destination（小端）
_SLOT_VALUES = ("_a", "_b")
_MODE_VALUES = ("recovery", "system", "fastboot", "edl", "sideload", "unknown")

# 非持久存储的伪文件系统：/data 挂在 tmpfs/ramdisk 上是「影子目录」（F19）——
# tmpfs 会接受一切写入造成假阳性，因此不算「真挂载的持久存储」（§5.5）。
_VIRTUAL_FSTYPES = ("tmpfs", "ramfs", "rootfs")


def parse_probe(output: str) -> Dict[str, Any]:
    """解析设备侧 state_probe.sh 的 PROBE_V1 行协议。"""
    data: Dict[str, Any] = {
        "props": {},
        "mounts": [],
        "partitions": [],
        "ifaces": [],
        "routes": [],
    }
    for line in (output or "").splitlines():
        line = line.strip()
        if not line or line == _PROBE_VERSION or line == "END":
            continue
        if line.startswith("prop."):
            rest = line[len("prop."):]
            key, _, value = rest.partition("=")
            data["props"][key] = value
        elif line.startswith("mount:"):
            parts = line[len("mount:"):].split("|")
            if len(parts) >= 3:
                data["mounts"].append({"target": parts[0], "fstype": parts[1], "opts": parts[2]})
        elif line.startswith("partition:"):
            parts = line[len("partition:"):].split("|")
            if len(parts) >= 4:
                blocks = parts[1]
                try:
                    blocks = int(blocks) * 1024  # /proc/partitions 单位 1K 块
                except ValueError:
                    blocks = 0
                data["partitions"].append(
                    {"name": parts[0], "size": blocks, "slot": parts[2], "type": parts[3]}
                )
        elif line.startswith("iface:"):
            parts = line[len("iface:"):].split("|")
            if len(parts) >= 8:
                data["ifaces"].append(
                    {
                        "name": parts[0],
                        "operstate": parts[1],
                        "addr": None if parts[2] in ("", "none") else parts[2],
                        "rxPackets": _to_int(parts[3]),
                        "rxBytes": _to_int(parts[4]),
                        "txPackets": _to_int(parts[5]),
                        "txBytes": _to_int(parts[6]),
                        "txDropped": _to_int(parts[7]),
                    }
                )
        elif line.startswith("route:"):
            parts = line[len("route:"):].split("|")
            if len(parts) >= 5:
                data["routes"].append(
                    {
                        "iface": parts[0],
                        "dest": parts[1],
                        "gateway": parts[2],
                        "metric": _to_int(parts[3]),
                        "flags": parts[4],
                    }
                )
        else:
            key, _, value = line.partition("=")
            data[key] = value
    return data


def _to_int(value: Any) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


# 枚举明细键：快照内联时会显著增大响应（挂载表可达数十条、分区/接口/路由各十余条），
# 而它们各有专门工具（device_mounts / device_partitions / net_interfaces / net_routes）。
# 内部判据只吃探针本身（_determine_* 直接读 probe，不读输出快照的这几项），
# 故输出默认裁剪；detail=true 才内联（§5.1 完整 StateSnapshot）。
_DETAIL_KEYS = ("mounts", "partitions", "ifaces", "routes")


def without_detail(snap: Dict[str, Any]) -> Dict[str, Any]:
    """去枚举明细的精简视图（不影响判据字段；写闸只读 mode/rootLevel/data.mounted）。"""
    return {k: v for k, v in snap.items() if k not in _DETAIL_KEYS}


def load_probe_script(path: Any = None) -> str:
    if path is not None:
        target = Path(str(path))
    elif _DATA_PROBE_SCRIPT_PATH.exists():
        target = _DATA_PROBE_SCRIPT_PATH
    else:
        target = _PROBE_SCRIPT_PATH
    if not target.exists():
        raise FileNotFoundError(f"状态探针脚本不存在: {target}")
    with open(target, "r", encoding="utf-8") as handle:
        return handle.read()


class StateManager:
    """状态快照的单一入口（§9.1）。复用 transport（重连）与 exec（落盘执行）。"""

    def __init__(self, config: Any, transport: Any, exec: Any, *, now: Optional[Callable[[], float]] = None) -> None:
        self._cfg = config
        self._transport = transport
        self._exec = exec
        self._now: Callable[[], float] = now or time.monotonic
        self._cache: Optional[Dict[str, Any]] = None

    # ---- 策略读取（禁字面量） ----
    def policy(self, key: str) -> Any:
        return self._cfg.get_policy(key)

    def _timeout_ms(self) -> int:
        return int(self.policy("state.probe.timeout_ms"))

    # ============================================================
    # 快照获取
    # ============================================================
    def snapshot(
        self,
        serial: Optional[str] = None,
        refresh: bool = False,
        *,
        for_write: bool = False,
        detail: bool = False,
    ) -> Dict[str, Any]:
        """取状态快照（§5.1）。未过期且 refresh=false 时复用缓存。

        缓存按目标序列号区分：换 serial 即视为不同快照（不串台）。
        `detail=false`（默认）→ 精简视图，不含枚举明细（mounts/partitions/ifaces/routes），
        那几项各有专门工具；`detail=true` → 完整 StateSnapshot。
        """
        now = int(self._now() * 1000)
        stale = int(self.policy("state.probe.refresh_stale_ms"))
        if not refresh and self._cache is not None and self._cache.get("serial") == serial:
            age = now - int(self._cache.get("probedAt", 0))
            if age >= 0 and age < stale:
                snap = self._cache if detail else without_detail(self._cache)
                if for_write:
                    self.require_known(snap, for_write=True)
                return snap
        base = self._transport.device_status(serial)  # 传输层有界重连在此（§6），不重复实现
        probe = self._run_probe(base)
        snap = self._compose(base, probe)
        snap["probedAt"] = now
        snap["staleAfterMs"] = stale
        self._cache = snap
        if for_write:
            self.require_known(snap, for_write=True)
        return snap if detail else without_detail(snap)

    def drop_cache(self) -> None:
        self._cache = None

    # ---- 重连后必重判别（§6.3：transport.reconnect_state_reprobe 不可关）----
    def after_reconnect(self, serial: Optional[str] = None) -> Dict[str, Any]:
        if not self.policy("transport.reconnect_state_reprobe"):
            raise AssertionError("transport.reconnect_state_reprobe 必须为 true（§4.1 不可改）")
        self._cache = None
        return self.snapshot(serial, refresh=True)

    # ============================================================
    # 探针执行（复用 transport/exec；落盘后执行，绝不内联）
    # ============================================================
    def _run_probe(self, base: Dict[str, Any]) -> Dict[str, Any]:
        serial = base["serial"]
        remote = remote_tmp_path(base, ".adm_state_probe.sh")
        local_path = self._exec.stage_script(load_probe_script())
        try:
            pres = self._transport.push(serial, local_path, remote, timeout_ms=self._timeout_ms())
            if pres.exit_code != 0:
                raise MCPError(
                    ErrorCode.BUSINESS_FAILURE,
                    f"状态探针推送失败: {remote}",
                    hint=f"system 态请用 {_SYSTEM_TMP}（recovery 用 /tmp）；确认 adb push 通道",
                    evidence={"remote": remote, "exitCode": pres.exit_code, "stderr": pres.stderr[:256]},
                    level="L0",
                    actionable="blocker",
                )
            result = self._transport.run_remote_script(serial, remote, timeout_ms=self._timeout_ms())
        finally:
            try:
                os.unlink(local_path)
            except OSError:
                pass
        if result.exit_code != 0:
            if result.exit_code in (126, 127):
                raise MCPError(
                    ErrorCode.TOOL_MISSING,
                    f"缺设备端辅助脚本: 状态探针（exit={result.exit_code}，{remote} 不存在或不可执行）",
                    hint=(
                        "先 probe_push / 确认落盘前置：system 态脚本放 "
                        f"{_SYSTEM_TMP}（recovery 用 /tmp）；reboot 后 /tmp 清空需重推"
                    ),
                    evidence={"exitCode": result.exit_code, "stderr": result.stderr[:512], "remote": remote},
                    level="L0",
                    actionable="blocker",
                )
            raise MCPError(
                ErrorCode.BUSINESS_FAILURE,
                f"状态探针退出码 {result.exit_code}",
                hint=(
                    f"system 态脚本应放 {_SYSTEM_TMP}；确认 adb push/exec 通道正常"
                ),
                evidence={"exitCode": result.exit_code, "stderr": result.stderr[:512]},
                level="L0",
                actionable="blocker",
            )
        return parse_probe(result.stdout)

    # ============================================================
    # 判别与交叉验证
    # ============================================================
    def _compose(self, base: Dict[str, Any], probe: Dict[str, Any]) -> Dict[str, Any]:
        mode = self._determine_mode(base, probe)
        slot = self._determine_slot(probe)
        slot_trusted = self._slot_trusted(mode, slot, probe)
        root_level = self._determine_root(mode, probe)
        return {
            "serial": base["serial"],
            "mode": mode,
            "modeEvidence": self._mode_evidence(base, probe),
            "slot": slot,
            "slotTrusted": slot_trusted,
            "rootLevel": root_level,
            "data": self._determine_data(probe),
            "network": self._determine_network(probe),
            "props": probe["props"],
            "mounts": probe["mounts"],
            "partitions": probe["partitions"],
            "ifaces": probe["ifaces"],
            "routes": probe["routes"],
        }

    def _determine_mode(self, base: Dict[str, Any], probe: Dict[str, Any]) -> str:
        """模式判定（§5.2）+ 交叉验证：adb 传输状态 ↔ id/旁证。"""
        evidence = base.get("modeEvidence", {})
        adb_t = evidence.get("adbTransport")
        uid = str(probe.get("idUid", "unknown"))
        recovery_bin = probe.get("recoveryBin")
        if adb_t == "recovery":
            # 交叉验证：adb 说 recovery，且 id→uid=0 或 recovery 二进制存在
            if uid == "0" or recovery_bin == "1":
                return "recovery"
            return "unknown"
        if adb_t == "device":
            return "system"
        return "unknown"

    def _mode_evidence(self, base: Dict[str, Any], probe: Dict[str, Any]) -> Dict[str, Any]:
        evidence = dict(base.get("modeEvidence", {}))
        evidence.update(
            {
                "idUid": probe.get("idUid"),
                "debuggable": probe["props"].get("ro.debuggable"),
                "recoveryBin": probe.get("recoveryBin"),
                "suContext": probe.get("suContext"),
                "magiskVersion": probe.get("magiskVersion"),
            }
        )
        return evidence

    def _determine_slot(self, probe: Dict[str, Any]) -> str:
        slot = probe["props"].get("ro.boot.slot_suffix", "unknown")
        return slot if slot in _SLOT_VALUES else "unknown"

    def _slot_trusted(self, mode: str, slot: str, probe: Dict[str, Any]) -> bool:
        """槽位真值交叉验证（§5.3）：recovery 里 slot_suffix 会误导 → 不信任。"""
        if slot not in _SLOT_VALUES:
            return False
        if mode == "system" and probe["props"].get("sys.boot_completed") == "1":
            return True
        return False

    def _determine_root(self, mode: str, probe: Dict[str, Any]) -> str:
        """root 判定（§5.4）：用 id / su -c，不用 su 0 id（F18）。"""
        uid = str(probe.get("idUid", "unknown"))
        su_ctx = str(probe.get("suContext", "none"))
        if mode == "recovery":
            return "root" if uid == "0" else "unknown"
        if mode == "system":
            if su_ctx != "none" and ("magisk" in su_ctx or "u:r:magisk:s0" in su_ctx):
                return "magisk"
            if su_ctx != "none" and "uid=0" in su_ctx:
                return "root"
            return "none"
        return "unknown"

    def _determine_data(self, probe: Dict[str, Any]) -> Dict[str, Any]:
        """/data 判定（§5.5）：is_mount_point（只读挂载表）+ 非影子目录 + rw 标志。

        判据全部只读（/proc/mounts + 挂载标志），不做真实写入探活（T9）。
        - mounted：真挂载 = 是挂载点 且 fstype 非 tmpfs/ramdisk（影子目录不算真挂载）。
        - writable：mounted 且挂载标志含 rw。
        - 判不出（挂载表读不到）→ mounted=None → 闸一拒（§9.2）。
        """
        known = probe.get("dataMountKnown") == "1"
        is_mp = probe.get("dataMountPoint") == "1" if known else False
        fstype = probe.get("dataFstype")
        persistent = is_mp and _is_persistent_fstype(fstype)
        mounted = persistent if known else None
        writable = None
        if mounted is True:
            writable = probe.get("dataRw") == "1"
        return {
            "mounted": mounted,
            "writable": writable,
            "decrypted": None,  # 通用设备无法可靠判定；判不出即未知（§12 照实标 unknown）
            "localTmpReady": probe.get("dataLocalTmpReady") == "1" if known else None,
            "mountOpts": probe.get("dataMountOpts"),
            "fsType": fstype if known else None,
            "shadowDir": bool(known and is_mp and not persistent),
        }

    def _determine_network(self, probe: Dict[str, Any]) -> Dict[str, Any]:
        """网络判定（§5.6）：接口 + 默认路由（metric 决定优先级）。"""
        default_routes: List[Dict[str, Any]] = []
        for route in probe["routes"]:
            if str(route.get("dest")) == _DEFAULT_ROUTE_HEX:
                default_routes.append(
                    {"iface": route["iface"], "via": route["gateway"], "metric": route["metric"]}
                )
        default_routes.sort(key=lambda r: (r["metric"], r["iface"]))
        wifi = _first_iface(probe["ifaces"], ("wlan",))
        cell = _first_iface(probe["ifaces"], ("rmnet", "wwan"))
        return {
            "ifaces": probe["ifaces"],
            "defaultRoutes": default_routes,
            "wifiIface": wifi,
            "cellIface": cell,
        }

    # ============================================================
    # 闸一（§8）：前置条件；判不出就拒（§9）
    # ============================================================
    def is_mount_point(self, snapshot: Dict[str, Any], point: str) -> bool:
        """/data 是否**真挂载**（§5.5 唯一可靠判据）。

        命中挂载表且为持久存储才算；tmpfs/ramdisk 影子目录虽在挂载表但非持久存储 → False；
        fstype 未知同样返回 False（保守）。快照缺失 → False。
        """
        target = str(point).rstrip("/") or "/"
        for mount in snapshot.get("mounts", []):
            if str(mount.get("target")).rstrip("/") != target:
                continue
            if _is_persistent_fstype(mount.get("fstype")):
                return True
        return False

    def require_known(self, snapshot: Optional[Dict[str, Any]], *, for_write: bool = True) -> None:
        """§9.2：任一关键项 unknown → STATE_UNKNOWN（require_known 不可关）。"""
        if not self.policy("state.probe.require_known"):
            return
        if snapshot is None:
            raise MCPError(
                ErrorCode.STATE_UNKNOWN,
                "缺少状态快照",
                hint="先 device_status（refresh=true）",
                level="L0",
                actionable="retryable",
            )
        problems: List[str] = []
        if snapshot.get("mode") == "unknown":
            problems.append("mode")
        if for_write:
            if snapshot.get("rootLevel") == "unknown":
                problems.append("rootLevel")
            if snapshot.get("data", {}).get("mounted") is None:
                problems.append("data.mounted")
        if problems:
            raise MCPError(
                ErrorCode.STATE_UNKNOWN,
                "状态判不出（unknown）：" + "/".join(problems),
                hint="用 device_status 传 refresh=true 重新探测，再人工判断设备态；不要猜",
                evidence={"unknownFields": problems, "snapshot": _snapshot_summary(snapshot)},
                level="L0",
                actionable="blocker",
            )

    def require_mode(self, snapshot: Optional[Dict[str, Any]], allowed_modes: Sequence[str], tool: str) -> None:
        """闸一 2：域必须匹配，否则 WRONG_MODE。"""
        if snapshot is None:
            raise MCPError(
                ErrorCode.STATE_UNKNOWN,
                "缺少状态快照",
                hint="先 device_status（refresh=true）",
                level="L0",
                actionable="retryable",
            )
        allowed = tuple(str(m) for m in allowed_modes)
        if snapshot.get("mode") not in allowed:
            raise MCPError(
                ErrorCode.WRONG_MODE,
                f"工具 {tool} 需域 ∈ {{{', '.join(allowed)}}}，当前 mode={snapshot.get('mode')}",
                hint="按提示切换域（如 fastboot_reboot target=recovery/system）后重发",
                evidence={"tool": tool, "mode": snapshot.get("mode"), "allowed": list(allowed)},
                level="L0",
                actionable="retryable",
            )

    def require_root(self, snapshot: Optional[Dict[str, Any]], tool: str, *, need: str = "root") -> None:
        """闸一 3：root 满足要求（recovery 直接 root；系统域需 su/magisk）。"""
        self.require_known(snapshot, for_write=True)
        level = snapshot.get("rootLevel")
        if level == "none":
            raise MCPError(
                ErrorCode.NO_ROOT,
                f"非 root 系统侧不可用（{tool} 需 {need}，当前 rootLevel=none）",
                hint="改用 root 域（magisk su）取证；非 root 系统下 dmesg/pstore 读不到属能力缺失，不是故障",
                evidence={"tool": tool, "rootLevel": level},
                level="L0",
                actionable="blocker",
            )
        if need == "root" and level == "magisk":
            return  # magisk 也是 root
        if need == "magisk" and level != "magisk":
            raise MCPError(
                ErrorCode.NO_ROOT,
                f"工具 {tool} 需 Magisk 域，当前 rootLevel={level}",
                hint="改用 magisk su -c；recovery 直接 root 也可",
                evidence={"tool": tool, "rootLevel": level},
                level="L0",
                actionable="blocker",
            )

    def require_data_writable(self, snapshot: Optional[Dict[str, Any]], tool: str) -> None:
        """闸一 4：/data 写必须先 is_mount_point，再写探针（§5.5 影子写入）。"""
        self.require_known(snapshot, for_write=True)
        data = snapshot.get("data", {})
        if data.get("mounted") is None:
            raise MCPError(
                ErrorCode.STATE_UNKNOWN,
                "data.mounted 判不出",
                hint="先 device_status（refresh=true）",
                level="L0",
                actionable="retryable",
            )
        if not data.get("mounted"):
            raise MCPError(
                ErrorCode.DATA_NOT_MOUNTED,
                f"/data 未挂载（{tool}）；ramdisk/tmpfs 空目录会接受一切写入（影子目录）",
                hint="先挂载/解密；写前必须 is_mount_point(/data)",
                evidence={
                    "tool": tool,
                    "isMountPoint": False,
                    "mountOpts": data.get("mountOpts"),
                    "fsType": data.get("fsType"),
                },
                level="L0",
                actionable="blocker",
            )
        if not data.get("writable"):
            raise MCPError(
                ErrorCode.DATA_NOT_WRITABLE,
                f"/data 已挂载但不可写（{tool}）",
                hint="换持久目录（/data/local/tmp 需先建）；检查解密状态",
                evidence={"tool": tool, "isMountPoint": True, "mountOpts": data.get("mountOpts")},
                level="L0",
                actionable="blocker",
            )

    def require_slot_trusted(self, snapshot: Optional[Dict[str, Any]], tool: str) -> None:
        """§5.3：涉及槽位的写操作，slotTrusted=false 时拒。"""
        if snapshot is None:
            return
        if snapshot.get("slotTrusted") is False:
            raise MCPError(
                ErrorCode.STATE_UNKNOWN,
                f"槽位未交叉验证（slotTrusted=false，slot={snapshot.get('slot')}）；{tool} 拒",
                hint="recovery 的 slot_suffix 不可信；先用 device_status 确认实际启动槽，再决定改槽",
                evidence={"tool": tool, "slot": snapshot.get("slot"), "mode": snapshot.get("mode")},
                level="L0",
                actionable="blocker",
            )

    # ---- 快照新鲜度（§9.3）----
    def is_fresh(self, snapshot: Optional[Dict[str, Any]]) -> bool:
        if snapshot is None:
            return False
        stale = int(self.policy("state.probe.refresh_stale_ms"))
        age = int(self._now() * 1000) - int(snapshot.get("probedAt", 0))
        return age >= 0 and age < stale


def _is_persistent_fstype(fstype: Any) -> bool:
    """/data 等挂载点是否为**持久存储**（§5.5 真挂载的区分依据）。

    tmpfs/ramfs/rootfs 是「影子目录」：会接受一切写入却非持久存储（F19 假阳性）；
    fstype 读不到（none/空）按不持久处理，判不出即不信。
    """
    value = str(fstype or "").strip().lower()
    if value in ("", "none", "unknown"):
        return False
    return value not in _VIRTUAL_FSTYPES


def _first_iface(ifaces: List[Dict[str, Any]], prefixes: Sequence[str]) -> Optional[str]:
    for prefix in prefixes:
        for iface in ifaces:
            if str(iface.get("name", "")).startswith(prefix):
                return iface["name"]
    return None


def _snapshot_summary(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "mode": snapshot.get("mode"),
        "slot": snapshot.get("slot"),
        "slotTrusted": snapshot.get("slotTrusted"),
        "rootLevel": snapshot.get("rootLevel"),
        "data": snapshot.get("data"),
    }
