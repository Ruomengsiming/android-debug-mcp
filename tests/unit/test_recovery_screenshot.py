"""test_recovery_screenshot.py —— recovery_screenshot 与 probe_* 工具族单测（stdlib unittest）。

用注入的假 transport / 假 exec / 假 config，**本机无设备时直接跑通**。覆盖：
- mode 分派：system→screencap、recovery→探针、fastboot/edl/unknown→WRONG_MODE。
- fb_id 重枚举：parse_probe_output 每次从新 stdout 选当前活动 fb（TWRP 会重提交 → fb_id 变化）。
- pitch/行补齐：raw_to_png 按 pitch 去 padding、按 probe.frame_layout 重排通道、max_width 等比缩放。
- 错误码路径：UNSUPPORTED（读回未全成功）、TOOL_MISSING（探针未就位）、NOT_AUTHORIZED（令牌）。
- probe_push 确认令牌 + 默认 dry-run（闸三）。
"""

import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from android_debug_mcp import config as configmod
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.exec import ExecResult
from android_debug_mcp.policy import PolicyEngine
from android_debug_mcp.registry import ToolContext
from android_debug_mcp.tools import fastboot, probe

# 探针二进制新规范位置（随 wheel 自包含于包内 data/probes/）。
_PROBE_BIN_PATH = (
    Path(__file__).resolve().parents[2] / "src" / "android_debug_mcp" / "data" / "probes" / "drmscreen64"
)

# ---- 真实设备证据（probes/device_run.txt 的 stdout 元数据） ----
REAL_STDOUT = """[layout] sizeof fb_cmd2=104 card_res=64 crtc=104 get_plane=32 plane_res=16 connector=80 modeinfo=68 prime=12 dumb=32
[open /dev/dri/card0] OK fd=3
[getversion] OK v1.4.0 name='msm_drm' date='20130625'
[getcap] PRIME=0x3
[getcap] DUMB=0x1
[setcap] UNIVERSAL_PLANES OK
[getresources] counts: fbs=0 crtcs=2 conns=2 encoders=2 range=0x0..16384x8640
  crtc id=132 fb_id=59 mode_valid=1 x=0 y=0 gamma=0 mode=1080x2400@120 flags=0x40000000
  crtc id=193 fb_id=0 mode_valid=0 x=0 y=0 gamma=0 mode=0x0@0 flags=0x0
[getplaneres] OK count_planes=16
  plane[0] id=63 crtc_id=132 fb_id=59 possible=0x3 formats=48
  plane[1..15] id=83..129 crtc_id=0 fb_id=0 (inactive)
[fb2#59] GETFB2(fb=59) FAIL errno=22 (Invalid argument)
[legacy GETFB fb=59] OK: w=1080 h=2400 pitch=4352 bpp=32 depth=24 handle=1
[legacy->PRIME fb=59] fd=4
[legacy->PRIME fb=59] mmap OK size=10444800 map=0x739ed9d000
    hex[0..256]: f3f3f3fff3f3f3ff...
    stats: samples=10444806 distinct_bytes=256 min=0 max=255 zero_frac=0.001 off_frac=0.079
[dump] wrote 10444800 bytes to /data/local/tmp/frame.raw
VERDICT: DONE (see per-fb GETFB2/PRIME/mmap results; caller decides READBACK_OK vs READBACK_FAILED/UNSUPPORTED)
"""

# 一个可重复的帧：1080×2400 pitch=4352 bpp=32，浅灰背景 + 少量黑像素（模拟真实"文字"内容）
FRAME_W, FRAME_H, FRAME_PITCH = 1080, 2400, 4352
FRAME_BYTES = bytearray(FRAME_PITCH * FRAME_H)
for y in range(FRAME_H):
    base = y * FRAME_PITCH
    for x in range(FRAME_W):
        off = base + x * 4
        FRAME_BYTES[off] = 0xF3      # R
        FRAME_BYTES[off + 1] = 0xF3  # G
        FRAME_BYTES[off + 2] = 0xF3  # B
        FRAME_BYTES[off + 3] = 0xFF  # X
for k in range(0, 600, 3):          # 第 1 行插入黑"文字"像素（首行保持浅灰背景）
    off = FRAME_PITCH + k * 4
    FRAME_BYTES[off] = 0x00
    FRAME_BYTES[off + 1] = 0x00
    FRAME_BYTES[off + 2] = 0x00
    FRAME_BYTES[off + 3] = 0xFF
FRAME_RAW = bytes(FRAME_BYTES)

# ---- skyward_capture 通道夹具（证据：probes/skyward_capture_findings.md，已去敏化） ----
# auto 模式下检测不可用：子命令不存在 → 退出码非 0（真机为 2）。
DETECT_UNAVAILABLE = ExecResult(2, "", "error: unrecognized subcommand 'capture'")
# capture 自报 stdout（形如 `<OUT>/cap-000.rgba 1080x2400 in 48 ms`），非硬编码尺寸。
SKY_STDOUT = "/tmp/.adm_sky_cap_0a1b2c3d/cap-000.rgba 1080x2400 in 48 ms\n"
SKY_W, SKY_H = 1080, 2400
# 一帧 raw RGBA（无文件头、无行 padding）：pitch = width*4 = 4320。
SKY_FRAME_RAW = bytearray([0xF3, 0xF3, 0xF3, 0xFF] * (SKY_W * SKY_H))
for k in range(0, 600, 4):  # 第 1 行插一段黑"文字"像素（使内容非均匀，模拟真实界面）
    off = SKY_W * 4 + k
    SKY_FRAME_RAW[off] = 0x00
    SKY_FRAME_RAW[off + 1] = 0x00
    SKY_FRAME_RAW[off + 2] = 0x00
SKY_FRAME_RAW = bytes(SKY_FRAME_RAW)


class FakeConfig:
    """配置桩：覆盖指定键，其余回退 config 模块默认值。"""

    def __init__(self, **overrides):
        self._o = overrides

    def get_policy(self, key):
        if key in self._o:
            return self._o[key]
        bare = key.split(".")[-1]
        if bare in self._o:
            return self._o[bare]
        return configmod.get_policy(key)


class FakeExec:
    """stage_script 落盘真实临时文件（其余 exec 方法由 handler 复用 transport）。"""

    def __init__(self):
        self.staged = []

    def stage_script(self, content, *, suffix=".sh"):
        fd, path = tempfile.mkstemp(prefix="adm_test_", suffix=suffix)
        os.close(fd)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        self.staged.append(path)
        return path


class FakeTransport:
    """注入的假传输：device_status / run_adb / pull / push / run_remote_script 全部可编程。"""

    def __init__(self, *, mode="system", serial="S1", status_error=None,
                 run_results=None, pull_results=None, push_results=None, pull_bytes=None):
        self._mode = mode
        self._serial = serial
        self._status_error = status_error
        self.run_results = list(run_results or [])
        self.pull_results = list(pull_results or [])
        self.push_results = list(push_results or [])
        self.pull_bytes = pull_bytes
        self.calls = []

    def device_status(self, serial=None):
        if self._status_error is not None:
            raise self._status_error
        return {"mode": self._mode, "serial": self._serial,
                "modeEvidence": {"adbTransport": self._mode},
                "slot": "unknown", "rootLevel": "unknown"}

    def run_adb(self, args, *, timeout_ms=None):
        self.calls.append(("run_adb", list(args)))
        return self.run_results.pop(0) if self.run_results else ExecResult(0, "", "")

    def run_remote_script(self, serial, remote_path, args=None, *, timeout_ms=None):
        self.calls.append(("run_remote_script", serial, remote_path, list(args or [])))
        return self.run_results.pop(0) if self.run_results else ExecResult(0, "", "")

    def pull(self, serial, remote, local, *, timeout_ms=None):
        self.calls.append(("pull", serial, remote, local))
        if self.pull_bytes is not None:
            with open(local, "wb") as handle:
                handle.write(self.pull_bytes)
        return self.pull_results.pop(0) if self.pull_results else ExecResult(0, "", "")

    def push(self, serial, local, remote, *, timeout_ms=None):
        self.calls.append(("push", serial, local, remote))
        return self.push_results.pop(0) if self.push_results else ExecResult(0, "", "")


def make_ctx(transport=None, cfg=None, policy=None, state=None):
    cfg = cfg or FakeConfig()
    return ToolContext(
        config=cfg,
        transport=transport or FakeTransport(),
        exec=FakeExec(),
        state=state,
        policy=policy,
    )


def make_policy(cfg=None):
    return PolicyEngine(cfg or FakeConfig())


def _tiny_png():
    """2×2 纯色 PNG（内存序 R,G,B,X → 纯红），供 pull 后的尺寸读取。"""
    raw = bytes([255, 0, 0, 255] * 4)  # R=255,G=0,B=0,X=255
    return probe.raw_to_png(raw, 2, 2, 8, 32)


def _frame_out_path(t):
    """recovery 截图链路中传给探针的帧落盘路径（argv 数组，绝不拼 shell 串）。

    仅匹配探针输出（`*.raw`），避免误匹配 skyward_capture 通道的检测（`capture --help`）
    与输出目录（`mkdir -p`）等其它 shell 调用。
    """
    for c in t.calls:
        if c[0] == "run_adb":
            args = c[1]
            if args[2:3] == ["shell"] and args[3] != "rm" and str(args[4]).endswith(".raw"):
                return args[4]
    return None


def _rm_calls(t):
    """recovery 截图链路中 `rm -f <path>` 的 argv（绝不拼 shell 串）。"""
    out = []
    for c in t.calls:
        if c[0] == "run_adb":
            args = c[1]
            if args[2:4] == ["shell", "rm"] and args[4] == "-f":
                out.append(args)
    return out


class TestParseProbeOutput(unittest.TestCase):
    def test_real_evidence_parses(self):
        meta = probe.parse_probe_output(REAL_STDOUT)
        self.assertTrue(meta["readback_ok"])
        c = meta["candidate"]
        self.assertEqual(c["fb_id"], 59)
        self.assertEqual((c["width"], c["height"], c["pitch"]), (1080, 2400, 4352))
        self.assertEqual(c["bpp"], 32)
        self.assertTrue(c["mmap_ok"])
        self.assertEqual(c["mmap_size"], 10444800)
        self.assertEqual(c["dump_bytes"], 10444800)
        self.assertEqual(c["dump_path"], "/data/local/tmp/frame.raw")
        self.assertTrue(c["getfb2_fail"])

    def test_fb_id_reenumeration_picks_active(self):
        """fb_id 不稳定（TWRP 重提交）：两次运行分别返回 59 与 205，各自解析出当前活动 fb。"""
        out_a = REAL_STDOUT
        out_b = REAL_STDOUT.replace(
            "crtc id=132 fb_id=59 mode_valid=1", "crtc id=132 fb_id=205 mode_valid=1"
        ).replace(
            "plane[0] id=63 crtc_id=132 fb_id=59", "plane[0] id=63 crtc_id=132 fb_id=205"
        ).replace("[fb2#59]", "[fb2#205]").replace("GETFB2(fb=59)", "GETFB2(fb=205)").replace(
            "GETFB fb=59", "GETFB fb=205"
        ).replace("[legacy->PRIME fb=59]", "[legacy->PRIME fb=205]")
        meta_a = probe.parse_probe_output(out_a)
        meta_b = probe.parse_probe_output(out_b)
        self.assertEqual(meta_a["candidate"]["fb_id"], 59)
        self.assertEqual(meta_b["candidate"]["fb_id"], 205)
        self.assertEqual(meta_a["candidate"]["width"], 1080)

    def test_no_readback_returns_none(self):
        out = (
            "[fb2#59] GETFB2(fb=59) FAIL errno=22 (Invalid argument)\n"
            "[legacy GETFB fb=59] FAIL errno=22 (Invalid argument)\n"
            "VERDICT: DONE\n"
        )
        meta = probe.parse_probe_output(out)
        self.assertFalse(meta["readback_ok"])
        self.assertIsNone(meta["candidate"])

    def test_getfb2_success_still_uses_legacy_candidate(self):
        """GETFB2 成功（旁路探测）但 legacy 成功 dump → 仍以 legacy 为准。"""
        out = REAL_STDOUT.replace(
            "[fb2#59] GETFB2(fb=59) FAIL errno=22 (Invalid argument)",
            "[fb2#59] GETFB2(fb=59) OK: w=1080 h=2400 fmt=XRGB8888 h0=1 pitch0=4352 off0=0",
        )
        meta = probe.parse_probe_output(out)
        c = meta["candidate"]
        self.assertEqual(c["fb_id"], 59)
        self.assertEqual(c["dump_bytes"], 10444800)


class TestRawToPng(unittest.TestCase):
    def test_strips_pitch_padding(self):
        """pitch=4352 > 1080×4=4320：每行 32 字节补齐被去掉；PNG 尺寸与内容正确。"""
        png = probe.raw_to_png(FRAME_RAW, FRAME_W, FRAME_H, FRAME_PITCH, 32)
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        import struct
        self.assertEqual(struct.unpack(">II", png[16:24]), (FRAME_W, FRAME_H))
        # 首个像素：B=0xF3,G=0xF3,R=0xF3 → RGB(243,243,243)
        self.assertEqual(_first_pixel_rgb(png), (0xF3, 0xF3, 0xF3))

    def test_pixel_order_rgbx_default(self):
        """默认 frame_layout=rgbx（内存序 R,G,B,X）：R=255,G=0,B=0 → RGB(255,0,0)。"""
        raw = bytes([255, 0, 0, 255])  # 单像素
        png = probe.raw_to_png(raw, 1, 1, 4, 32)
        import struct
        self.assertEqual(struct.unpack(">II", png[16:24]), (1, 1))
        # 解析 IDAT 首个像素
        pixel = _first_pixel_rgb(png)
        self.assertEqual(pixel, (255, 0, 0))

    def test_pixel_order_bgrx_alternative(self):
        """frame_layout=bgrx（内存序 B,G,R,X）：B=0,G=0,R=255 → RGB(255,0,0)（可切换备选）。"""
        raw = bytes([0, 0, 255, 255])
        png = probe.raw_to_png(raw, 1, 1, 4, 32, frame_layout="bgrx")
        pixel = _first_pixel_rgb(png)
        self.assertEqual(pixel, (255, 0, 0))

    def test_unknown_frame_layout_rejected(self):
        with self.assertRaises(ValueError):
            probe.raw_to_png(bytes([255, 0, 0, 255]), 1, 1, 4, 32, frame_layout="nope")

    def test_insufficient_data_rejected(self):
        with self.assertRaises(ValueError):
            probe.raw_to_png(b"\x00" * 100, 1080, 2400, 4352, 32)

    def test_bad_geometry_rejected(self):
        with self.assertRaises(ValueError):
            probe.raw_to_png(b"", 0, 2400, 4352, 32)

    def test_max_width_scaling(self):
        png = probe.raw_to_png(FRAME_RAW, FRAME_W, FRAME_H, FRAME_PITCH, 32, max_width=540)
        import struct
        self.assertEqual(struct.unpack(">II", png[16:24]), (540, 1200))

    def test_content_not_uniform(self):
        """真实帧转换后像素有多样性（非全黑/全白/常量）——不产出空白图。"""
        png = probe.raw_to_png(FRAME_RAW, FRAME_W, FRAME_H, FRAME_PITCH, 32)
        vals = set()
        row_scan = _decode_scanlines(png, FRAME_W, 64)
        for r in range(64):
            base = r * (1 + FRAME_W * 3)
            row = row_scan[base + 1:base + 1 + FRAME_W * 3]  # 跳过每行 filter 字节
            for i in range(0, len(row), 3):
                vals.add((row[i], row[i + 1], row[i + 2]))
        self.assertGreater(len(vals), 1)


def _first_pixel_rgb(png):
    scan = _decode_scanlines(png, 1, 1)
    return (scan[1], scan[2], scan[3])


def _decode_scanlines(png, width, rows):
    import struct
    import zlib
    off = 8
    idat = b""
    while off < len(png):
        ln = struct.unpack(">I", png[off:off + 4])[0]
        ctype = png[off + 4:off + 8]
        if ctype == b"IDAT":
            idat += png[off + 8:off + 8 + ln]
        off += 12 + ln
    raw = zlib.decompress(idat)
    row = 1 + width * 3
    return raw[:row * rows]


class TestRecoveryScreenshotDispatch(unittest.TestCase):
    def test_system_mode_uses_screencap(self):
        t = FakeTransport(mode="system", run_results=[ExecResult(0, "", "")], pull_bytes=_tiny_png())
        ctx = make_ctx(transport=t)
        result = fastboot.recovery_screenshot({}, ctx)
        self.assertEqual(result["channel"], "screencap")
        self.assertFalse(result["verified"])
        self.assertEqual((result["width"], result["height"]), (2, 2))
        self.assertTrue(os.path.exists(result["localPath"]))
        self.assertTrue(any(c[0] == "run_adb" and "screencap" in c[1] for c in t.calls))

    def test_recovery_mode_uses_drm_probe(self):
        t = FakeTransport(
            mode="recovery",
            run_results=[
                ExecResult(0, "", ""),                                  # 检测前 ln -sf
                DETECT_UNAVAILABLE,                                  # 内置子命令检测（不可用→回退）
                ExecResult(0, "exists=1\nexec=1\nuname_m=aarch64\n", ""),  # present check
                ExecResult(0, REAL_STDOUT, ""),                              # probe run
            ],
            pull_bytes=FRAME_RAW,
        )
        ctx = make_ctx(transport=t)
        result = fastboot.recovery_screenshot({}, ctx)
        self.assertEqual(result["channel"], "drm_probe")
        self.assertFalse(result["verified"])
        self.assertEqual(result["fbId"], 59)
        self.assertEqual(result["pitch"], 4352)
        self.assertEqual(result["pixelFormat"], "RGBX8888")
        self.assertEqual(result["frameLayout"], "rgbx")
        self.assertEqual((result["width"], result["height"]), (1080, 2400))
        self.assertEqual(result["frame"]["depth"], 24)

    def test_recovery_mode_missing_probe_tool_missing(self):
        t = FakeTransport(
            mode="recovery",
            run_results=[
                ExecResult(0, "", ""),  # 检测前 ln -sf
                DETECT_UNAVAILABLE,
                ExecResult(0, "exists=0\nexec=0\nuname_m=aarch64\n", ""),
            ],
        )
        ctx = make_ctx(transport=t)
        with self.assertRaises(MCPError) as cm:
            fastboot.recovery_screenshot({}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.TOOL_MISSING)

    def test_unknown_mode_rejected(self):
        t = FakeTransport(mode="unknown")
        ctx = make_ctx(transport=t)
        with self.assertRaises(MCPError) as cm:
            fastboot.recovery_screenshot({}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.WRONG_MODE)

    def test_device_gone_maps_to_wrong_mode(self):
        t = FakeTransport(status_error=MCPError(ErrorCode.DEVICE_GONE, "device gone"))
        ctx = make_ctx(transport=t)
        with self.assertRaises(MCPError) as cm:
            fastboot.recovery_screenshot({}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.WRONG_MODE)
        self.assertIn("adb", cm.exception.hint)

    def test_probe_readback_fail_unsupported(self):
        fail_stdout = (
            "[fb2#59] GETFB2(fb=59) FAIL errno=22 (Invalid argument)\n"
            "[legacy GETFB fb=59] FAIL errno=22 (Invalid argument)\n"
            "VERDICT: DONE\n"
        )
        t = FakeTransport(
            mode="recovery",
            run_results=[
                ExecResult(0, "", ""),  # 检测前 ln -sf
                DETECT_UNAVAILABLE,
                ExecResult(0, "exists=1\nexec=1\nuname_m=aarch64\n", ""),
                ExecResult(0, fail_stdout, ""),
            ],
        )
        ctx = make_ctx(transport=t)
        with self.assertRaises(MCPError) as cm:
            fastboot.recovery_screenshot({}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.UNSUPPORTED)


class _RefuseDataState:
    """状态桩：任何 /data 可写性判定都拒绝（模拟 /data 未挂载/不可写）。

    记录 `require_data_writable` 是否被触碰，用于证明 recovery 截屏链路不依赖 /data。
    """

    def __init__(self):
        self.require_calls = []

    def require_data_writable(self, snapshot, tool):
        self.require_calls.append(tool)
        raise MCPError(
            ErrorCode.DATA_NOT_MOUNTED, "/data 未挂载", level="L0", actionable="blocker"
        )

    def snapshot(self, serial=None, *, refresh=False, for_write=False):
        return {"mode": "recovery", "serial": "S1"}


class TestRecoveryFrameToTmp(unittest.TestCase):
    """recovery 截屏帧默认落到设备侧 /tmp（不依赖 /data 挂载）+ pull 后尽力清理。"""

    def _ctx(self, *, run_results=None, state=None):
        t = FakeTransport(
            mode="recovery",
            run_results=run_results or [
                ExecResult(0, "", ""),                                          # 检测前 ln -sf
                DETECT_UNAVAILABLE,                                          # 内置子命令检测
                ExecResult(0, "exists=1\nexec=1\nuname_m=aarch64\n", ""),  # present check
                ExecResult(0, REAL_STDOUT, ""),                              # probe run
            ],
            pull_bytes=FRAME_RAW,
        )
        return t, make_ctx(transport=t, state=state)

    def test_frame_lands_in_tmp(self):
        """帧输出路径默认在 /tmp（隐藏点文件命名保持 .adm_frame_<uuid>.raw）。"""
        t, ctx = self._ctx()
        result = fastboot.recovery_screenshot({}, ctx)
        remote_out = _frame_out_path(t)
        self.assertTrue(remote_out.startswith("/tmp/.adm_frame_"))
        self.assertTrue(remote_out.endswith(".raw"))
        self.assertEqual(result["remoteTmp"], remote_out)
        self.assertEqual(result["channel"], "drm_probe")
        self.assertEqual(result["fbId"], 59)

    def test_data_not_mounted_does_not_block(self):
        """/data 未挂载/不可写（require_data_writable 会拒）不影响 recovery 截屏成功。"""
        state = _RefuseDataState()
        t, ctx = self._ctx(state=state)
        result = fastboot.recovery_screenshot({}, ctx)
        self.assertTrue(os.path.exists(result["localPath"]))
        self.assertGreater(result["bytes"], 0)
        self.assertFalse(state.require_calls)

    def test_cleanup_called_after_pull(self):
        """成功 pull 后尽力删除设备侧临时帧（argv 数组 `rm -f`，不拼 shell 串）。"""
        t, ctx = self._ctx()
        result = fastboot.recovery_screenshot({}, ctx)
        rms = _rm_calls(t)
        self.assertEqual(len(rms), 1)
        self.assertEqual(rms[0], ["-s", "S1", "shell", "rm", "-f", result["remoteTmp"]])
        self.assertTrue(result["remoteCleanupOk"])

    def test_cleanup_failure_does_not_fail_screenshot(self):
        """清理失败仅记录，不把成功结果改成错误。"""
        t, ctx = self._ctx(run_results=[
            ExecResult(0, "", ""),  # 检测前 ln -sf
            DETECT_UNAVAILABLE,
            ExecResult(0, "exists=1\nexec=1\nuname_m=aarch64\n", ""),
            ExecResult(0, REAL_STDOUT, ""),
            ExecResult(1, "", "rm: applet not found"),
        ])
        result = fastboot.recovery_screenshot({}, ctx)
        self.assertFalse(result["remoteCleanupOk"])
        self.assertTrue(os.path.exists(result["localPath"]))
        self.assertEqual(result["bytes"], os.path.getsize(result["localPath"]))
        self.assertEqual(result["fbId"], 59)

    def test_probe_push_default_remote_is_tmp(self):
        """probe_push 默认 remotePath 指向 /tmp（与帧同目录，链路一致）。"""
        t = FakeTransport(mode="recovery")
        ctx = make_ctx(transport=t, policy=make_policy())
        binary = str(_PROBE_BIN_PATH)
        plan = probe.probe_push({"localBinary": binary}, ctx)
        self.assertEqual(plan["would_run"]["remotePath"], "/tmp/drmscreen64")
        self.assertFalse(any(c[0] == "push" for c in t.calls))

    def test_probe_push_default_tmp_skips_data_gate(self):
        """默认落盘 /tmp 不经 require_data_writable（/data 门限只约束显式 /data 路径）。"""
        state = _RefuseDataState()
        t = FakeTransport(mode="recovery")
        policy = make_policy()
        ctx = make_ctx(transport=t, policy=policy, state=state)
        binary = str(_PROBE_BIN_PATH)
        plan = probe.probe_push({"localBinary": binary}, ctx)
        token = plan["confirmToken"]
        result = probe.probe_push({"localBinary": binary, "confirmToken": token}, ctx)
        self.assertEqual(result["remotePath"], "/tmp/drmscreen64")
        self.assertFalse(state.require_calls)


class TestProbeStatus(unittest.TestCase):
    def test_status_reports_present_and_arch(self):
        t = FakeTransport(
            mode="recovery",
            run_results=[ExecResult(0, "exists=1\nexec=1\nuname_m=aarch64\n", "")],
        )
        ctx = make_ctx(transport=t)
        result = probe.probe_status({}, ctx)
        self.assertTrue(result["present"]["drmscreen"])
        self.assertTrue(result["local"]["elf"])
        self.assertEqual(result["local"]["arch"], "arm64")
        self.assertEqual(result["device"]["uname_m"], "aarch64")
        self.assertTrue(result["archMatch"])


class TestProbePushGate(unittest.TestCase):
    def test_dry_run_returns_plan_no_push(self):
        t = FakeTransport(mode="recovery")
        ctx = make_ctx(transport=t, policy=make_policy())
        result = probe.probe_push(
            {"localBinary": str(_PROBE_BIN_PATH)}, ctx
        )
        self.assertFalse(result["executed"])
        self.assertTrue(result["confirm_required"])
        self.assertIn("confirmToken", result)
        self.assertFalse(any(c[0] == "push" for c in t.calls))

    def test_execute_with_token_pushes(self):
        t = FakeTransport(mode="recovery")
        policy = make_policy()
        ctx = make_ctx(transport=t, policy=policy)
        binary = str(_PROBE_BIN_PATH)
        plan = probe.probe_push({"localBinary": binary}, ctx)
        token = plan["confirmToken"]
        result = probe.probe_push({"localBinary": binary, "confirmToken": token}, ctx)
        self.assertEqual(result["remotePath"], "/tmp/drmscreen64")
        self.assertIn("sha256", result)
        self.assertTrue(any(c[0] == "push" for c in t.calls))

    def test_invalid_token_rejected(self):
        t = FakeTransport(mode="recovery")
        ctx = make_ctx(transport=t, policy=make_policy())
        binary = str(_PROBE_BIN_PATH)
        with self.assertRaises(MCPError) as cm:
            probe.probe_push({"localBinary": binary, "confirmToken": "deadbeef"}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.NOT_AUTHORIZED)

    def test_missing_local_binary(self):
        ctx = make_ctx(transport=FakeTransport(mode="recovery"))
        with self.assertRaises(MCPError) as cm:
            probe.probe_push({"localBinary": "C:/definitely/not/here.bin"}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)

    def test_bad_mode(self):
        ctx = make_ctx(transport=FakeTransport(mode="recovery"))
        binary = str(_PROBE_BIN_PATH)
        with self.assertRaises(MCPError) as cm:
            probe.probe_push({"localBinary": binary, "mode": "999"}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)


class TestProbeCollect(unittest.TestCase):
    def test_collect_runs_capture(self):
        t = FakeTransport(
            mode="recovery",
            run_results=[
                ExecResult(0, REAL_STDOUT, ""),
            ],
            pull_bytes=FRAME_RAW,
        )
        ctx = make_ctx(transport=t, policy=make_policy())
        result = probe.probe_collect({"remotePath": "/data/local/tmp/drmscreen64"}, ctx)
        self.assertEqual(result["exitCode"], 0)
        self.assertEqual(result["channel"], "drm_probe")
        self.assertEqual(result["fbId"], 59)
        self.assertEqual(result["pixelFormat"], "RGBX8888")
        self.assertEqual(result["frameLayout"], "rgbx")
        self.assertIn("stdout", result)
        self.assertTrue(os.path.exists(result["localPath"]))

    def test_frame_layout_threads_from_config(self):
        """probe.frame_layout 从配置流进 capture_drm_frame（不是写死的常量）。"""
        t = FakeTransport(
            mode="recovery",
            run_results=[ExecResult(0, REAL_STDOUT, "")],
            pull_bytes=FRAME_RAW,
        )
        ctx = make_ctx(transport=t, cfg=FakeConfig(**{"probe.frame_layout": "bgrx"}))
        result = probe.capture_drm_frame(ctx, "S1", probe_binary="/tmp/drmscreen64")
        self.assertEqual(result["frameLayout"], "bgrx")
        self.assertEqual(result["pixelFormat"], "BGRX8888")
        self.assertTrue(os.path.exists(result["localPath"]))


class TestSkywardCapture(unittest.TestCase):
    """skyward_capture 通道：stdout 解析 / 检测 / 分派 / 错误路径 / 端到端。"""

    # ---- ① stdout 解析（含/不含、异常） ----

    def test_frame_parse(self):
        """从 capture 自报 stdout 解析落盘路径与尺寸（不硬编码 1080x2400）。"""
        frame = fastboot._skyward_frame_parse(SKY_STDOUT, "cap-")
        self.assertEqual(frame["remote"], "/tmp/.adm_sky_cap_0a1b2c3d/cap-000.rgba")
        self.assertEqual((frame["width"], frame["height"]), (SKY_W, SKY_H))

    def test_frame_parse_increment_index(self):
        """cap- 索引递增（cap-007）与不同尺寸都能解析。"""
        frame = fastboot._skyward_frame_parse("/tmp/x/cap-007.rgba 1440x3200 in 61 ms\n", "cap-")
        self.assertEqual(frame["remote"], "/tmp/x/cap-007.rgba")
        self.assertEqual((frame["width"], frame["height"]), (1440, 3200))

    def test_frame_parse_no_match_returns_none(self):
        """解析不到 → None（调用方 UNSUPPORTED，绝不编造尺寸）。"""
        for out in ("", "error: capture failed\n", "/tmp/x/cap-000.rgba 1080x2400\n",
                    "cap-000.rgba 1080x2400 in 48 ms\n"):
            with self.subTest(out=out):
                self.assertIsNone(fastboot._skyward_frame_parse(out, "cap-"))

    def test_frame_parse_respects_configured_prefix(self):
        """frame_prefix 来自配置（非写死 `cap-`）：自定义前缀可解析，且不误配其它前缀。"""
        self.assertEqual(
            fastboot._skyward_frame_parse("/tmp/x/sh-000.rgba 640x400 in 12 ms\n", "sh-")["width"], 640
        )
        self.assertIsNone(fastboot._skyward_frame_parse("/tmp/x/sh-000.rgba 640x400 in 12 ms\n", "cap-"))

    # ---- ② 检测可用/不可用 ----

    def _detect(self, *results):
        t = FakeTransport(mode="recovery", run_results=list(results))
        return t, make_ctx(transport=t)

    def test_detect_available_exit0_with_prefix(self):
        """exit 0 且 stdout 含帧前缀 → 可用；先 `ln -sf` 软链再经软链跑 `--help`（argv 数组）。"""
        t, ctx = self._detect(
            ExecResult(0, "", ""),                                                   # ln -sf（argv[0] 加固）
            ExecResult(0, "Save ... as raw RGBA files cap-000.rgba onwards\n", ""),  # --help
        )
        avail = fastboot.skyward_capture_available(ctx, "S1")
        self.assertTrue(avail["available"])
        self.assertEqual(avail["reason"], "")
        # ①先 `ln -sf binary link_name`（参数数组，绝不拼 shell 串）
        self.assertEqual(
            t.calls[0][1],
            ["-s", "S1", "shell", "ln", "-sf", "/system/bin/recovery", "/tmp/.adm_skyward"],
        )
        # ②再经软链跑 `--help`（进程名基名 != recovery）
        self.assertEqual(
            t.calls[1][1],
            ["-s", "S1", "shell", "/tmp/.adm_skyward", "capture", "--help"],
        )

    def test_detect_unavailable_nonzero_exit(self):
        """子命令不存在 → 退出码非 0（真机 2）→ 不可用。"""
        t, ctx = self._detect(
            ExecResult(0, "", ""),  # ln -sf
            ExecResult(2, "", "error: unrecognized subcommand 'capture'"),
        )
        avail = fastboot.skyward_capture_available(ctx, "S1")
        self.assertFalse(avail["available"])
        self.assertIn("exit=2", avail["reason"])

    def test_detect_unavailable_missing_prefix(self):
        """exit 0 但 stdout 不含帧前缀 → 不可用（两判据缺一不可）。"""
        t, ctx = self._detect(
            ExecResult(0, "", ""),  # ln -sf
            ExecResult(0, "Usage: recovery capture [OPTIONS]\n", ""),
        )
        avail = fastboot.skyward_capture_available(ctx, "S1")
        self.assertFalse(avail["available"])
        self.assertIn("cap-", avail["reason"])

    def test_detect_link_fail_unavailable(self):
        """`ln -sf` 失败（如 /tmp 不可写）→ 不可用（不冒险经原 binary 跑 --help）。"""
        t, ctx = self._detect(ExecResult(1, "", "ln: permission denied"))
        avail = fastboot.skyward_capture_available(ctx, "S1")
        self.assertFalse(avail["available"])
        self.assertIn("软链创建失败", avail["reason"])

    # ---- ⑧ argv[0] 加固：软链基名断言（防御回归） ----

    def test_link_name_basename_not_recovery(self):
        """软链基名必须 ≠ `recovery`（否则 argv[0] 分派失效、弄黑界面）。防御回归。"""
        cfg = fastboot._skyward_capture_config(make_ctx())
        self.assertEqual(cfg["link_name"], "/tmp/.adm_skyward")
        self.assertNotEqual(os.path.basename(cfg["link_name"]), "recovery")

    def test_link_name_recovery_rejected(self):
        """软链基名 == `recovery` → 配置错误（INVALID_ARG，不新增错误码），不静默分派。"""
        ctx = make_ctx(cfg=FakeConfig(**{"recovery.capture.link_name": "/tmp/recovery"}))
        with self.assertRaises(MCPError) as cm:
            fastboot._skyward_ensure_link(ctx, "S1", "/system/bin/recovery", "/tmp/recovery")
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)

    def test_link_name_reserved_install_names_rejected(self):
        """5 个安装脚本名（argv[0] 分派拦截）各自被拒；`/tmp/<name>` 全路径解析基名也拒。"""
        for name in ("7za", "avbctl", "resetprop", "unzip", "zstd"):
            with self.subTest(name=name):
                ctx = make_ctx(cfg=FakeConfig(**{"recovery.capture.link_name": f"/tmp/{name}"}))
                with self.assertRaises(MCPError) as cm:
                    fastboot._skyward_ensure_link(ctx, "S1", "/system/bin/recovery", f"/tmp/{name}")
                self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)
                # hint 列出全部 6 个拦截名（recovery + 5 个安装脚本名）。
                for n in ("recovery", name):
                    self.assertIn(n, cm.exception.hint)

    def test_link_name_safe_basename_passes(self):
        """安全基名（.adm_skyward）不被拒：守卫通过后执行 `ln -sf`（argv 数组，不拼 shell 串）。"""
        t = FakeTransport(mode="recovery", run_results=[ExecResult(0, "", "")])
        ctx = make_ctx(transport=t)
        ok = fastboot._skyward_ensure_link(ctx, "S1", "/system/bin/recovery", "/tmp/.adm_skyward")
        self.assertTrue(ok)
        self.assertEqual(
            t.calls[0][1],
            ["-s", "S1", "shell", "ln", "-sf", "/system/bin/recovery", "/tmp/.adm_skyward"],
        )

    # ---- output_style：positional（默认）与 flag 的 argv 形态 / 非法值 ----

    def test_output_style_default_positional(self):
        """output_style 默认 `positional`（<OUT> 作位置参数，MIX4 0.6.1 构建实测）。"""
        cfg = fastboot._skyward_capture_config(make_ctx())
        self.assertEqual(cfg["output_style"], "positional")

    def _capture_argv(self, t):
        """提取经软链跑的 capture 调用 argv（`shell` 之后的部分），未找到则失败。"""
        for c in t.calls:
            if (c[0] == "run_adb" and len(c[1]) >= 6
                    and c[1][3] == "/tmp/.adm_skyward" and c[1][4] == "capture"):
                return c[1][3:]
        self.fail("未找到经软链的 capture 调用")

    def test_output_style_positional_argv(self):
        """positional（默认）：`<link> capture --count 1 <OUT>`，<OUT> 为位置参数（数组断言）。"""
        t = self._full_transport()
        ctx = make_ctx(transport=t)
        result = fastboot._skyward_screenshot(ctx, "S1", None, None)
        self.assertEqual(result["channel"], "skyward_capture")
        argv = self._capture_argv(t)
        self.assertEqual(argv[:4], ["/tmp/.adm_skyward", "capture", "--count", "1"])
        self.assertEqual(len(argv), 5)
        self.assertRegex(argv[4], r"^/tmp/\.adm_sky_cap_[0-9a-f]{8}$")

    def test_output_style_flag_argv(self):
        """flag：`<link> capture --out <DIR> --count 1`（另一 Skyward 构建报告；未真机验证）。"""
        t = self._full_transport()
        ctx = make_ctx(transport=t, cfg=FakeConfig(**{"recovery.capture.output_style": "flag"}))
        result = fastboot._skyward_screenshot(ctx, "S1", None, None)
        self.assertEqual(result["channel"], "skyward_capture")
        argv = self._capture_argv(t)
        self.assertEqual(argv[:2], ["/tmp/.adm_skyward", "capture"])
        self.assertEqual(argv[2], "--out")
        self.assertRegex(argv[3], r"^/tmp/\.adm_sky_cap_[0-9a-f]{8}$")
        self.assertEqual(argv[4:], ["--count", "1"])
        self.assertEqual(len(argv), 6)
        # 尺寸/文件名仍从 stdout 解析（不因 flag 形态硬编码）。
        self.assertEqual((result["width"], result["height"]), (SKY_W, SKY_H))

    def test_output_style_invalid_rejected(self):
        """output_style 非法 → INVALID_ARG（不新增错误码）；校验失败前不做任何 adb 调用。"""
        t = FakeTransport(mode="recovery")
        ctx = make_ctx(transport=t, cfg=FakeConfig(**{"recovery.capture.output_style": "nonsense"}))
        with self.assertRaises(MCPError) as cm:
            fastboot._skyward_screenshot(ctx, "S1", None, None)
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)
        self.assertEqual(t.calls, [])

    # ---- ③⑤ 分派：auto 可用→skyward、不可用→drm、drm_probe 强制、非法 ----

    def test_auto_mode_available_uses_skyward(self):
        t = FakeTransport(
            mode="recovery",
            run_results=[
                ExecResult(0, "", ""),                                # 检测前 ln -sf
                ExecResult(0, "Save ... cap-000.rgba onwards\n", ""),  # detect（可用）
                ExecResult(0, "", ""),                                # 执行前 ln -sf
                ExecResult(0, "", ""),                                # mkdir -p
                ExecResult(0, SKY_STDOUT, ""),                        # capture
            ],
            pull_bytes=SKY_FRAME_RAW,
        )
        ctx = make_ctx(transport=t)
        result = fastboot.recovery_screenshot({}, ctx)
        self.assertEqual(result["channel"], "skyward_capture")
        self.assertFalse(result["verified"])
        # 检测与执行都先 `ln -sf`（共两次，argv[0] 加固）。
        ln_calls = [c for c in t.calls if c[0] == "run_adb" and c[1][3:5] == ["ln", "-sf"]]
        self.assertEqual(len(ln_calls), 2)
        # capture 经软链跑（进程名基名 != recovery）。
        self.assertTrue(any(
            c[0] == "run_adb" and c[1][3] == "/tmp/.adm_skyward" and c[1][4] == "capture"
            for c in t.calls
        ))

    def test_auto_mode_unavailable_falls_back_to_drm(self):
        t = FakeTransport(
            mode="recovery",
            run_results=[
                ExecResult(0, "", ""),                                  # 检测前 ln -sf
                DETECT_UNAVAILABLE,
                ExecResult(0, "exists=1\nexec=1\nuname_m=aarch64\n", ""),
                ExecResult(0, REAL_STDOUT, ""),
            ],
            pull_bytes=FRAME_RAW,
        )
        ctx = make_ctx(transport=t)
        result = fastboot.recovery_screenshot({}, ctx)
        self.assertEqual(result["channel"], "drm_probe")
        self.assertEqual(result["fbId"], 59)

    def test_drm_probe_mode_forced_no_detect(self):
        """mode=drm_probe 强制探针通道：无检测调用（首个调用即 push 探针脚本）。"""
        t = FakeTransport(
            mode="recovery",
            run_results=[
                ExecResult(0, "exists=1\nexec=1\nuname_m=aarch64\n", ""),
                ExecResult(0, REAL_STDOUT, ""),
            ],
            pull_bytes=FRAME_RAW,
        )
        ctx = make_ctx(transport=t, cfg=FakeConfig(**{"recovery.capture.mode": "drm_probe"}))
        result = fastboot.recovery_screenshot({}, ctx)
        self.assertEqual(result["channel"], "drm_probe")
        self.assertEqual(t.calls[0][0], "push")  # 首个调用是探针脚本推送，非 capture --help

    def test_invalid_capture_mode_rejected(self):
        """mode 非法 → 配置错误（INVALID_ARG，不新增错误码）。"""
        t = FakeTransport(mode="recovery")
        ctx = make_ctx(transport=t, cfg=FakeConfig(**{"recovery.capture.mode": "nonsense"}))
        with self.assertRaises(MCPError) as cm:
            fastboot.recovery_screenshot({}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARG)

    # ---- ④ mode=skyward_capture 不可用→TOOL_MISSING ----

    def test_skyward_mode_unavailable_tool_missing(self):
        t = FakeTransport(mode="recovery", run_results=[
            ExecResult(0, "", ""),  # 检测前 ln -sf
            DETECT_UNAVAILABLE,
        ])
        ctx = make_ctx(transport=t, cfg=FakeConfig(**{"recovery.capture.mode": "skyward_capture"}))
        with self.assertRaises(MCPError) as cm:
            fastboot.recovery_screenshot({}, ctx)
        self.assertEqual(cm.exception.code, ErrorCode.TOOL_MISSING)
        self.assertIn("/system/bin/recovery", cm.exception.evidence["binary"])

    # ---- ⑦ 端到端 + 错误路径 ----

    def _full_transport(self, *, run_results=None, pull_bytes=SKY_FRAME_RAW, pull_results=None):
        return FakeTransport(
            mode="recovery",
            run_results=run_results or [ExecResult(0, "", ""), ExecResult(0, "", ""),
                                        ExecResult(0, SKY_STDOUT, ""), ExecResult(0, "", "")],
            pull_bytes=pull_bytes,
            pull_results=pull_results,
        )

    def test_skyward_screenshot_end_to_end(self):
        """完整通道：ln -sf → mkdir → capture → 解析 stdout → pull → raw→PNG → 清理目录。"""
        t = self._full_transport()
        ctx = make_ctx(transport=t)
        result = fastboot._skyward_screenshot(ctx, "S1", None, None)
        self.assertEqual(result["channel"], "skyward_capture")
        self.assertFalse(result["verified"])
        self.assertEqual((result["width"], result["height"]), (SKY_W, SKY_H))
        self.assertEqual(result["pitch"], SKY_W * 4)
        self.assertEqual(result["bpp"], 32)
        self.assertEqual(result["pixelFormat"], "RGBX8888")
        self.assertEqual(result["frameLayout"], "rgbx")
        self.assertIsNone(result["fbId"])
        self.assertIsNone(result["frame"])
        self.assertEqual(result["remoteTmp"], "/tmp/.adm_sky_cap_0a1b2c3d/cap-000.rgba")
        self.assertTrue(result["remoteCleanupOk"])
        self.assertIn("cap-000.rgba", result["captureStdout"])
        self.assertTrue(os.path.exists(result["localPath"]))
        self.assertEqual(result["bytes"], os.path.getsize(result["localPath"]))
        self.assertGreater(result["bytes"], 0)
        with open(result["localPath"], "rb") as handle:
            png = handle.read()
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", png[16:24]), (SKY_W, SKY_H))
        self.assertTrue(any(c[0] == "pull" for c in t.calls))
        # argv[0] 加固：执行先 `ln -sf` 软链，再经软链调 capture（进程名基名 != recovery）。
        self.assertTrue(any(c[0] == "run_adb" and c[1][3:5] == ["ln", "-sf"] for c in t.calls))
        self.assertTrue(any(
            c[0] == "run_adb" and c[1][3] == "/tmp/.adm_skyward" and c[1][4:7] == ["capture", "--count", "1"]
            for c in t.calls
        ))
        # 清理用 `rm -r <out_dir>`（argv 数组，绝不拼 shell 串）
        self.assertTrue(any(c[0] == "run_adb" and c[1][2:5] == ["shell", "rm", "-r"] for c in t.calls))

    def test_skyward_screenshot_max_width(self):
        t = self._full_transport()
        ctx = make_ctx(transport=t)
        result = fastboot._skyward_screenshot(ctx, "S1", None, 540)
        self.assertEqual((result["width"], result["height"]), (540, 1200))

    def test_capture_nonzero_exit_business_failure(self):
        t = self._full_transport(run_results=[ExecResult(0, "", ""), ExecResult(0, "", ""),
                                              ExecResult(1, "", "error: DRM open failed")])
        ctx = make_ctx(transport=t)
        with self.assertRaises(MCPError) as cm:
            fastboot._skyward_screenshot(ctx, "S1", None, None)
        self.assertEqual(cm.exception.code, ErrorCode.BUSINESS_FAILURE)
        self.assertIn("DRM open failed", cm.exception.evidence["stderr"])

    def test_capture_stdout_unparseable_unsupported(self):
        t = self._full_transport(run_results=[ExecResult(0, "", ""), ExecResult(0, "", ""),
                                              ExecResult(0, "no size reported\n", "")])
        ctx = make_ctx(transport=t)
        with self.assertRaises(MCPError) as cm:
            fastboot._skyward_screenshot(ctx, "S1", None, None)
        self.assertEqual(cm.exception.code, ErrorCode.UNSUPPORTED)

    def test_mkdir_failure_device_gone(self):
        t = self._full_transport(run_results=[ExecResult(0, "", ""),
                                              ExecResult(1, "", "No such file or directory")])
        ctx = make_ctx(transport=t)
        with self.assertRaises(MCPError) as cm:
            fastboot._skyward_screenshot(ctx, "S1", None, None)
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)

    def test_link_failure_device_gone(self):
        """软链 `ln -sf` 失败 → DEVICE_GONE（不冒险经原 binary 跑 capture，避免弄黑界面）。"""
        t = self._full_transport(run_results=[ExecResult(1, "", "ln: permission denied")])
        ctx = make_ctx(transport=t)
        with self.assertRaises(MCPError) as cm:
            fastboot._skyward_screenshot(ctx, "S1", None, None)
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)

    def test_pull_failure_device_gone(self):
        t = self._full_transport(pull_results=[ExecResult(1, "", "cannot stat remote path")])
        ctx = make_ctx(transport=t)
        with self.assertRaises(MCPError) as cm:
            fastboot._skyward_screenshot(ctx, "S1", None, None)
        self.assertEqual(cm.exception.code, ErrorCode.DEVICE_GONE)

    def test_cleanup_failure_only_records(self):
        """清理失败仅记录 remoteCleanupOk=false，不把成功结果改成错误。"""
        t = self._full_transport(run_results=[ExecResult(0, "", ""), ExecResult(0, "", ""),
                                              ExecResult(0, SKY_STDOUT, ""),
                                              ExecResult(1, "", "rm: cannot remove")])
        ctx = make_ctx(transport=t)
        result = fastboot._skyward_screenshot(ctx, "S1", None, None)
        self.assertFalse(result["remoteCleanupOk"])
        self.assertTrue(os.path.exists(result["localPath"]))
        self.assertGreater(result["bytes"], 0)

    def test_given_pull_local_written(self):
        """显式 pullLocal 直接写入该路径（不新建临时文件）。"""
        t = self._full_transport()
        ctx = make_ctx(transport=t)
        fd, target = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            result = fastboot._skyward_screenshot(ctx, "S1", target, None)
            self.assertEqual(result["localPath"], target)
            self.assertTrue(os.path.exists(target))
        finally:
            if os.path.exists(target):
                os.unlink(target)


if __name__ == "__main__":
    unittest.main()
