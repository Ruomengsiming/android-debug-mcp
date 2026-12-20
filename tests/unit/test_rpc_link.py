import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "src" / "android_debug_mcp" / "server.py"
PYTHON = os.environ.get("MIMO_PYTHON", sys.executable)


class TestRpcLink(unittest.TestCase):
    """验收门槛：用子进程拉起 server.py，通过 stdio 发 JSON-RPC 三步。

    为确定性 + 不触碰真机（本机 adb 在 PATH 且有 recovery 设备），
    通过 ADM_CONFIG_PATH 把 adb_path 指向不存在的路径 → 恒得 TOOL_MISSING。
    """

    @classmethod
    def setUpClass(cls):
        fd, cls.cfg_path = tempfile.mkstemp(suffix=".toml")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write('adb_path = "C:/definitely/not/here/adb.exe"\n')

    @classmethod
    def tearDownClass(cls):
        if os.path.exists(cls.cfg_path):
            os.unlink(cls.cfg_path)

    def _run(self):
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["ADM_CONFIG_PATH"] = self.cfg_path
        proc = subprocess.Popen(
            [PYTHON, str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(ROOT),
            env=env,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        try:
            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "device_status", "arguments": {}}},
            ]
            for r in reqs:
                proc.stdin.write(json.dumps(r) + "\n")
            proc.stdin.flush()
            proc.stdin.close()
            outs = []
            for line in proc.stdout:
                line = line.strip()
                if line:
                    outs.append(json.loads(line))
            proc.wait(timeout=60)
            return outs, proc.stderr.read()
        finally:
            if proc.poll() is None:
                proc.kill()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None and not stream.closed:
                        stream.close()
                except OSError:
                    pass

    def test_initialize_returns_server_info(self):
        outs, _ = self._run()
        self.assertEqual(outs[0]["id"], 1)
        res = outs[0]["result"]
        self.assertEqual(res["serverInfo"]["name"], "android-debug-mcp")
        self.assertIn("tools", res["capabilities"])
        self.assertIn("protocolVersion", res)

    def test_tools_list_registers_device_status(self):
        outs, _ = self._run()
        tools = outs[1]["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertIn("device_status", names)
        ds = next(t for t in tools if t["name"] == "device_status")
        self.assertEqual(ds["annotations"], {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True})
        self.assertEqual(ds["inputSchema"]["type"], "object")

    def test_tools_call_device_status_missing_adb(self):
        outs, stderr = self._run()
        self.assertEqual(outs[2]["id"], 3)
        result = outs[2]["result"]
        self.assertTrue(result.get("isError"))
        text = json.loads(result["content"][0]["text"])
        self.assertFalse(text["ok"])
        err = text["error"]
        self.assertEqual(err["code"], "TOOL_MISSING")
        self.assertIn("adb", err["message"], "message 必须指名真因")
        self.assertIn("adb_path", err["hint"], "hint 必须可行动")
        self.assertIsInstance(err["evidence"], dict)
        self.assertIn("searched", err["evidence"], "evidence 必须带搜过路径")
        self.assertEqual(err["level"], "L0")
        self.assertEqual(err["actionable"], "retryable")
        self.assertEqual(stderr, "", "服务不得向 stderr 写裸异常")


if __name__ == "__main__":
    unittest.main()
