import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp.errors import (
    ACTIONABLE_VALUES,
    RISK_LEVELS,
    TRANSPORT_LAYER_CODES,
    ErrorCode,
    MCPError,
    ok_payload,
)

EXPECTED = {
    "INVALID_ARG", "STATE_UNKNOWN", "STATE_CHANGED", "WRONG_MODE", "NO_ROOT",
    "DATA_NOT_MOUNTED", "DATA_NOT_WRITABLE", "REDLINE", "PATH_DENIED", "NOT_AUTHORIZED",
    "CONFIRMATION_REQUIRED", "TRANSPORT_RETRY_EXCEEDED", "ADB_OFFLINE", "DEVICE_GONE",
    "PORT_DRIFT", "SHELL_TIMEOUT", "TOOL_MISSING", "CRASH_COUNT_CHANGED", "SCRIPT_SYNTAX",
    "BOOT_IMAGE_INVALID", "BUSINESS_FAILURE", "NOT_IMPLEMENTED", "LEVEL_UPGRADE_REQUIRED",
    "BACKUP_REQUIRED", "EDL_UNAVAILABLE", "UNSUPPORTED", "MULTIPLE_DEVICES",
}


class TestErrorCodeCompleteness(unittest.TestCase):
    def test_enum_matches_spec_table(self):
        self.assertEqual({c.value for c in ErrorCode}, EXPECTED)

    def test_no_extra_codes(self):
        self.assertEqual(len(ErrorCode), len(EXPECTED))


class TestTransportLayerCodes(unittest.TestCase):
    def test_subset(self):
        self.assertTrue(TRANSPORT_LAYER_CODES.issubset({c for c in ErrorCode}))

    def test_exact_members(self):
        self.assertEqual(
            {c.value for c in TRANSPORT_LAYER_CODES},
            {"TRANSPORT_RETRY_EXCEEDED", "ADB_OFFLINE", "DEVICE_GONE", "SHELL_TIMEOUT"},
        )


class TestMCPError(unittest.TestCase):
    def test_fields_present(self):
        e = MCPError("DEVICE_GONE", "msg", hint="h", evidence={"a": 1}, level="L0", actionable="retryable")
        d = e.to_error()
        self.assertEqual(set(d), {"code", "message", "hint", "evidence", "level", "actionable"})
        self.assertEqual(d["code"], "DEVICE_GONE")
        self.assertEqual(d["level"], "L0")

    def test_defaults(self):
        e = MCPError(ErrorCode.TOOL_MISSING, "m")
        self.assertEqual(e.level, "L0")
        self.assertEqual(e.actionable, "retryable")
        self.assertEqual(e.evidence, {})

    def test_transport_exceeded_evidence_fields(self):
        e = MCPError(
            ErrorCode.TRANSPORT_RETRY_EXCEEDED,
            "m",
            evidence={"attempts": 5, "elapsed_ms": 37200, "last_error": "x", "history": []},
        )
        for k in ("attempts", "elapsed_ms", "last_error", "history"):
            self.assertIn(k, e.evidence)

    def test_payload_success(self):
        self.assertEqual(ok_payload({"a": 1}), {"ok": True, "result": {"a": 1}})

    def test_payload_error_structure(self):
        e = MCPError("TOOL_MISSING", "m")
        self.assertEqual(
            e.to_payload(),
            {"ok": False, "error": {"code": "TOOL_MISSING", "message": "m", "hint": "",
                                   "evidence": {}, "level": "L0", "actionable": "retryable"}},
        )

    def test_levels_and_actionables(self):
        self.assertEqual(RISK_LEVELS, ("L0", "L1", "L2", "L3", "L4"))
        self.assertEqual(ACTIONABLE_VALUES, ("retryable", "needs_confirm", "needs_backup", "blocker"))


if __name__ == "__main__":
    unittest.main()
