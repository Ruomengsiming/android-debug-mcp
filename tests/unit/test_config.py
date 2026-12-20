import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config


class TestConfigReadsDefaults(unittest.TestCase):
    def setUp(self):
        config.reset()

    def test_transport_keys(self):
        self.assertEqual(config.get_policy("transport.max_attempts"), 5)
        self.assertEqual(config.get_policy("transport.budget_ms"), 60000)
        self.assertEqual(config.get_policy("transport.backoff_base_ms"), 1000)
        self.assertEqual(config.get_policy("transport.backoff_max_ms"), 30000)
        self.assertEqual(config.get_policy("transport.backoff_multiplier"), 2.0)
        self.assertEqual(config.get_policy("transport.backoff_jitter"), 0.2)
        self.assertEqual(config.get_policy("transport.adb_connect_timeout_ms"), 15000)
        self.assertEqual(config.get_policy("transport.shell_timeout_ms"), 210000)
        self.assertEqual(config.get_policy("transport.shell_hard_cap_ms"), 220000)
        self.assertEqual(config.get_policy("transport.poll_interval_ms"), 2000)
        self.assertEqual(config.get_policy("transport.poll_max_wait_ms"), 3600000)
        self.assertIs(config.get_policy("transport.reconnect_state_reprobe"), True)

    def test_state_keys(self):
        self.assertEqual(config.get_policy("state.probe.timeout_ms"), 20000)
        self.assertEqual(config.get_policy("state.probe.refresh_stale_ms"), 3000)
        self.assertIs(config.get_policy("state.probe.require_known"), True)
        self.assertEqual(config.get_policy("state.probe.sideload"), "unknown")

    def test_write_security_keys(self):
        self.assertIs(config.get_policy("write.default_dry_run"), True)
        self.assertEqual(config.get_policy("write.confirm_token_ttl_ms"), 60000)
        self.assertIn("bootloader", config.get_policy("security.forbidden_partitions"))
        self.assertNotIn("vbmeta", config.get_policy("security.allowed_partitions"))
        self.assertIn("boot", config.get_policy("security.allowed_partitions"))
        self.assertIs(config.get_policy("security.allow_bootloader_flash"), False)
        self.assertEqual(config.get_policy("security.forbidden_fastboot_sub"), ["erase", "format", "oem"])
        self.assertIs(config.get_policy("security.allow_block_direct_write"), False)
        self.assertIs(config.get_policy("security.confirm_pm_clear"), True)
        self.assertIs(config.get_policy("security.deny_rm_rf_root"), True)
        self.assertIn("/data/local/tmp", config.get_policy("security.path_whitelist"))
        self.assertIs(config.get_policy("security.allow_set_active"), False)
        self.assertIs(config.get_policy("security.l4_hard_switch"), False)
        self.assertEqual(config.get_policy("edl.firehose_path"), "")
        self.assertEqual(config.get_policy("edl.auth_file"), "")
        self.assertEqual(config.get_policy("edl.backup_dir"), "./edl-backups")

    def test_net_keys(self):
        self.assertEqual(config.get_policy("net.verify.icmp_target"), "223.5.5.5")
        self.assertEqual(config.get_policy("net.verify.icmp_count"), 5)
        self.assertEqual(config.get_policy("net.verify.accept_loss_percent"), 0)
        self.assertEqual(config.get_policy("net.metric.wifi"), 0)
        self.assertEqual(config.get_policy("net.metric.cell"), 30000)
        self.assertIs(config.get_policy("net.counter_is_evidence"), False)

    def test_tool_keys(self):
        self.assertEqual(config.get_policy("adb_path"), "adb")
        self.assertEqual(config.get_policy("fastboot_path"), "fastboot")
        self.assertEqual(config.get_policy("device.expected_serial"), "")

    def test_probe_keys(self):
        self.assertEqual(config.get_policy("probe.remote_tmp_dir"), "/tmp")
        self.assertEqual(config.get_policy("probe.remote_binary"), "drmscreen64")
        self.assertEqual(config.get_policy("probe.frame_layout"), "rgbx")


class TestConfigSetPolicy(unittest.TestCase):
    def setUp(self):
        config.reset()

    def test_set_and_get_modifiable(self):
        config.set_policy("transport.max_attempts", 7)
        self.assertEqual(config.get_policy("transport.max_attempts"), 7)
        config.set_policy("security.allowed_partitions", ["boot"])
        self.assertEqual(config.get_policy("security.allowed_partitions"), ["boot"])

    def test_not_modifiable_rejected(self):
        for k in (
            "transport.shell_hard_cap_ms",
            "transport.reconnect_state_reprobe",
            "state.probe.require_known",
            "state.probe.sideload",
            "write.default_dry_run",
            "security.deny_rm_rf_root",
            "security.l4_hard_switch",
            "edl.auth_file",
            "net.counter_is_evidence",
        ):
            with self.subTest(key=k):
                with self.assertRaises(config.PolicyError):
                    config.set_policy(k, "changed")
                self.assertFalse(config.is_modifiable(k))

    def test_unknown_key_rejected(self):
        with self.assertRaises(config.PolicyError):
            config.set_policy("nope.nope", 1)
        with self.assertRaises(config.PolicyError):
            config.get_policy("nope.nope")


class TestConfigLoadCustomPath(unittest.TestCase):
    def setUp(self):
        config.reset()

    def tearDown(self):
        config.reset()

    def test_load_from_path(self):
        fd, path = tempfile.mkstemp(suffix=".toml")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("[transport]\nmax_attempts = 9\n")
            config.load(path)
            self.assertEqual(config.get_policy("transport.max_attempts"), 9)
        finally:
            if os.path.exists(path):
                os.unlink(path)


if __name__ == "__main__":
    unittest.main()
