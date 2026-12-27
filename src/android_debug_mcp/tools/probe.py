"""probe 工具族（§2.10，设备侧探针推送与采集）与 recovery 截图 DRM 通道。

探针为设备侧**静态二进制**（交叉编译的 DRM/KMS 帧读回工具 `drmscreen64`），
Phase 2 落地为真实实现：
- `probe_status`（L0 只读）：检测设备侧探针是否就位/可执行/架构匹配（主机 ELF 元数据 ↔ 设备 uname -m）。
- `probe_push`（L1 写设备，按任务硬约束走**确认令牌 + 默认 dry-run**）：推送静态二进制到设备临时目录。
- `probe_collect`（L1）：运行探针读帧 + 取回 + 转 PNG；这是 `recovery_screenshot` recovery 域的内部通道。

`capture_drm_frame` 是本模块的**内部读回通道**：运行 `drmscreen64 <outfile>`（参数数组，绝不拼 shell 串）
→ 解析 stdout 元数据 → pull raw → 纯标准库 `zlib`+`struct` 转 PNG。`probe_collect` 与
`fastboot.recovery_screenshot`（recovery 域分支）复用此函数。

raw→PNG 转换只用标准库（决策 1：零第三方运行时依赖）；帧的**通道内存序由 `probe.frame_layout`
配置决定**（默认 `rgbx`＝内存序 R,G,B,X，recovery 真机目视验证；`bgrx` 为
B,G,R,X 的可切换备选——legacy GETFB 不报 fourcc，故不写死任一猜测）。逐行按 `pitch`
去行 padding（如 1080 宽 × 4 = 4320 有效字节，pitch=4352 有 32 字节补齐）。

risk_level / annotations 按规格 §2.10 标：push / collect = L1（写）；status = L0（只读）。
"""

from __future__ import annotations

import hashlib
import os
import re
import struct
import tempfile
import uuid
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from ._common import (
    ANNOT_READ,
    ANNOT_WRITE,
    SERIAL_ARG,
    arg_int,
    arg_list,
    arg_str,
    full_snapshot,
    policy_engine,
    read_only_snapshot,
    run_shell,
    stage_push_run,
    state_mgr,
)

# 包根（兼容回退锚点）：src/android_debug_mcp/tools/probe.py → parents[3]。
_PKG_ROOT = Path(__file__).resolve().parents[3]
# 包内数据目录（wheel 自包含；pyproject 的 package-data 声明其随包分发）。
# 探针二进制默认相对此目录解析（pip install . / 装 wheel 后仍可定位）。
_PKG_DATA_PROBES = Path(__file__).resolve().parent.parent / "data" / "probes"

# 设备侧就绪自检脚本（只读：`[ -f ]`/`[ -x ]`/`uname -m`，绝不写设备）。
_PRESENT_SCRIPT = """#!/system/bin/sh
# probe_present.sh <path>
if [ -f "$1" ]; then echo "exists=1"; else echo "exists=0"; fi
if [ -x "$1" ]; then echo "exec=1"; else echo "exec=0"; fi
echo "uname_m=$(uname -m 2>/dev/null)"
"""

# ---- 探针 stdout 元数据解析（纯函数，可单测） ----

_FB_OK_RE = re.compile(
    r"\[legacy GETFB fb=(\d+)\] OK: w=(\d+) h=(\d+) pitch=(\d+) bpp=(\d+) depth=(\d+) handle=(\d+)"
)
_FB_FAIL_RE = re.compile(r"\[legacy GETFB fb=(\d+)\] FAIL errno=(\d+)")
_FB2_OK_RE = re.compile(r"\[fb2#(\d+)\] GETFB2\(fb=\d+\) OK")
_FB2_FAIL_RE = re.compile(r"\[fb2#(\d+)\] GETFB2\(fb=\d+\) FAIL errno=(\d+)")
_MMAP_OK_RE = re.compile(r"\[legacy->PRIME fb=(\d+)\] mmap OK size=(\d+)")
_MMAP_FAIL_RE = re.compile(r"\[legacy->PRIME fb=(\d+)\] mmap FAIL errno=(\d+)")
_DUMP_RE = re.compile(r"\[dump\] wrote (\d+) bytes to (\S+)")


def parse_probe_output(stdout: str) -> Dict[str, Any]:
    """解析 drmscreen64 的 stdout，提取每个活动 fb 的读回证据。

    返回 `{framebuffers, readback_ok, candidate}`；`candidate` 是 mmap 成功且已 dump
    的 fb 中 dump 最大的一个（真实帧），无则 None（调用方判 UNSUPPORTED）。
    """
    fbs: Dict[int, Dict[str, Any]] = {}
    cur: Optional[int] = None
    for line in (stdout or "").splitlines():
        m = _FB_OK_RE.search(line)
        if m:
            fid = int(m.group(1))
            cur = fid
            rec = fbs.setdefault(fid, {})
            rec.update(
                {
                    "fb_id": fid,
                    "width": int(m.group(2)),
                    "height": int(m.group(3)),
                    "pitch": int(m.group(4)),
                    "bpp": int(m.group(5)),
                    "depth": int(m.group(6)),
                    "handle": int(m.group(7)),
                    "mmap_ok": False,
                    "mmap_size": 0,
                    "mmap_errno": None,
                    "dump_bytes": 0,
                    "dump_path": None,
                }
            )
            rec.setdefault("getfb2_fail", False)
            rec.setdefault("getfb2_errno", None)
            continue
        m = _FB_FAIL_RE.search(line)
        if m:
            cur = int(m.group(1))
            continue
        m = _FB2_OK_RE.search(line)
        if m:
            cur = int(m.group(1))
            continue
        m = _FB2_FAIL_RE.search(line)
        if m:
            fid = int(m.group(1))
            cur = fid
            rec = fbs.setdefault(fid, {"fb_id": fid, "getfb2_fail": False, "getfb2_errno": None})
            rec["getfb2_fail"] = True
            rec["getfb2_errno"] = int(m.group(2))
            continue
        m = _MMAP_OK_RE.search(line)
        if m and cur is not None and int(m.group(1)) == cur:
            rec = fbs.get(cur)
            if rec is not None:
                rec["mmap_ok"] = True
                rec["mmap_size"] = int(m.group(2))
            continue
        m = _MMAP_FAIL_RE.search(line)
        if m and cur is not None and int(m.group(1)) == cur:
            rec = fbs.get(cur)
            if rec is not None:
                rec["mmap_ok"] = False
                rec["mmap_errno"] = int(m.group(2))
            continue
        m = _DUMP_RE.search(line)
        if m and cur is not None:
            rec = fbs.get(cur)
            if rec is not None:
                rec["dump_bytes"] = int(m.group(1))
                rec["dump_path"] = m.group(2)
            continue
    candidates = [
        r for r in fbs.values() if r.get("mmap_ok") and r.get("dump_bytes", 0) > 0
    ]
    candidates.sort(key=lambda r: r["dump_bytes"], reverse=True)
    return {
        "framebuffers": fbs,
        "readback_ok": bool(candidates),
        "candidate": candidates[0] if candidates else None,
    }


# ---- raw→PNG（纯标准库 zlib + struct，零第三方依赖） ----

_PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + ctype
        + data
        + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
    )


# 帧像素通道序：内存序 → (R,G,B) 各自在像素内 4 字节中的下标。
# legacy GETFB 不报 fourcc，只能按目视证据确定；`rgbx`（R,G,B,X）为 recovery
# 真机验证的默认，`bgrx`（B,G,R,X）为可切换备选。绝不在产品代码写死单一猜测。
_FRAME_LAYOUTS = {
    "rgbx": (0, 1, 2),  # 内存序 R,G,B,X
    "bgrx": (2, 1, 0),  # 内存序 B,G,R,X
}


def raw_to_png(
    raw: bytes,
    width: int,
    height: int,
    pitch: int,
    bpp: int = 32,
    max_width: Optional[int] = None,
    frame_layout: str = "rgbx",
) -> bytes:
    """把 raw 帧转 PNG（仅 zlib+struct）。

    `frame_layout` 指定像素通道内存序（`_FRAME_LAYOUTS` 键）；默认 `rgbx`＝内存序 R,G,B,X，
    这是 recovery 真机目视验证的通道序（旧 BGRX 假设会把蓝/红图标读成橙/蓝）。
    逐行按 `pitch` 去行 padding（保留每行前 width*bpp/8 字节），并按内存序重排到 RGB。
    `max_width`（>0 且 <width）时按**最近邻**等比缩放到最大宽（纯标准库，无 Pillow）。
    抛 `ValueError` 表示几何非法或数据不足——绝不产出空白图冒充成功。
    """
    if frame_layout not in _FRAME_LAYOUTS:
        raise ValueError(f"未知 frame_layout: {frame_layout!r}（可选 {sorted(_FRAME_LAYOUTS)}）")
    if width <= 0 or height <= 0 or pitch <= 0 or bpp <= 0 or bpp % 8 != 0:
        raise ValueError(f"非法帧几何: {width}x{height} pitch={pitch} bpp={bpp}")
    row_bytes = width * (bpp // 8)
    if row_bytes > pitch:
        raise ValueError(f"bpp/pitch 矛盾: bpp={bpp} pitch={pitch} row_bytes={row_bytes}")
    expected = pitch * height
    if len(raw) < expected:
        raise ValueError(f"raw 长度 {len(raw)} < pitch*height {expected}")
    if max_width is not None and max_width > 0 and width > max_width:
        out_w = max_width
        out_h = max(1, int(round(height * (max_width / width))))
    else:
        out_w, out_h = width, height
    ri, gi, bi = _FRAME_LAYOUTS[frame_layout]
    ppb = bpp // 8
    scanlines = bytearray()
    for y in range(out_h):
        src_y = int(y * height / out_h) if out_h != height else y
        row_off = src_y * pitch
        scanlines.append(0)  # PNG filter type None
        for x in range(out_w):
            src_x = int(x * width / out_w) if out_w != width else x
            off = row_off + src_x * ppb
            scanlines.append(raw[off + ri])  # R
            scanlines.append(raw[off + gi])  # G
            scanlines.append(raw[off + bi])  # B
    idat = zlib.compress(bytes(scanlines), 9)
    ihdr = struct.pack(">IIBBBBB", out_w, out_h, 8, 2, 0, 0, 0)
    return (
        _PNG_SIG
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


# ---- 主机侧探针二进制路径 ----

def probe_binary_path(ctx: Any) -> Path:
    """主机侧探针二进制路径。

    解析规则（保持简单）：
    - **绝对路径** → 原样使用（调用方显式指定，不重定位）；
    - **纯文件名**（默认 `"drmscreen64"`，无路径分隔符）→ 相对包内 `data/probes/` 解析。
      该目录随 wheel 自包含（package-data），`pip install .` / 装 wheel 后仍可定位；
    - 其余（含分隔符的相对路径）→ 回退旧语义：相对包根解析（兼容旧默认值
      `"probes/drmscreen64"` 与源码树部署）。
    """
    rel = str(ctx.config.get_policy("probe.drmscreen_binary"))
    p = Path(rel)
    if p.is_absolute():
        return p
    if len(p.parts) == 1:  # 纯文件名（无目录部分）→ 相对包内数据目录
        return _PKG_DATA_PROBES / p
    return _PKG_ROOT / p


def probe_remote_tmp_dir(ctx: Any) -> str:
    """设备侧帧输出 + 探针二进制的默认目录。

    取 `/tmp`（recovery 域恒可用）：recovery 可能存在 `/data` 未挂载，而帧落盘链路
    不应隐式依赖 `/data`（也不受 `require_data_writable` 的 `/data` 门限约束）。
    """
    return str(ctx.config.get_policy("probe.remote_tmp_dir")).rstrip("/")


def probe_remote_binary(ctx: Any) -> str:
    return str(ctx.config.get_policy("probe.remote_binary"))


def default_remote_binary(ctx: Any) -> str:
    return probe_remote_tmp_dir(ctx) + "/" + probe_remote_binary(ctx)


def _elf_arch(path: Path) -> Dict[str, Any]:
    """读取本地 ELF 的 class/machine（只读主机侧），用于架构匹配。"""
    if not path.is_file():
        return {"exists": False, "elf": False, "class": None, "machine": None, "arch": None}
    try:
        with open(path, "rb") as handle:
            head = handle.read(20)
    except OSError as exc:
        return {"exists": True, "elf": False, "error": str(exc)}
    if len(head) < 20 or head[:4] != b"\x7fELF":
        return {"exists": True, "elf": False, "class": None, "machine": None, "arch": None}
    e_class = head[4]
    machine = struct.unpack("<H", head[18:20])[0]
    arch = None
    if e_class == 2 and machine == 0xB7:  # ELFCLASS64 / EM_AARCH64
        arch = "arm64"
    return {
        "exists": True,
        "elf": True,
        "class": "ELF64" if e_class == 2 else ("ELF32" if e_class == 1 else f"ELF?{e_class}"),
        "machine": machine,
        "arch": arch,
    }


def _canon_arch(value: Any) -> Optional[str]:
    """架构名归一（主机 arm64 ↔ 设备 uname -m 的 aarch64/armv8l 是同一个）。"""
    v = str(value or "").strip().lower()
    if v in ("aarch64", "arm64", "armv8l", "armv8"):
        return "arm64"
    if v in ("armv7l", "arm", "armeabi"):
        return "arm"
    return v or None


def probe_present(ctx: Any, serial: str, remote_path: str, base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """设备侧只读自检：探针文件是否存在、是否可执行、设备 uname -m。

    走脚本落盘（stage→push→run，参数数组，绝不拼 shell 串）；临时脚本按域落盘
    （recovery→/tmp，system→/data/local/tmp，见 _common.remote_tmp_dir），不触碰 /data 根
    （对 L0 只读工具安全）。`base` 缺省时用只读快照（`adb devices -l`）现取域。
    """
    if base is None:
        base = read_only_snapshot(ctx, serial)
    res = stage_push_run(ctx, serial, _PRESENT_SCRIPT, [remote_path], timeout_ms=None, base=base)
    out: Dict[str, Any] = {"exists": False, "exec": False, "uname_m": ""}
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.startswith("exists="):
            out["exists"] = line[len("exists="):] == "1"
        elif line.startswith("exec="):
            out["exec"] = line[len("exec="):] == "1"
        elif line.startswith("uname_m="):
            out["uname_m"] = line[len("uname_m="):].strip()
    return out


# ---- DRM 读回通道（probe_collect 与 recovery_screenshot 共用） ----

def capture_drm_frame(
    ctx: Any,
    serial: str,
    *,
    probe_binary: Optional[str] = None,
    pull_local: Optional[str] = None,
    max_width: Optional[int] = None,
    timeout_ms: Optional[int] = None,
    extra_args: Optional[Sequence[str]] = None,
    remote_out: Optional[str] = None,
) -> Dict[str, Any]:
    """DRM 探针读回通道：运行探针 → 解析 → pull raw → 转 PNG → 尽力清理设备侧临时帧。

    - 帧写到设备侧 `probe.remote_tmp_dir`（`/tmp`，recovery 域恒可用，不依赖 /data 挂载）。
    - 运行探针用参数数组（`adb -s <serial> shell <binary> <outfile> [args...]`），绝不拼 shell 串。
    - 读回失败（GETFB/PRIME/mmap 未全成功）→ `UNSUPPORTED`（绝不返回空白图冒充成功）。
    - 返回 `{localPath, bytes, width, height, remoteTmp, remoteCleanupOk, pitch, bpp,
      pixelFormat, fbId, frame, probeStdout}`；`remoteCleanupOk` 记录设备侧临时帧是否删净。
    """
    if probe_binary is None:
        probe_binary = default_remote_binary(ctx)
    if remote_out is None:
        remote_out = probe_remote_tmp_dir(ctx) + "/.adm_frame_" + uuid.uuid4().hex[:8] + ".raw"
    if timeout_ms is None:
        timeout_ms = int(ctx.config.get_policy("transport.shell_timeout_ms"))
    argv: List[str] = [probe_binary, remote_out]
    if extra_args:
        argv += [str(a) for a in extra_args]
    res = run_shell(ctx, serial, *argv, timeout_ms=timeout_ms)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"探针执行失败（exit={res.exit_code}）",
            hint="查看输出；探针需 root（recovery su 具备）；检查二进制是否已推送",
            evidence={"exitCode": res.exit_code, "stdout": res.stdout[-512:], "stderr": res.stderr[:512]},
            level="L0",
            actionable="retryable",
        )
    meta = parse_probe_output(res.stdout)
    cand = meta.get("candidate")
    if cand is None or not cand.get("dump_path"):
        raise MCPError(
            ErrorCode.UNSUPPORTED,
            "DRM 探针未读到帧（GETFB/PRIME/mmap 未全成功）",
            hint="读不回必须 UNSUPPORTED，绝不返回空白图；可 probe_collect --dumbtest 诊断 mmap 机制",
            evidence={"framebuffers": meta.get("framebuffers", {}), "stdout": res.stdout[-1024:]},
            level="L0",
            actionable="retryable",
        )
    # pull raw 到本地临时文件
    fd, raw_local = tempfile.mkstemp(prefix="adm_frame_", suffix=".raw")
    os.close(fd)
    try:
        pull = ctx.transport.pull(serial, cand["dump_path"], raw_local, timeout_ms=timeout_ms)
        if pull.exit_code != 0:
            raise MCPError(
                ErrorCode.BUSINESS_FAILURE,
                f"探针帧拉取失败（设备在场，pull 未成功）: {cand['dump_path']}",
                hint="检查设备可达性与拉取路径；探针已 dump 但帧文件未能取回",
                evidence={"remotePath": cand["dump_path"], "stderr": pull.stderr[:256]},
                level="L0",
                actionable="blocker",
            )
        with open(raw_local, "rb") as handle:
            raw = handle.read()
        frame_layout = str(ctx.config.get_policy("probe.frame_layout")).strip().lower()
        png = raw_to_png(
            raw, cand["width"], cand["height"], cand["pitch"],
            bpp=cand.get("bpp", 32), max_width=max_width, frame_layout=frame_layout,
        )
    finally:
        try:
            os.unlink(raw_local)
        except OSError:
            pass
    if pull_local is None:
        fd, pull_local = tempfile.mkstemp(prefix="adm_rec_shot_", suffix=".png")
        os.close(fd)
        os.unlink(pull_local)
    with open(pull_local, "wb") as handle:
        handle.write(png)
    # pull 成功后尽力删除设备侧临时帧（避免 /tmp 堆积）；清理失败只记录，不影响成功结果。
    remote_cleanup_ok = _rm_remote_best_effort(ctx, serial, remote_out)
    out_w, out_h = struct.unpack(">II", png[16:24])
    return {
        "localPath": pull_local,
        "bytes": os.path.getsize(pull_local),
        "width": out_w,
        "height": out_h,
        "remoteTmp": remote_out,
        "remoteCleanupOk": remote_cleanup_ok,
        "pitch": cand["pitch"],
        "bpp": cand["bpp"],
        # legacy GETFB 不报 fourcc；这里报**内存通道序**而非 DRM fourcc（目视证据，§R5）。
        "pixelFormat": f"{frame_layout.upper()}8888",  # rgbx→"RGBX8888"（内存序 R,G,B,X）
        "frameLayout": frame_layout,
        "fbId": cand["fb_id"],
        "frame": {
            "width": cand["width"],
            "height": cand["height"],
            "pitch": cand["pitch"],
            "bpp": cand["bpp"],
            "depth": cand.get("depth"),
            "handle": cand.get("handle"),
            "mmapSize": cand.get("mmap_size"),
            "dumpBytes": cand.get("dump_bytes"),
            "getfb2": {"fail": cand.get("getfb2_fail", False), "errno": cand.get("getfb2_errno")},
        },
        "probeStdout": res.stdout,
    }


# ---- 工具实现 ----

def probe_status(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """L0 只读：设备侧探针就绪自检（存在/可执行/架构匹配）。"""
    remote_path = arg_str(params, "remotePath")
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    if remote_path is None:
        remote_path = default_remote_binary(ctx)
    local = _elf_arch(probe_binary_path(ctx))
    device = probe_present(ctx, serial, remote_path, base=base)
    arch_match: Optional[bool] = None
    host_arch = _canon_arch(local.get("arch"))
    dev_arch = _canon_arch(device.get("uname_m"))
    if host_arch and dev_arch:
        arch_match = host_arch == dev_arch
    return {
        "present": {"drmscreen": bool(device.get("exists") and device.get("exec"))},
        "remotePath": remote_path,
        "local": local,
        "device": device,
        "archMatch": arch_match,
        "mode": base.get("mode"),
    }


def probe_push(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """L1 写设备：推送静态探针二进制。按任务硬约束走确认令牌 + 默认 dry-run（闸三）。"""
    local_binary = arg_str(params, "localBinary", required=True)
    remote_path = arg_str(params, "remotePath")
    mode = arg_str(params, "mode", default="0755")
    confirm_token = arg_str(params, "confirmToken")

    if not os.path.isfile(local_binary):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"本地探针不存在: {local_binary}",
            hint="检查 localBinary 是否为本机可读文件",
            evidence={"localBinary": local_binary},
            level="L0",
            actionable="blocker",
        )
    if not _is_octal_mode(mode):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"mode 非法: {mode}",
            hint="octal 形式，如 0755",
            evidence={"mode": mode},
            level="L0",
            actionable="blocker",
        )
    if remote_path is None:
        remote_path = default_remote_binary(ctx)

    policy = policy_engine(ctx)
    serial_arg = arg_str(params, "serial")
    base = read_only_snapshot(ctx, serial_arg)
    serial = base["serial"]

    # 闸二：路径白名单（纯策略判定，不下发命令）。
    if policy is not None:
        policy.check_path(remote_path)

    plan = {
        "tool": "probe_push",
        "localBinary": local_binary,
        "remotePath": remote_path,
        "mode": mode,
        "sha256": _sha256_file(local_binary),
        "bytes": os.path.getsize(local_binary),
        "state": {"serial": serial, "mode": base.get("mode")},
    }
    # 闸三：确认令牌 + 默认 dry-run（§8 三道闸，不得静默写设备）。
    # 风险级保持 L1（§2.10 标注不变），但按任务硬约束走令牌门：
    # 缺省无令牌 → 只回显计划并签发一次性令牌；带令牌 → 校验消费后执行。
    if policy is not None:
        if confirm_token is None:
            token = policy.issue_token("probe_push", plan)
            return {
                "executed": False,
                "confirm_required": True,
                "would_run": plan,
                "confirmToken": token,
                "level": "L1",
                "actionable": "needs_confirm",
            }
        policy.consume_token(confirm_token, "probe_push", plan)
    elif confirm_token is None:
        raise MCPError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "probe_push 需显式确认（无策略引擎，未提供确认令牌）",
            hint="先 dry-run 看计划，再显式确认；不得静默写设备",
            evidence={"tool": "probe_push", "would_run": plan},
            level="L1",
            actionable="needs_confirm",
        )

    # 闸一：/data 写需挂载可写（§5.5 影子写入）。
    if _under_data(remote_path):
        snap = full_snapshot(ctx, for_write=True, serial=serial_arg)
        state = state_mgr(ctx)
        if state is not None:
            state.require_data_writable(snap, "probe_push")

    pushed = ctx.transport.push(serial, local_binary, remote_path, timeout_ms=None)
    if pushed.exit_code != 0:
        raise MCPError(
            ErrorCode.DATA_NOT_WRITABLE,
            f"探针推送失败（exit={pushed.exit_code}）",
            hint="换可写目录（默认 /tmp，recovery 恒可用；/data 需先挂载/解密）",
            evidence={"remotePath": remote_path, "stdout": pushed.stdout[-256:], "stderr": pushed.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    chmod_res = run_shell(ctx, serial, "chmod", mode, remote_path, timeout_ms=None)
    return {
        "remotePath": remote_path,
        "sha256": _sha256_file(local_binary),
        "mode": mode,
        "bytes": os.path.getsize(local_binary),
        "chmodExit": chmod_res.exit_code,
    }


def probe_collect(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    """L1：运行探针读帧 + 取回 + 转 PNG（recovery_screenshot recovery 域的内部通道）。"""
    remote_path = arg_str(params, "remotePath", required=True)
    args = arg_list(params, "args", default=None)
    pull_local = arg_str(params, "pullLocal")
    max_width = arg_int(params, "maxWidth", default=None)
    timeout_ms = arg_int(params, "timeoutMs", default=None)
    confirm_token = arg_str(params, "confirmToken")

    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    policy = policy_engine(ctx)
    plan = {
        "tool": "probe_collect",
        "remotePath": remote_path,
        "args": args,
        "maxWidth": max_width,
        "state": {"serial": serial, "mode": base.get("mode")},
    }
    if policy is not None:
        decision = policy.enforce(
            "L1", tool="probe_collect", plan=plan, dry_run=confirm_token is None,
            confirm_token=confirm_token, snapshot=base,
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    result = capture_drm_frame(
        ctx, serial, probe_binary=remote_path, pull_local=pull_local,
        max_width=max_width, timeout_ms=timeout_ms, extra_args=args,
    )
    return {
        "exitCode": 0,
        "stdout": result["probeStdout"],
        "localPath": result["localPath"],
        "bytes": result["bytes"],
        "width": result["width"],
        "height": result["height"],
        "pitch": result["pitch"],
        "pixelFormat": result["pixelFormat"],
        "frameLayout": result.get("frameLayout"),
        "fbId": result["fbId"],
        "frame": result["frame"],
        "channel": "drm_probe",
        "verified": False,
    }


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="probe_push",
            description="推送设备侧探针（静态二进制）到 /tmp/。写操作（确认令牌 + 默认 dry-run）。",
            input_schema={
                "type": "object",
                "required": ["localBinary"],
                "properties": {
                    "localBinary": {"type": "string"},
                    "remotePath": {"type": "string", "description": "默认 /tmp/drmscreen64"},
                    "mode": {"type": "string", "description": "默认 0755"},
                    "confirmToken": {"type": "string", "description": "L1 确认令牌（先 dry-run 获取）"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L1",
            handler=probe_push,
        )
    )
    registry.register(
        Tool(
            name="probe_collect",
            description="运行设备侧探针采集（DRM 帧读回 → pull → PNG）。写操作。",
            input_schema={
                "type": "object",
                "required": ["remotePath"],
                "properties": {
                    "remotePath": {"type": "string"},
                    "args": {"type": "array", "items": {"type": "string"}},
                    "timeoutMs": {"type": "integer", "description": "探针运行超时"},
                    "pullLocal": {"type": "string", "description": "PNG 本地保存路径，缺省自动生成"},
                    "maxWidth": {"type": "integer", "description": "等比缩放到最大宽"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L1",
            handler=probe_collect,
        )
    )
    registry.register(
        Tool(
            name="probe_status",
            description="探针/工具就绪自检（存在/可执行/架构匹配，F6 自带自检）。只读。",
            input_schema={
                "type": "object",
                "properties": {"remotePath": {"type": "string"}, "serial": SERIAL_ARG},
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=probe_status,
        )
    )


# ---- 辅助 ----

def _rm_remote_best_effort(ctx: Any, serial: str, remote_path: str) -> bool:
    """尽力删除设备侧临时文件（`rm -f`，argv 数组，绝不拼 shell 串）。

    仅用于清理本链路产生的临时帧；任何失败都只记录为 False，绝不抛出（不得把
    已成功的截图结果改成错误）。/tmp 是 tmpfs，不清理会随 reboot 自然消失，但
    为免单次会话内堆积仍尽力删除。
    """
    try:
        res = run_shell(ctx, serial, "rm", "-f", remote_path, timeout_ms=None)
        return res.exit_code == 0
    except Exception:
        return False


def _under_data(path: str) -> bool:
    p = str(path).rstrip("/")
    return p == "/data" or p.startswith("/data/")


def _is_octal_mode(mode: str) -> bool:
    m = str(mode).lstrip("0oO")
    return len(m) > 0 and len(m) <= 4 and all(c in "01234567" for c in m)


def _sha256_file(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()
