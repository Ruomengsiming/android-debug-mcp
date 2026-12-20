import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.transport import AdbDevice, Transport, compute_backoff_delay


class StubConfig:
    def __init__(self, **overrides):
        self.o = overrides

    def get_policy(self, key):
        if key in self.o:
            return self.o[key]
        return config.get_policy(key)


class FakeTransport(Transport):
    """覆盖 discover/sleep：discover 依次返回预设结果，sleep 记录延迟（不真睡）。"""

    def __init__(self, cfg, outcomes):
        super().__init__(cfg)
        self._adb_path = "adb"
        self._adb_resolved = True
        self.outcomes = list(outcomes)
        self.sleeps = []

    def discover_devices(self):
        if not self.outcomes:
            raise MCPError(ErrorCode.BUSINESS_FAILURE, "out of outcomes")
        kind, val = self.outcomes.pop(0)
        if kind == "raise":
            raise val
        return val

    def _sleep(self, delay_ms):
        self.sleeps.append(delay_ms)


BASE_CFG = {
    "transport.max_attempts": 5,
    "transport.budget_ms": 60000,
    "transport.backoff_base_ms": 1000,
    "transport.backoff_max_ms": 30000,
    "transport.backoff_multiplier": 2.0,
    "transport.backoff_jitter": 0.0,
    "transport.adb_connect_timeout_ms": 15000,
    "state.probe.refresh_stale_ms": 3000,
}


class TestBackoffDelay(unittest.TestCase):
    def test_exponential_sequence(self):
        self.assertEqual(compute_backoff_delay(1000, 30000, 2.0, 0.0, 0), 1000.0)
        self.assertEqual(compute_backoff_delay(1000, 30000, 2.0, 0.0, 1), 2000.0)
        self.assertEqual(compute_backoff_delay(1000, 30000, 2.0, 0.0, 3), 8000.0)

    def test_capped_at_max(self):
        for n in (5, 6, 10):
            self.assertEqual(compute_backoff_delay(1000, 30000, 2.0, 0.0, n), 30000.0)

    def test_jitter_bounds(self):
        base, mx, mult, j = 1000, 30000, 2.0, 0.2
        for attempt in range(5):
            raw = min(base * mult ** attempt, mx)
            lo = compute_backoff_delay(base, mx, mult, j, attempt, rng=lambda a, b: -j)
            hi = compute_backoff_delay(base, mx, mult, j, attempt, rng=lambda a, b: j)
            self.assertAlmostEqual(lo, raw * (1 - j), places=6)
            self.assertAlmostEqual(hi, raw * (1 + j), places=6)
            self.assertGreaterEqual(lo, 0)

    def test_jitter_never_negative(self):
        # 真实随机：必须始终在 [raw*(1-j), raw*(1+j)] 内
        for _ in range(50):
            d = compute_backoff_delay(1000, 30000, 2.0, 0.2, 1)
            self.assertGreaterEqual(d, 2000 * 0.8 - 1e-6)
            self.assertLessEqual(d, 2000 * 1.2 + 1e-6)


class TestRetryExceeded(unittest.TestCase):
    def test_exhausts_max_attempts(self):
        cfg = StubConfig(**BASE_CFG)
        outcomes = [("raise", MCPError(ErrorCode.SHELL_TIMEOUT, "x"))] * 9
        t = FakeTransport(cfg, outcomes)
        with self.assertRaises(MCPError) as cm:
            t.device_status()
        e = cm.exception
        self.assertEqual(e.code, ErrorCode.TRANSPORT_RETRY_EXCEEDED)
        self.assertEqual(e.evidence["attempts"], 5)
        self.assertIn("last_error", e.evidence)
        self.assertIn("history", e.evidence)
        # 退避序列（jitter=0）：base*2^0 .. base*2^3
        self.assertEqual(t.sleeps, [1000.0, 2000.0, 4000.0, 8000.0])

    def test_budget_overrun_throws(self):
        cfg = StubConfig(**dict(BASE_CFG, **{"transport.budget_ms": 0, "transport.backoff_base_ms": 1}))
        t = FakeTransport(cfg, [("raise", MCPError(ErrorCode.SHELL_TIMEOUT, "x"))] * 2)
        with self.assertRaises(MCPError) as cm:
            t.device_status()
        e = cm.exception
        self.assertEqual(e.code, ErrorCode.TRANSPORT_RETRY_EXCEEDED)
        self.assertEqual(e.evidence["attempts"], 1)
        self.assertGreaterEqual(e.evidence["elapsed_ms"], 0)


class TestDeviceGone(unittest.TestCase):
    def test_no_device(self):
        cfg = StubConfig(**dict(BASE_CFG, **{"transport.backoff_base_ms": 1, "transport.backoff_max_ms": 10}))
        t = FakeTransport(cfg, [("devices", []), ("devices", [])])
        with self.assertRaises(MCPError) as cm:
            t.device_status()
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)
        self.assertIn("attempts", cm.exception.evidence)


class TestToolMissing(unittest.TestCase):
    def test_adb_absent(self):
        cfg = StubConfig(**dict(BASE_CFG, adb_path="C:/definitely/not/here/adb.exe"))
        t = Transport(cfg)
        with self.assertRaises(MCPError) as cm:
            t.device_status()
        e = cm.exception
        self.assertEqual(e.code, ErrorCode.TOOL_MISSING)
        self.assertIn("searched", e.evidence)
        self.assertTrue(e.message)
        self.assertTrue(e.hint)


class TestSnapshotBuild(unittest.TestCase):
    def test_recovery_transport(self):
        cfg = StubConfig(**BASE_CFG)
        t = FakeTransport(cfg, [("devices", [AdbDevice("S1", "recovery")])])
        snap = t.device_status()
        self.assertEqual(snap["mode"], "recovery")
        self.assertEqual(snap["modeEvidence"]["adbTransport"], "recovery")
        self.assertEqual(snap["serial"], "S1")
        self.assertEqual(snap["slot"], "unknown")
        self.assertEqual(snap["rootLevel"], "unknown")
        self.assertIn("probedAt", snap)
        self.assertIn("staleAfterMs", snap)

    def test_system_transport(self):
        cfg = StubConfig(**BASE_CFG)
        t = FakeTransport(cfg, [("devices", [AdbDevice("S2", "device")])])
        snap = t.device_status()
        self.assertEqual(snap["mode"], "system")


class TestMultiDevice(unittest.TestCase):
    """§2 设计：中心化 resolve_serial 的 a–e 优先级。"""

    def test_multiple_connectable_no_serial_raises(self):
        cfg = StubConfig(**BASE_CFG)
        t = FakeTransport(cfg, [("devices", [AdbDevice("A", "device"), AdbDevice("B", "recovery")])])
        with self.assertRaises(MCPError) as cm:
            t.device_status()
        self.assertEqual(cm.exception.code, ErrorCode.MULTIPLE_DEVICES)
        self.assertEqual(cm.exception.actionable, "blocker")
        self.assertIn("serials", cm.exception.evidence)

    def test_single_connectable_auto_selects(self):
        cfg = StubConfig(**BASE_CFG)
        t = FakeTransport(cfg, [("devices", [AdbDevice("A", "device"), AdbDevice("B", "offline")])])
        snap = t.device_status()
        self.assertEqual(snap["serial"], "A")

    def test_explicit_serial_selects(self):
        cfg = StubConfig(**BASE_CFG)
        t = FakeTransport(cfg, [("devices", [AdbDevice("A", "device"), AdbDevice("B", "recovery")])])
        snap = t.device_status(serial="B")
        self.assertEqual(snap["serial"], "B")

    def test_explicit_serial_absent_device_gone(self):
        cfg = StubConfig(**BASE_CFG)
        t = FakeTransport(cfg, [("devices", [AdbDevice("A", "device")]), ("devices", [AdbDevice("A", "device")])])
        with self.assertRaises(MCPError) as cm:
            t.device_status(serial="NOPE")
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)
        self.assertEqual(cm.exception.evidence.get("serial"), "NOPE")

    def test_expected_serial_used_when_set(self):
        cfg = StubConfig(**dict(BASE_CFG, **{"device.expected_serial": "B"}))
        t = FakeTransport(cfg, [("devices", [AdbDevice("A", "device"), AdbDevice("B", "recovery")])])
        snap = t.device_status()
        self.assertEqual(snap["serial"], "B")

    def test_expected_serial_not_present_device_gone(self):
        cfg = StubConfig(**dict(BASE_CFG, **{"device.expected_serial": "C"}))
        t = FakeTransport(cfg, [("devices", [AdbDevice("A", "device")]), ("devices", [AdbDevice("A", "device")])])
        with self.assertRaises(MCPError) as cm:
            t.device_status()
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)

    def test_inventory_ambiguous_multi(self):
        cfg = StubConfig(**BASE_CFG)
        t = FakeTransport(cfg, [("devices", [AdbDevice("A", "device"), AdbDevice("B", "recovery")])])
        inv = t.device_inventory()
        self.assertTrue(inv["ambiguous"])
        self.assertEqual(inv["connectableCount"], 2)
        self.assertIsNone(inv["targetSerial"])
        self.assertEqual(len(inv["devices"]), 2)

    def test_inventory_single_not_ambiguous(self):
        cfg = StubConfig(**BASE_CFG)
        t = FakeTransport(cfg, [("devices", [AdbDevice("A", "device")])])
        inv = t.device_inventory()
        self.assertFalse(inv["ambiguous"])
        self.assertEqual(inv["targetSerial"], "A")


if __name__ == "__main__":
    unittest.main()
