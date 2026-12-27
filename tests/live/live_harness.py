"""live_harness.py —— 实机回归（live smoke）公共脚手架。

设计要点
========
* **只读探测 + 写工具 dry-run/令牌门断言** 是本套件的全部允许动作。脚手架在
  `invoke()` 里机械强制这一点：拒绝黑名单工具、拒绝任何带 ``confirmToken`` 的调用，
  因此「误传令牌 → 真刷写/真重启」在结构上不可能发生。
* 分层：``L0``（无条件）、``L1``（需设备端辅助脚本 / dry-run 断言）、
  ``L2``（需特定域：fastboot 态 / system 态）。无设备或无对应域 → ``unittest.SkipTest``。
* 入口二选一：
  ``python -m unittest discover -s tests/live`` 或 ``python tests/live/run_smoke.py``。
* 默认单测（``-s tests/unit``）不收集本目录，不受影响。
"""

from __future__ import annotations

import atexit
import os
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# ---- import 路径：src/ 与 tests/live/ 都要能导入（与 tests/unit 同构） ----
_LIVE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _LIVE_DIR.parents[1]
_SRC = _REPO_ROOT / "src"
for _p in (str(_SRC), str(_LIVE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from android_debug_mcp.errors import ErrorCode, MCPError  # noqa: E402
from android_debug_mcp.registry import ToolContext  # noqa: E402

# =====================================================================
# 安全红线（最高优先级）：smoke 允许做什么、绝不能做什么
# =====================================================================
# 绝不允许在 smoke 中出现的工具（真写设备 / 真改变状态）。
FORBIDDEN_TOOLS = frozenset(
    {
        "fastboot_flash",
        "fastboot_backup_partition",
        "fastboot_set_active",
        "recovery_sideload",
        "recovery_input",
        "device_reboot",
        "device_adb_server_restart",
        "edl_upload_firehose",
        "edl_partition_write",
        "edl_erase_partition",
        "edl_backup_full",
        "apps_install",
        "apps_uninstall",
        "files_push",
        "probe_collect",
        "shell_bg_start",
        "shell_stream_start",
        "logs_screenrecord",
        "net_verify",
        "net_capture_start",
        # power_sample 是 L1 写工具，但只写 /tmp 样本文件、非破坏性，放行给 #7 真实设备路径
        # （仍受「禁止携带 confirmToken」全局约束）。
    }
)


class SafetyViolation(AssertionError):
    """smoke 试图执行被禁动作 —— 这是套件自身缺陷，必须立刻暴露。"""


def invoke(tool: str, params: Optional[Dict[str, Any]] = None) -> Any:
    """调用一个工具的 handler，返回 result（成功时）。

    * 命中黑名单工具 → ``SafetyViolation``。
    * 参数里出现 ``confirmToken`` → ``SafetyViolation``（smoke 只做 dry-run/令牌门断言，
      绝不携带令牌真执行）。
    * ``MCPError`` 原样抛出，由调用方断言错误形态。
    """
    if tool in FORBIDDEN_TOOLS:
        raise SafetyViolation(f"smoke 禁止调用工具 {tool}（真写设备）")
    params = dict(params or {})
    if "confirmToken" in params:
        raise SafetyViolation(f"smoke 禁止携带 confirmToken 调用 {tool}（令牌=真执行）")
    registry, ctx = get_context()
    handler = registry.get(tool)
    if handler is None:
        raise SafetyViolation(f"未知工具 {tool}")
    return handler.handler(params, ctx)


def invoke_payload(tool: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """调用工具并返回统一 payload（``{ok, result}`` 或 ``{ok:false, error}``）。

    用于「断言错误形态优雅」这类不关心抛出/返回哪种通道的用例。
    """
    try:
        return {"ok": True, "result": invoke(tool, params)}
    except MCPError as exc:
        return exc.to_payload()


# =====================================================================
# 进程级共享 ctx（build_context 只建一次）
# =====================================================================
_CTX_CACHE: Optional[Tuple[Any, Any]] = None


def get_context() -> Tuple[Any, Any]:
    global _CTX_CACHE
    if _CTX_CACHE is None:
        from android_debug_mcp.server import build_context

        _CTX_CACHE = build_context()
    return _CTX_CACHE


# =====================================================================
# 设备发现（只读：adb devices / fastboot devices）
# =====================================================================
_DEVICE_CACHE: Dict[str, Any] = {}
_FASTBOOT_CACHE: Dict[str, Any] = {}


def adb_device(refresh: bool = False) -> Optional[Dict[str, str]]:
    """只读枚举 adb 域设备（transport.device_inventory），返回首个在线设备或 None。"""
    if refresh or "dev" not in _DEVICE_CACHE:
        _DEVICE_CACHE["dev"] = _adb_device_now()
    return _DEVICE_CACHE["dev"]


def invalidate_device_cache() -> None:
    _DEVICE_CACHE.clear()
    _FASTBOOT_CACHE.clear()


def _transport_gone(exc: MCPError) -> bool:
    return exc.code in (
        ErrorCode.DEVICE_GONE,
        ErrorCode.ADB_OFFLINE,
        ErrorCode.TRANSPORT_RETRY_EXCEEDED,
    )


def _device_really_gone() -> bool:
    """真机确实不在了才降级 SKIP（避免把『工具误报 DEVICE_GONE』也吞成 SKIP）。"""
    invalidate_device_cache()
    if adb_device(refresh=True) is not None:
        return False
    return _fastboot_now() is None


def _adb_device_now() -> Optional[Dict[str, str]]:
    _, ctx = get_context()
    try:
        inv = ctx.transport.device_inventory()
    except Exception:
        return None
    for dev in inv.get("devices") or []:
        state = str(dev.get("state") or dev.get("mode") or "")
        if state in ("device", "recovery", "sideload"):
            return {"serial": str(dev.get("serial")), "mode": state}
        # transport 层给的 mode 字段（system/recovery）
        mode = str(dev.get("mode") or "")
        if mode in ("system", "recovery") and dev.get("serial"):
            return {"serial": str(dev.get("serial")), "mode": mode}
    return None


def device_mode() -> Optional[str]:
    dev = adb_device()
    return dev.get("mode") if dev else None


def device_serial() -> Optional[str]:
    dev = adb_device()
    return dev.get("serial") if dev else None


def fastboot_wait_seconds() -> int:
    raw = os.environ.get("ADM_SMOKE_FASTBOOT_WAIT_S", "40")
    try:
        return max(0, int(raw))
    except ValueError:
        return 40


def fastboot_device(wait_s: Optional[int] = None) -> Optional[str]:
    """找一台 fastboot 态设备；没有则按窗口轮询，超时返回 None（调用方 SKIP）。

    窗口默认 40s（清单 #3：30–40s 窗口，超时即 SKIP）；``ADM_SMOKE_FASTBOOT_WAIT_S``
    或 run_smoke.py ``--fastboot-wait`` 可覆盖（0 = 不等待）。
    """
    if wait_s is None:
        wait_s = fastboot_wait_seconds()
    key = "found"
    if key in _FASTBOOT_CACHE:
        return _FASTBOOT_CACHE[key]
    deadline = time.monotonic() + max(0, wait_s)
    found: Optional[str] = None
    while True:
        found = _fastboot_now()
        if found or time.monotonic() >= deadline:
            break
        time.sleep(1.0)
    _FASTBOOT_CACHE[key] = found
    return found


def _fastboot_now() -> Optional[str]:
    _, ctx = get_context()
    try:
        out = invoke("fastboot_devices")
    except Exception:
        return None
    devices = (out or {}).get("devices") or []
    return str(devices[0]["serial"]) if devices else None


# =====================================================================
# 分层装饰器
# =====================================================================
def layer(name: str) -> Callable:
    """标记用例所属层（L0/L1/L2），并按 ``ADM_SMOKE_LAYER`` 过滤。

    ``ADM_SMOKE_LAYER`` 取值 L0 / L1 / L2 / ALL（默认 ALL），语义是「跑到哪一层」：
    L0 → 只跑 L0；L1 → L0+L1；L2/ALL → 全跑。
    """

    def deco(fn: Callable) -> Callable:
        fn._smoke_layer = name
        return fn

    return deco


def _layer_enabled(name: str) -> bool:
    want = os.environ.get("ADM_SMOKE_LAYER", "ALL").upper()
    order = {"L0": 0, "L1": 1, "L2": 2, "ALL": 3}
    if want not in order:
        want = "ALL"
    return order[name] <= order[want]


def needs_device(fn: Callable) -> Callable:
    """无 adb 设备 → SkipTest（不报错）；跑的过程中真机消失 → 同样 SKIP。"""

    def wrapper(self, *a, **kw):
        if adb_device() is None:
            raise unittest.SkipTest("no adb device (L0 需真实设备路径；无设备 → SKIP)")
        try:
            return fn(self, *a, **kw)
        except MCPError as exc:
            if _transport_gone(exc) and _device_really_gone():
                raise unittest.SkipTest(f"device vanished mid-run ({exc.code.value}) → SKIP") from exc
            raise

    wrapper.__name__ = getattr(fn, "__name__", "test")
    wrapper.__doc__ = fn.__doc__
    wrapper._smoke_layer = getattr(fn, "_smoke_layer", "L0")
    return wrapper


def needs_mode(*modes: str) -> Callable:
    """设备不在指定域 → SkipTest；跑的过程中真机消失 → 同样 SKIP。"""

    def deco(fn: Callable) -> Callable:
        def wrapper(self, *a, **kw):
            cur = device_mode()
            if cur is None:
                raise unittest.SkipTest(f"no adb device (need mode in {modes})")
            if cur not in modes:
                raise unittest.SkipTest(f"mode={cur} not in {modes} → SKIP")
            try:
                return fn(self, *a, **kw)
            except MCPError as exc:
                if _transport_gone(exc) and _device_really_gone():
                    raise unittest.SkipTest(f"device vanished mid-run ({exc.code.value}) → SKIP") from exc
                raise

        wrapper.__name__ = getattr(fn, "__name__", "test")
        wrapper.__doc__ = fn.__doc__
        wrapper._smoke_layer = getattr(fn, "_smoke_layer", "L0")
        return wrapper

    return deco


def needs_fastboot(fn: Callable) -> Callable:
    """需 fastboot 态设备（30–40s 窗口内出现，超时即 SKIP）；中途消失 → SKIP。"""

    def wrapper(self, *a, **kw):
        if fastboot_device() is None:
            raise unittest.SkipTest(
                f"no fastboot device within {fastboot_wait_seconds()}s window → SKIP"
            )
        try:
            return fn(self, *a, **kw)
        except MCPError as exc:
            if _transport_gone(exc) and _device_really_gone():
                raise unittest.SkipTest(f"device vanished mid-run ({exc.code.value}) → SKIP") from exc
            raise

    wrapper.__name__ = getattr(fn, "__name__", "test")
    wrapper.__doc__ = fn.__doc__
    wrapper._smoke_layer = getattr(fn, "_smoke_layer", "L2")
    return wrapper


# =====================================================================
# 断言小工具
# =====================================================================
def assert_structured_error(test: unittest.TestCase, payload: Dict[str, Any], *,
                            codes: Optional[Tuple[str, ...]] = None,
                            require_hint: bool = True,
                            forbid_actionable: Tuple[str, ...] = ()) -> Dict[str, Any]:
    """断言 payload 是优雅的结构化错误（不是裸异常 / 不是静默空成功）。

    ``forbid_actionable``：默认禁止把「缺脚本/缺探针」这类环境问题标成 ``retryable``
    （会诱导上层无脑重试）。
    """
    test.assertFalse(payload.get("ok", True), f"期望失败 payload，实得: {payload}")
    err = payload.get("error")
    test.assertIsInstance(err, dict, f"error 必须是结构化 dict: {payload}")
    code = err.get("code")
    test.assertIsInstance(code, str, f"error.code 必须是字符串: {err}")
    test.assertTrue(bool(code), "error.code 缺失")
    test.assertTrue(err.get("message"), "error.message 缺失")
    if require_hint:
        test.assertTrue(err.get("hint"), f"error.hint 缺失（需可操作指引）: {err}")
    test.assertIn(err.get("actionable"), ("retryable", "needs_confirm", "needs_backup", "blocker"),
                  f"error.actionable 非法: {err}")
    if codes is not None:
        test.assertIn(code, codes, f"error.code={code} 不在期望集合 {codes}: {err}")
    if err.get("actionable") in forbid_actionable:
        test.fail(f"error.actionable={err['actionable']} 不该出现（禁误报可重试）: {err}")
    return err


def assert_graceful(test: unittest.TestCase, fn: Callable[[], Any]) -> Any:
    """跑 fn，允许成功或 MCPError；**绝不允许**裸异常（TypeError 等）逃逸。"""
    try:
        return fn()
    except MCPError:
        raise
    except Exception as exc:  # noqa: BLE001
        test.fail(f"非结构化异常逃逸: {type(exc).__name__}: {exc}")


# =====================================================================
# 待修缺陷台账（结果摘要三桶：通过 / SKIP / 待修缺陷）
# =====================================================================
class PendingDefect(AssertionError):
    """实测发现的、按任务约定『记入报告待修缺陷、不改 src』的行为缺口。"""

    def __init__(self, defect_id: str, detail: str) -> None:
        self.defect_id = defect_id
        self.detail = detail
        super().__init__(f"[待修缺陷 {defect_id}] {detail}")


DEFECTS: List[str] = []


def record_defect(defect_id: str, detail: str) -> None:
    line = f"{defect_id}: {detail}"
    if line not in DEFECTS:
        DEFECTS.append(line)


def check_or_defect(test: unittest.TestCase, cond: bool, defect_id: str, detail: str) -> None:
    """条件满足 → 通过；不满足 → 记入待修缺陷台账并以 ``PendingDefect`` 标记该用例。

    ``ADM_SMOKE_STRICT=1`` 时升级为硬失败（缺陷修好后用于收紧门槛）。
    """
    if cond:
        return
    record_defect(defect_id, detail)
    if os.environ.get("ADM_SMOKE_STRICT") == "1":
        test.fail(f"[待修缺陷 {defect_id}] {detail}")
    raise PendingDefect(defect_id, detail)


@atexit.register
def _print_defects() -> None:
    if DEFECTS:
        sys.stderr.write("\n===== 待修缺陷台账（tests/live）=====\n")
        for line in DEFECTS:
            sys.stderr.write(f"  - {line}\n")
        sys.stderr.write("====================================\n")


# =====================================================================
# 通用基类
# =====================================================================
class LiveSmokeTest(unittest.TestCase):
    """所有 live 用例的基类：默认按层过滤。"""

    _smoke_layer = "L0"

    @classmethod
    def setUpClass(cls) -> None:
        # 逐方法按 _smoke_layer 过滤在 setUp 里做（unittest 没有按方法跳过的钩子）
        pass

    def setUp(self) -> None:
        method = getattr(self, self._testMethodName, None)
        lay = getattr(method, "_smoke_layer", getattr(self, "_smoke_layer", "L0"))
        self._smoke_layer = lay
        if not _layer_enabled(lay):
            raise unittest.SkipTest(f"layer {lay} 未启用（ADM_SMOKE_LAYER={os.environ.get('ADM_SMOKE_LAYER', 'ALL')}）")

    # ---- 便捷封装 ----
    def call(self, tool: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return invoke(tool, params)

    def call_payload(self, tool: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return invoke_payload(tool, params)

    def expect_mcp_error(self, tool: str, params: Optional[Dict[str, Any]] = None) -> MCPError:
        """调用工具并要求抛出 MCPError；返回该错误供断言。"""
        try:
            out = invoke(tool, params)
        except MCPError as exc:
            return exc
        self.fail(f"{tool} 期望 MCPError，实得成功结果: {str(out)[:300]}")
