"""颜色编码实证测试（真机，两设备）：走真实 MCP 工具链 capture 每台 recovery 设备的帧。

对每台设备：
  1. probe_push（dry-run → confirmToken → execute）把 drmscreen64 推到 /tmp。
  2. recovery_screenshot 截图 → PNG（工具已按 probe.frame_layout=rgbx 转换）。
  3. 从该 PNG 派生“bgrx 假设”版本（R↔B 互换），用于判定哪一解释与真机一致。
输出 per-device 的 {png_path, layout_rgbx, layout_bgrx, dims, pixelFormat, frameLayout}。
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = str(ROOT / "src")
# 探针二进制新规范位置（随 wheel 自包含于包内 data/probes/）。
PROBE_BIN = Path(SRC) / "android_debug_mcp" / "data" / "probes" / "drmscreen64"
OUT_DIR = Path(__file__).resolve().parent

proc = subprocess.Popen(
    [sys.executable, "-m", "android_debug_mcp.server"],
    cwd=SRC,
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, encoding="utf-8", bufsize=1,
)
_id = 0


def call(method, params=None):
    global _id
    _id += 1
    rid = _id
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    if not line:
        err = proc.stderr.read()
        raise RuntimeError(f"server died on {method}: {err[:300]}")
    return json.loads(line)


def body(result):
    return json.loads(result["content"][0]["text"])


call("initialize", {"protocolVersion": "2025-03-26", "clientInfo": {"name": "color-test", "version": "0"}})
r = call("tools/list")
tools = r["result"]["tools"]
names = {t["name"] for t in tools}
print(f"TOOLS total={len(tools)} recovery_screenshot={'recovery_screenshot' in names} probe_push={'probe_push' in names}")

r = call("tools/call", {"name": "device_list", "arguments": {}})
devs = body(r["result"]).get("result", {}).get("devices", [])
recs = [d for d in devs if d.get("mode") == "recovery"]
print("devices:", json.dumps(devs, ensure_ascii=False))
if not recs:
    print("NO_RECOVERY_DEVICE")
    proc.kill()
    sys.exit(1)

results = {}
for idx, d in enumerate(recs, 1):
    serial = d.get("serial")
    print(f"\n===== device {serial} =====")
    # probe_push: dry-run → token → execute
    r = call("tools/call", {"name": "probe_push", "arguments": {"localBinary": str(PROBE_BIN), "serial": serial}})
    b = body(r["result"])
    br = b.get("result", {})
    if not b.get("ok") or not br.get("confirm_required"):
        print(f"  probe_push dry-run FAILED: {json.dumps(b, ensure_ascii=False)[:200]}")
        continue
    tok = br.get("confirmToken")
    r = call("tools/call", {"name": "probe_push", "arguments": {"localBinary": str(PROBE_BIN), "confirmToken": tok, "serial": serial}})
    b = body(r["result"])
    print(f"  probe_push executed ok={b.get('ok')} remote={b.get('result', {}).get('remotePath')} err={b.get('error')}")
    # recovery_screenshot（生成文件名用序号，不写序列号；序列号只在运行时打印，不入库）
    png_path = OUT_DIR / f"color_{idx}.png"
    r = call("tools/call", {"name": "recovery_screenshot", "arguments": {"pullLocal": str(png_path), "serial": serial}})
    b = body(r["result"])
    rs = b.get("result", {})
    print(f"  recovery_screenshot ok={b.get('ok')} channel={rs.get('channel')} dims={rs.get('width')}x{rs.get('height')} "
          f"pixelFormat={rs.get('pixelFormat')} frameLayout={rs.get('frameLayout')} err={b.get('error')}")
    results[serial] = {
        "png": str(png_path),
        "ok": bool(b.get("ok")),
        "pixelFormat": rs.get("pixelFormat"),
        "frameLayout": rs.get("frameLayout"),
        "dims": (rs.get("width"), rs.get("height")),
        "channel": rs.get("channel"),
        "cleanup": rs.get("remoteCleanupOk"),
    }

proc.stdin.close()
try:
    proc.wait(timeout=5)
except subprocess.TimeoutExpired:
    proc.kill()
print("\nCAPTURE_DONE")
print(json.dumps(results, ensure_ascii=False, indent=2))
