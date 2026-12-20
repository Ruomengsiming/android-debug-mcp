import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import exec as execmod
from android_debug_mcp.errors import ErrorCode, MCPError

PY = sys.executable


class TestNormalizeLf(unittest.TestCase):
    def test_crlf_to_lf(self):
        self.assertEqual(execmod.normalize_lf("a\r\nb\r\n"), "a\nb\n")

    def test_cr_to_lf(self):
        self.assertEqual(execmod.normalize_lf("a\rb\rc"), "a\nb\nc")

    def test_mixed(self):
        self.assertEqual(execmod.normalize_lf("x\r\ny\rz\n"), "x\ny\nz\n")

    def test_unchanged(self):
        self.assertEqual(execmod.normalize_lf("no cr\n"), "no cr\n")
        self.assertEqual(execmod.normalize_lf(""), "")


class TestRunHost(unittest.TestCase):
    def test_arg_array_no_shell_splicing(self):
        # 若命令被拼进 shell 字符串，`|`/`$` 会被解释；参数数组必须原样传递。
        r = execmod.run_host([PY, "-c", "import sys; print(sys.argv[1])", "a|b$c"], timeout_ms=10000)
        self.assertEqual(r.exit_code, 0)
        self.assertEqual(r.stdout.strip(), "a|b$c")

    def test_exit_code_propagated(self):
        r = execmod.run_host([PY, "-c", "import sys; sys.exit(3)"], timeout_ms=10000)
        self.assertEqual(r.exit_code, 3)

    def test_timeout_raises_shell_timeout(self):
        with self.assertRaises(MCPError) as cm:
            execmod.run_host([PY, "-c", "import time; time.sleep(5)"], timeout_ms=200)
        self.assertEqual(cm.exception.code, ErrorCode.SHELL_TIMEOUT)


class TestStageScript(unittest.TestCase):
    def test_staged_script_is_lf(self):
        path = execmod.stage_script("echo a\r\necho b\r\n")
        try:
            with open(path, "r", encoding="utf-8", newline="") as f:
                content = f.read()
            self.assertNotIn("\r", content)
            self.assertEqual(content, "echo a\necho b\n")
        finally:
            os.unlink(path)


class TestBackgroundJob(unittest.TestCase):
    def test_poll_then_cancel(self):
        out = tempfile.mktemp(suffix=".log")
        job = execmod.start_background([PY, "-c", "import time; time.sleep(30)"], output_path=out)
        try:
            st = job.poll()
            self.assertTrue(st["running"])
            self.assertTrue(st["done"] is False)
            self.assertTrue(job.cancel("TERM"))
            end = time.time() + 5
            while job.poll()["running"] and time.time() < end:
                time.sleep(0.05)
            self.assertTrue(job.poll()["done"])
        finally:
            if job.poll()["running"]:
                job.cancel("KILL")
            if os.path.exists(out):
                os.unlink(out)


if __name__ == "__main__":
    unittest.main()
