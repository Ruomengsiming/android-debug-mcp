"""Phase 1 交付文档 · 集成测试（真机只读）。

约定（SPEC §11.7 / 任务约束）：
- 只做**只读**调用：device_status(refresh=true)、device_props(keys=[...])。
- 不碰任何写工具（不刷机 / 不改槽 / 不装卸载 / 不清数据）。
- setUp 里 `adb devices` 检测；无设备（或 adb 不在 PATH）→ `skipTest`（不是失败）。
- 用 ADM_CONFIG_PATH 指向策略 TOML（复用 `android_debug_mcp/data/defaults.toml`），覆盖优先级：env > 包内 defaults.toml > 源码树回退。
- 运行方式（与 tests/unit 一致，无 __init__.py，discover 以本目录为 top-level）：
    python -m unittest discover -s tests/integration
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

# 让 `android_debug_mcp` 可从 src 导入（不依赖外部 PYTHONPATH）。
_REPO = Path(__file__).resolve().parents[2]
_SRC = _REPO / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

# 策略配置文件（覆盖优先级：env ADM_CONFIG_PATH > 包内 defaults.toml > 源码树回退）。
_CONFIG_TOML = _REPO / "src" / "android_debug_mcp" / "data" / "defaults.toml"

# adb devices 中视为「可连接」的状态（transport.py _CONNECTABLE_STATES）。
_CONNECTABLE = ("device", "recovery")


def _find_adb() -> str | None:
    """按 PATH 查找 adb；找不到返回 None。"""
    return shutil.which("adb")


def _detect_connectable() -> list[str]:
    """`adb devices -l` 枚举，返回可连接设备的 serial 列表；异常返回空列表。"""
    adb = _find_adb()
    if not adb:
        return []
    try:
        res = subprocess.run(
            [adb, "devices", "-l"], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if res.returncode != 0:
        return []
    devices: list[str] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1] in _CONNECTABLE:
            devices.append(parts[0])
    return devices


class IntegrationDeviceTest(unittest.TestCase):
    """真机只读集成：detect 到设备才跑，否则 skip（不是失败）。"""

    def setUp(self) -> None:
        # 环境前置：adb 必须在 PATH（否则环境问题 → skip，不当作失败）。
        if not _find_adb():
            self.skipTest("adb 不在 PATH（环境前置缺失）：请安装 platform-tools 并加入 PATH")
        devices = _detect_connectable()
        if not devices:
            self.skipTest("未检测到可连接 adb 设备（device/recovery）：插线并授权后重试")
        if len(devices) > 1:
            # 多设备支持（§3.1）：device_status 未传 serial 会确定性拒（MULTIPLE_DEVICES），
            # 本集成测试按单设备编写（只读，不写设备事实），多设备场景显式 skip。
            self.skipTest(
                "检测到多台可连接设备：device_status 未传 serial 按 §3.1 确定性拒（MULTIPLE_DEVICES）；"
                "本集成测试按单设备编写，请只连一台，或改为显式传 serial"
            )
        self._serial = devices[0]
        # 覆盖优先级演示：env ADM_CONFIG_PATH 指向策略 TOML（复用 defaults.toml）。
        self._old_cfg = os.environ.get("ADM_CONFIG_PATH")
        os.environ["ADM_CONFIG_PATH"] = str(_CONFIG_TOML)

    def tearDown(self) -> None:
        if getattr(self, "_old_cfg", None) is None:
            os.environ.pop("ADM_CONFIG_PATH", None)
        else:
            os.environ["ADM_CONFIG_PATH"] = self._old_cfg

    def _ctx(self):
        from android_debug_mcp import server  # 延迟导入：setUp 检测通过后才加载

        registry, ctx = server.build_context()
        return registry, ctx

    def test_device_status_returns_serial_and_mode(self) -> None:
        """device_status(refresh=true) → 真实返回含非空 serial 与 mode（只读 L0）。"""
        registry, ctx = self._ctx()
        result = registry.get("device_status").handler({"refresh": True}, ctx)
        self.assertIn("serial", result)
        self.assertTrue(result["serial"], "serial 必须非空")
        self.assertEqual(result["serial"], self._serial)
        self.assertIn("mode", result)
        self.assertIn(result["mode"], ("recovery", "system", "unknown"))
        # modeEvidence 必须给出可审计判据（adb transport 原值）。
        self.assertIn("adbTransport", result.get("modeEvidence", {}))

    def test_device_props_reads_model(self) -> None:
        """device_props(keys=['ro.product.model']) → 返回含 ro.product.model（只读 L0）。"""
        registry, ctx = self._ctx()
        result = registry.get("device_props").handler(
            {"keys": ["ro.product.model", "ro.build.type"]}, ctx
        )
        self.assertIn("props", result)
        self.assertIn("ro.product.model", result["props"])
        self.assertTrue(result["props"]["ro.product.model"])


if __name__ == "__main__":
    unittest.main()
