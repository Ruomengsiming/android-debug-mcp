"""传输层（§13 transport.py）：设备发现、重连、指数退避+抖动、预算超限抛结构化异常。

原则（§6）：重连只发生在传输层；业务层刻意不自动重试（§7）。重连成功后必须重新判别状态。
所有阈值来自 §4.1（max_attempts=5、budget_ms=60000、jitter=0.2），不散落字面量。
"""

from __future__ import annotations

import os
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import exec as execmod
from .errors import ErrorCode, MCPError

# adb devices 中视为「可连接」的状态（其余如 offline/unauthorized 由 §6.1 处理）
_CONNECTABLE_STATES = ("device", "recovery")

# adb devices 状态 → §5.2 mode（device→system、recovery→recovery、fastboot→fastboot、其余→unknown）。
_MODE_BY_STATE = {"device": "system", "recovery": "recovery", "fastboot": "fastboot"}

# C 诊断：Windows 设备管理器（USB 枚举层）仍见设备、adb devices 却列不出 → 多半是 adb server 半死
# （5037 的 transport 表丢失/卡住），不是设备掉了。附在 DEVICE_GONE / RETRY_EXCEEDED 的 hint 末尾。
_SERVER_WEDGE_HINT = (
    "；若 Windows 设备管理器仍显示设备而 adb devices 列不出 → 多半是 adb server 半死："
    "用 device_adb_server_restart（L2，需确认）重启 adb server 后再试"
)


def mode_from_state(state: Any) -> str:
    """adb 传输状态 → §5.2 mode；未知状态 → unknown（绝不猜）。"""
    return _MODE_BY_STATE.get(str(state or "").strip().lower(), "unknown")


@dataclass
class AdbDevice:
    serial: str
    state: str
    extra: Dict[str, str] = field(default_factory=dict)


def compute_backoff_delay(
    base_ms: float,
    max_ms: float,
    multiplier: float,
    jitter: float,
    attempts: int,
    rng: Callable[[float, float], float] = random.uniform,
) -> float:
    """§6.2：delay = min(base * mult^attempts, max) * (1 + uniform(-jitter, +jitter))。

    抖动必须有（防多客户端/多设备同步共振）。rng 可注入以便测试抖动边界。
    """
    raw = min(float(base_ms) * (float(multiplier) ** attempts), float(max_ms))
    return max(raw * (1.0 + rng(-jitter, jitter)), 0.0)


class Transport:
    """设备发现与有界重连（§6）。"""

    def __init__(self, config: Any) -> None:
        self._cfg = config
        self._adb_path: Optional[str] = None
        self._adb_resolved = False

    # ---- 策略读取（禁止字面量阈值/次数/路径） ----
    def policy(self, key: str) -> Any:
        return self._cfg.get_policy(key)

    # ---- 工具路径解析 ----
    def _resolve_adb(self) -> str:
        if self._adb_resolved:
            if self._adb_path is None:
                raise self._tool_missing_error()
            return self._adb_path
        configured = self.policy("adb_path")
        self._adb_path = execmod.find_command(str(configured))
        self._adb_resolved = True
        if self._adb_path is None:
            raise self._tool_missing_error()
        return self._adb_path

    def _tool_missing_error(self) -> MCPError:
        return MCPError(
            ErrorCode.TOOL_MISSING,
            "主机上找不到 adb",
            hint="把 adb 所在目录加入 PATH 或设置配置项 adb_path",
            evidence={
                "searched": execmod.searched_paths(),
                "configured": str(self.policy("adb_path")),
                "pathext": os.environ.get("PATHEXT", ""),
            },
            level="L0",
            actionable="retryable",
        )

    # ---- 传输层动作（§6.1 白名单） ----
    def _run_adb(self, args: Sequence[str], *, timeout_ms: Optional[int] = None) -> execmod.ExecResult:
        adb = self._resolve_adb()
        if timeout_ms is None:
            timeout_ms = int(self.policy("transport.adb_connect_timeout_ms"))
        return execmod.run_host([adb, *[str(a) for a in args]], timeout_ms=timeout_ms)

    # ---- 工具层复用入口（state/tools 不再各自实现重连/超时；§13 分层） ----
    def adb_path(self) -> str:
        """解析并返回 adb 可执行路径（TOOL_MISSING 由 _resolve_adb 抛出）。"""
        return self._resolve_adb()

    def run_adb(self, args: Sequence[str], *, timeout_ms: Optional[int] = None) -> execmod.ExecResult:
        """主机侧 adb 参数数组调用（shell=False），供 tools/ 做只读/推送/拉取。"""
        return self._run_adb(args, timeout_ms=timeout_ms)

    def restart_adb_server(self) -> Dict[str, Any]:
        """重启主机侧 adb server（kill-server → start-server）。

        全局副作用：kill-server 会断开**所有** adb 客户端连接（其它终端 / IDE / scrcpy）。
        因此只由 device_adb_server_restart（L2 确认令牌）调用，绝不自动触发。
        返回 {"kill": ExecResult, "start": ExecResult}；退出码由调用方判定（不在此重试）。
        """
        timeout_ms = int(self.policy("transport.adb_connect_timeout_ms"))
        kill = self._run_adb(["kill-server"], timeout_ms=timeout_ms)
        start = self._run_adb(["start-server"], timeout_ms=timeout_ms)
        return {"kill": kill, "start": start}

    def push(self, serial: str, local: str, remote: str, *, timeout_ms: Optional[int] = None) -> execmod.ExecResult:
        adb = self._resolve_adb()
        if timeout_ms is None:
            timeout_ms = int(self.policy("transport.adb_connect_timeout_ms"))
        return execmod.push_script(adb, serial, local, remote, timeout_ms=timeout_ms)

    def pull(self, serial: str, remote: str, local: str, *, timeout_ms: Optional[int] = None) -> execmod.ExecResult:
        adb = self._resolve_adb()
        if timeout_ms is None:
            timeout_ms = int(self.policy("transport.adb_connect_timeout_ms"))
        return execmod.run_host([adb, "-s", serial, "pull", str(remote), str(local)], timeout_ms=timeout_ms)

    def run_remote_script(
        self,
        serial: str,
        remote_path: str,
        args: Optional[Sequence[str]] = None,
        *,
        timeout_ms: Optional[int] = None,
    ) -> execmod.ExecResult:
        adb = self._resolve_adb()
        if timeout_ms is None:
            timeout_ms = int(self.policy("transport.shell_timeout_ms"))
        return execmod.run_remote_script(adb, serial, remote_path, args, timeout_ms=timeout_ms)

    def discover_devices(self) -> List[AdbDevice]:
        """`adb devices -l` 解析。返回主机可见的全部 adb 设备（含 offline/unauthorized）。"""
        res = self._run_adb(["devices", "-l"])
        devices: List[AdbDevice] = []
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            extra: Dict[str, str] = {}
            for kv in parts[2:]:
                if ":" in kv:
                    key, value = kv.split(":", 1)
                    extra[key] = value
            devices.append(AdbDevice(serial=serial, state=state, extra=extra))
        return devices

    def _sleep(self, delay_ms: float) -> None:
        time.sleep(delay_ms / 1000.0)

    def _over_budget(self, t0: float, budget_ms: int) -> bool:
        return (time.monotonic() - t0) * 1000.0 >= budget_ms

    def _gone_after_backoff(self, serial: Optional[str] = None) -> bool:
        """退避后轻量存在性检查（§6.2）。adb 抖动（异常）→ 视为仍可能在场，不判 GONE。

        指定 serial 时只检查该序列号是否仍在可连接状态（否则按「无任何可连接设备」判断）。
        """
        try:
            devices = self.discover_devices()
        except MCPError:
            return False
        present = [d for d in devices if d.state in _CONNECTABLE_STATES]
        if serial:
            return not any(d.serial == serial for d in present)
        return not present

    def _select_target_device(
        self, devices: List[AdbDevice], target: str
    ) -> Optional[AdbDevice]:
        """在可连接设备中按目标序列号选中；不在场 → None。"""
        return next((d for d in devices if d.state in _CONNECTABLE_STATES and d.serial == target), None)

    # ---- 状态快照（§5.1；本轮为传输层可确定字段，完整探测由 state.py 后续阶段补齐） ----
    def _build_snapshot(self, device: AdbDevice, all_devices: List[AdbDevice]) -> Dict[str, Any]:
        transport = device.state
        mode = mode_from_state(transport)
        return {
            "mode": mode,
            "serial": device.serial,
            "modeEvidence": {
                "adbTransport": transport,
                "idUid": None,
                "debuggable": None,
                "recoveryBin": None,
                "fastbootSerial": None,
                "edlUsb": None,
            },
            "slot": "unknown",
            "slotTrusted": False,
            "rootLevel": "unknown",
            "data": {"mounted": None, "writable": None, "decrypted": None, "localTmpReady": None},
            "network": {"ifaces": [], "defaultRoutes": [], "wifiIface": None, "cellIface": None},
            "props": {},
            "probedAt": int(time.time() * 1000),
            "staleAfterMs": int(self.policy("state.probe.refresh_stale_ms")),
        }

    # ---- 设备解析（多设备确定性选目标；绝不静默猜） ----
    def configured_serial(self) -> str:
        """配置期望序列号（device.expected_serial，空串=未指定）。"""
        return str(self.policy("device.expected_serial") or "").strip()

    def resolve_serial(self, serial: Optional[str] = None, *, devices: Optional[List[AdbDevice]] = None) -> str:
        """中心化设备解析（§2 设计）：返回应作用的设备序列号。

        优先级：显式 `serial` > 配置 `device.expected_serial`（非空）> 恰好一台可连接 >
        多台可连接且未指定 → `MULTIPLE_DEVICES`（确定性拒绝，绝不静默猜第一台）。
        显式/配置指定的序列号不在场（未连接/离线/未授权）→ `DEVICE_GONE`。
        """
        target = str(serial).strip() if serial else ""
        if devices is None:
            devices = self.discover_devices()
        if not target:
            target = self.configured_serial()
        if target:
            if self._select_target_device(devices, target) is None:
                raise self._device_gone_error(0, [], serial=target, seen=[d.serial for d in devices])
            return target
        present = [d for d in devices if d.state in _CONNECTABLE_STATES]
        if len(present) == 1:
            return present[0].serial
        if not present:
            raise self._device_gone_error(0, [])
        raise self._multiple_devices_error(present)

    def device_inventory(self) -> Dict[str, Any]:
        """`adb devices -l` 全量枚举（含 offline/unauthorized）+ 目标选择信息。

        返回 {devices, connectableCount, targetSerial, ambiguous}；`targetSerial` 为
        resolve_serial 缺省（无显式 serial）会选中的序列号；`ambiguous` = 多台且未指定。
        纯枚举工具：即使无可连接设备也完整返回（不抛 DEVICE_GONE）。
        """
        devices = self.discover_devices()
        present = [d for d in devices if d.state in _CONNECTABLE_STATES]
        target_serial: Optional[str] = None
        ambiguous = False
        try:
            target_serial = self.resolve_serial(None, devices=devices)
        except MCPError as exc:
            if exc.code is ErrorCode.MULTIPLE_DEVICES:
                ambiguous = True
            # DEVICE_GONE（无可连接设备）→ targetSerial=None，枚举仍完整返回。
        entries: List[Dict[str, Any]] = []
        for d in devices:
            entry: Dict[str, Any] = {"serial": d.serial, "state": d.state, "mode": mode_from_state(d.state)}
            if "model" in d.extra:
                entry["model"] = d.extra["model"]
            entries.append(entry)
        return {
            "devices": entries,
            "connectableCount": len(present),
            "targetSerial": target_serial,
            "ambiguous": ambiguous,
        }

    def device_status(self, serial: Optional[str] = None) -> Dict[str, Any]:
        """§6.2 有界重连后返回状态快照。

        无 adb → TOOL_MISSING；无设备/指定 serial 不在场 → DEVICE_GONE（退避后仍不见）；
        多台可连接且未指定 → MULTIPLE_DEVICES（确定性拒绝）；
        尝试/预算超限 → TRANSPORT_RETRY_EXCEEDED（§7.1 结构化异常）。
        """
        self._resolve_adb()
        max_attempts = int(self.policy("transport.max_attempts"))
        budget_ms = int(self.policy("transport.budget_ms"))
        base_ms = int(self.policy("transport.backoff_base_ms"))
        max_backoff_ms = int(self.policy("transport.backoff_max_ms"))
        multiplier = float(self.policy("transport.backoff_multiplier"))
        jitter = float(self.policy("transport.backoff_jitter"))

        t0 = time.monotonic()
        executed = 0
        history: List[Dict[str, Any]] = []
        last_error = ""
        target = str(serial).strip() if serial else self.configured_serial()

        while executed < max_attempts:
            try:
                devices = self.discover_devices()
            except MCPError as exc:
                last_error = exc.message
                history.append({"at": executed, "err": last_error})
                executed += 1
                if self._over_budget(t0, budget_ms) or executed >= max_attempts:
                    break
                self._sleep(compute_backoff_delay(base_ms, max_backoff_ms, multiplier, jitter, executed - 1))
                if self._gone_after_backoff(target):
                    raise self._device_gone_error(executed, history, serial=target)
                continue

            present = [d for d in devices if d.state in _CONNECTABLE_STATES]
            if target:
                chosen = self._select_target_device(devices, target)
                if chosen is not None:
                    return self._build_snapshot(chosen, devices)
                last_error = f"指定的序列号 {target} 不在可连接状态（{'/'.join(_CONNECTABLE_STATES)}）"
                history.append({"at": executed, "err": last_error, "seen": [d.serial for d in devices]})
                executed += 1
                if self._over_budget(t0, budget_ms) or executed >= max_attempts:
                    raise self._device_gone_error(executed, history, serial=target, seen=[d.serial for d in devices])
                self._sleep(compute_backoff_delay(base_ms, max_backoff_ms, multiplier, jitter, executed - 1))
                if self._gone_after_backoff(target):
                    raise self._device_gone_error(executed, history, serial=target)
                continue

            if len(present) == 1:
                return self._build_snapshot(present[0], devices)
            if len(present) == 0:
                last_error = f"枚举到 {len(devices)} 台设备，无处于可连接状态（{'/'.join(_CONNECTABLE_STATES)}）"
                history.append({"at": executed, "err": last_error, "states": [d.state for d in devices]})
                executed += 1
                if self._over_budget(t0, budget_ms) or executed >= max_attempts:
                    break
                self._sleep(compute_backoff_delay(base_ms, max_backoff_ms, multiplier, jitter, executed - 1))
                if self._gone_after_backoff(target):
                    raise self._device_gone_error(executed, history)
                continue
            # 多台可连接且未指定 → 确定性拒绝（绝不静默猜第一台）。
            raise self._multiple_devices_error(present)

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        raise MCPError(
            ErrorCode.TRANSPORT_RETRY_EXCEEDED,
            f"adb 传输层 {executed} 次尝试耗尽（{elapsed_ms / 1000.0:.1f}s），最后一步：{last_error or '未知'}",
            hint="检查 USB 线与授权；adb server version 是否匹配；设备是否离线/未解锁" + _SERVER_WEDGE_HINT,
            evidence={
                "attempts": executed,
                "elapsed_ms": elapsed_ms,
                "last_error": last_error,
                "history": history,
                "budget_ms": budget_ms,
            },
            level="L0",
            actionable="retryable",
        )

    def _device_gone_error(
        self,
        attempts: int,
        history: List[Dict[str, Any]],
        *,
        serial: str = "",
        seen: Optional[List[str]] = None,
    ) -> MCPError:
        evidence: Dict[str, Any] = {"attempts": attempts, "history": history}
        if serial:
            message = f"指定的序列号 {serial} 不在 adb devices -l（未连接/离线/未授权）"
            hint = (
                "先 device_list 查看在场设备与状态；确认该序列号已连接且非 offline/unauthorized；"
                "设备可能在 fastboot/EDL 态，试 fastboot_devices / edl_detect"
                + _SERVER_WEDGE_HINT
            )
            evidence["serial"] = serial
            evidence["seen"] = list(seen or [])
            return MCPError(ErrorCode.DEVICE_GONE, message, hint=hint, evidence=evidence, level="L0", actionable="retryable")
        return MCPError(
            ErrorCode.DEVICE_GONE,
            f"设备不可达/已消失（尝试 {attempts} 次后仍未枚举到可连接设备）",
            hint=(
                "检查 USB 连接与授权；如设备 offline/unauthorized 请先处理授权；"
                "设备可能在 fastboot/EDL 态，试 fastboot_devices / edl_detect"
                + _SERVER_WEDGE_HINT
            ),
            evidence=evidence,
            level="L0",
            actionable="retryable",
        )

    def _multiple_devices_error(self, present: List[AdbDevice]) -> MCPError:
        serials = [d.serial for d in present]
        return MCPError(
            ErrorCode.MULTIPLE_DEVICES,
            f"检测到 {len(serials)} 台可连接设备，无法确定目标（未指定 serial，device.expected_serial 也为空）",
            hint="先 device_list 查看，再指定 serial 参数，或设置 device.expected_serial",
            evidence={"serials": serials},
            level="L0",
            actionable="blocker",
        )
