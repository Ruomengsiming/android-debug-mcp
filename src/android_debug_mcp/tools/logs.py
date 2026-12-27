"""logs 工具族（§2.4）：logs_dmesg / logs_logcat / logs_bugreport / logs_screenshot / logs_screenrecord。

- logs_dmesg：**禁止 dmesg -c**（R16/F29 销毁证据），只 `dmesg > 文件` 后 pull；recovery 直接 root。
- logs_logcat / bugreport / screenshot / screenrecord：**系统域**（§2.4 前置条件）。
- screenrecord 后台 + 定时停止（F5：长任务不占前台 220 s 上限）。
"""

from __future__ import annotations

import os
import struct
import time
from typing import Any, Dict, List, Optional

from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from . import shell as shell_mod
from ._common import (
    ANNOT_READ,
    ANNOT_WRITE,
    SERIAL_ARG,
    arg_bool,
    arg_int,
    arg_str,
    full_snapshot,
    push_script,
    read_only_snapshot,
    remote_tmp_path,
    require_mode_readonly,
    run_script_checked,
    run_shell,
    state_mgr,
    wait_file_stable,
)

_DMESG_DUMP = """#!/system/bin/sh
# dmesg_dump.sh <out> <filter> <tail>
# 禁止 dmesg -c（R16/F29）；只 dmesg > 文件。
# adb shell 丢弃空字符串参数 → filter 用哨兵 "-" 占位（防错位）。
dmesg > "$1" 2>/dev/null
rc=$?
if [ "$rc" -ne 0 ]; then
  echo "dmesg_rc=$rc"
  exit "$rc"
fi
if [ -n "$2" ] && [ "$2" != "-" ]; then
  grep -E "$2" "$1" > "$1.f" 2>/dev/null
  mv "$1.f" "$1"
fi
if [ -n "$3" ] && [ "$3" != "0" ]; then
  tail -n "$3" "$1" > "$1.t" 2>/dev/null
  mv "$1.t" "$1"
fi
echo "bytes=$(wc -c < "$1" 2>/dev/null | tr -d ' ')"
"""

_LOGCAT_DUMP = """#!/system/bin/sh
# logcat_dump.sh <out> <tag> <level> <pid> <buffer>
# adb shell 会丢弃空字符串参数 → 可选参数用哨兵 "-" 占位（"-"=空），防错位（MIX4 实机：
# 空参被丢后 $2 误取 buffer 值，logcat -d -s all:* 过滤出 0 行）。
out="$1"; tag="$2"; level="$3"; pid="$4"; buffer="$5"
[ "$tag" = "-" ] && tag=""
[ "$level" = "-" ] && level=""
[ "$pid" = "-" ] && pid=""
: > "$out"
args=""
if [ -n "$buffer" ]; then
  args="$args -b $buffer"
fi
if [ -n "$tag" ]; then
  if [ -n "$level" ]; then
    args="$args -s $tag:$level"
  else
    args="$args -s $tag:*"
  fi
fi
logcat -d $args > "$out" 2>/dev/null
if [ -n "$pid" ]; then
  awk -v p="$pid" '$3==p' "$out" > "$out.f" 2>/dev/null
  mv "$out.f" "$out"
fi
echo "bytes=$(wc -c < "$out" 2>/dev/null | tr -d ' ')"
"""

_BG_CMD = """#!/system/bin/sh
# cmd_bg.sh <cmd_script> <output> <pidfile>
: > "$2"
if command -v setsid >/dev/null 2>&1; then
  setsid sh "$1" > "$2" 2>&1 < /dev/null &
else
  sh "$1" > "$2" 2>&1 < /dev/null &
fi
echo $! > "$3"
echo started
"""


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="logs_dmesg",
            description="取证：dmesg（禁止 -c 销毁证据），只 dmesg > 文件后 pull。非 root 系统域 dmesg 不可读（U3）。",
            input_schema={
                "type": "object",
                "properties": {
                    "filter": {"type": "string", "description": "grep -E 过滤"},
                    "tail": {"type": "integer", "description": "末 N 行"},
                    "pullLocal": {"type": "string", "description": "本地拉取路径"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=logs_dmesg,
        )
    )
    registry.register(
        Tool(
            name="logs_logcat",
            description="logcat 过滤（系统域）。",
            input_schema={
                "type": "object",
                "properties": {
                    "tag": {"type": "string", "description": "日志 tag"},
                    "level": {"type": "string", "enum": ["V", "D", "I", "W", "E", "F"]},
                    "pid": {"type": "integer"},
                    "tail": {"type": "integer"},
                    "buffer": {"type": "string", "enum": ["main", "system", "crash", "radio", "all"], "description": "默认 all"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=logs_logcat,
        )
    )
    registry.register(
        Tool(
            name="logs_bugreport",
            description="抓 bugreport（系统域）；后台 + 定时等待（F5）。",
            input_schema={
                "type": "object",
                "properties": {
                    "pullLocal": {"type": "string"},
                    "timeoutMs": {"type": "integer", "description": "后台等待"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=logs_bugreport,
        )
    )
    registry.register(
        Tool(
            name="logs_screenshot",
            description="截图（screencap）并拉回（系统域）。",
            input_schema={
                "type": "object",
                "properties": {
                    "pullLocal": {"type": "string"},
                    "display": {"type": "integer", "description": "screencap display ID（缺省=默认显示器，不传 -d）"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=logs_screenshot,
        )
    )
    registry.register(
        Tool(
            name="logs_screenrecord",
            description="录屏（screenrecord），后台跑、定时停止（系统域）。默认 dry-run。",
            input_schema={
                "type": "object",
                "properties": {
                    "durationSec": {"type": "integer", "description": "1–180，默认 30"},
                    "pullLocal": {"type": "string"},
                    "bitrate": {"type": "integer"},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=logs_screenrecord,
        )
    )


def logs_dmesg(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    filter_ = params.get("filter")
    if filter_ is not None and not isinstance(filter_, str):
        raise MCPError(
            ErrorCode.INVALID_ARG, "filter 必须为 string", hint="传 grep -E 正则", level="L0", actionable="blocker"
        )
    tail = arg_int(params, "tail", default=None)
    pull_local = arg_str(params, "pullLocal")

    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    mode = base.get("mode")
    # 非 recovery 域需 root（非 root 系统侧 dmesg 属能力缺失 U3）。
    if mode != "recovery":
        snap = full_snapshot(ctx, for_write=True, serial=serial)
        state = state_mgr(ctx)
        if state is not None:
            state.require_root(snap, "logs_dmesg")

    out_path = remote_tmp_path(base, ".adm_dmesg.txt")
    remote = remote_tmp_path(base, ".adm_dmesg_dump.sh")
    push_script(ctx, serial, _DMESG_DUMP, remote)
    # 不用 run_script_checked：dmesg 非 root 失败是「能力缺失 U3」而非路径/执行问题，
    # 必须映射为 NO_ROOT（checked 会把它误报成 BUSINESS_FAILURE，hint 误导）。
    res = ctx.transport.run_remote_script(
        serial, remote, [out_path, filter_ or "-", str(tail or 0)], timeout_ms=None
    )
    if res.exit_code != 0:
        # exit 127/126 = 辅助脚本缺失（不是 NO_ROOT），先按 TOOL_MISSING 报诚实错误。
        if res.exit_code in (126, 127):
            raise MCPError(
                ErrorCode.TOOL_MISSING,
                f"缺设备端辅助脚本: dmesg 采集脚本（exit={res.exit_code}，{remote} 不存在或不可执行）",
                hint="先 probe_push / 确认落盘前置：system 态脚本放 /data/local/tmp（recovery 用 /tmp）；reboot 后 /tmp 清空需重推",
                evidence={"remote": remote, "exitCode": res.exit_code, "stderr": res.stderr[:256]},
                level="L0",
                actionable="blocker",
            )
        raise MCPError(
            ErrorCode.NO_ROOT,
            f"dmesg 不可读（exit={res.exit_code}）",
            hint="改用 root 域（magisk su）读 dmesg；非 root 系统下 dmesg 读不到属能力缺失，不是故障",
            evidence={"exitCode": res.exit_code, "stderr": res.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    info = _file_info(ctx, serial, out_path, base=base)
    bytes_ = info.get("bytes", 0)
    if not pull_local:
        # 未指定 pullLocal：拉到当前目录临时文件，返回路径。
        import tempfile
        fd, local = tempfile.mkstemp(prefix="adm_dmesg_", suffix=".txt")
        os.close(fd)
        pull_local = local
    res_pull = ctx.transport.pull(serial, out_path, pull_local, timeout_ms=None)
    if res_pull.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"dmesg 拉取失败（设备在场，pull 未成功）: {out_path}",
            hint="检查设备可达性与 pullLocal 可写",
            evidence={"remotePath": out_path, "stderr": res_pull.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    return {"localPath": pull_local, "bytes": bytes_, "filtered": bool(filter_)}


def logs_logcat(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    tag = params.get("tag")
    if tag is not None:
        if not isinstance(tag, str) or not _safe_token(tag):
            raise MCPError(
                ErrorCode.INVALID_ARG,
                f"tag 非法: {tag}",
                hint="tag 仅允许字母数字 . _ -",
                evidence={"tag": tag},
                level="L0",
                actionable="blocker",
            )
    level = arg_str(params, "level", choices=["V", "D", "I", "W", "E", "F"])
    pid = arg_int(params, "pid", default=None)
    tail = arg_int(params, "tail", default=None)
    buffer_ = arg_str(params, "buffer", default="all", choices=["main", "system", "crash", "radio", "all"])

    base = require_mode_readonly(ctx, ("system",), "logs_logcat", arg_str(params, "serial"))
    serial = base["serial"]

    out_path = remote_tmp_path(base, ".adm_logcat.txt")
    remote = remote_tmp_path(base, ".adm_logcat_dump.sh")
    push_script(ctx, serial, _LOGCAT_DUMP, remote)
    res = run_script_checked(
        ctx,
        serial,
        remote,
        # 可选参数必须传哨兵 "-" 而非空串：adb shell 会丢弃空字符串参数（MIX4 实机验证
        # argc 从 5 变 2），导致剩余参数左移错位 → logcat -s all:* 静默 0 行。
        [out_path, tag or "-", level or "-", str(pid) if pid is not None else "-", buffer_],
        timeout_ms=None,
        what="logcat 采集脚本",
    )
    if res.exit_code != 0:
        # run_script_checked 已抛错；此处仅作防御（exit 127=缺脚本，非可重试）。
        if res.exit_code in (126, 127):
            raise MCPError(
                ErrorCode.TOOL_MISSING,
                f"缺设备端辅助脚本: logcat 采集脚本（exit={res.exit_code}）",
                hint="先 probe_push / 确认落盘前置：system 态脚本放 /data/local/tmp",
                evidence={"exitCode": res.exit_code, "stderr": res.stderr[:256]},
                level="L0",
                actionable="blocker",
            )
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"logcat 失败（exit={res.exit_code}）",
            hint="检查 buffer 是否有效；系统域 logcat 应可读",
            evidence={"exitCode": res.exit_code, "stderr": res.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    text = _cat(ctx, serial, out_path)
    lines = _parse_logcat(text)
    if tail is not None:
        lines = lines[-tail:]
    return {"lines": lines}


def logs_bugreport(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    pull_local = arg_str(params, "pullLocal")
    timeout_ms = arg_int(params, "timeoutMs", default=None)
    base = require_mode_readonly(ctx, ("system",), "logs_bugreport", arg_str(params, "serial"))
    serial = base["serial"]
    remote_zip = remote_tmp_path(base, ".adm_bugreport.zip")
    job = _start_bg_cmd(ctx, serial, "bugreport " + remote_zip, remote_zip, base)
    info = wait_file_stable(ctx, serial, remote_zip, timeout_ms=timeout_ms, base=base)
    if not info.get("exists"):
        raise MCPError(
            ErrorCode.SHELL_TIMEOUT,
            "bugreport 未产出 zip",
            hint="bugreport 可能超时或域不支持；检查后台状态",
            evidence={"remote": remote_zip, "jobId": job, "info": info},
            level="L0",
            actionable="retryable",
        )
    if not pull_local:
        import tempfile
        fd, local = tempfile.mkstemp(prefix="adm_bugreport_", suffix=".zip")
        os.close(fd)
        os.unlink(local)
        pull_local = local
    res = ctx.transport.pull(serial, remote_zip, pull_local, timeout_ms=None)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"bugreport 拉取失败（设备在场，pull 未成功）: {remote_zip}",
            hint="检查设备可达性与 pullLocal 可写",
            evidence={"remote": remote_zip, "stderr": res.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    return {"localPath": pull_local, "bytes": info.get("bytes", 0)}


def logs_screenshot(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    pull_local = arg_str(params, "pullLocal")
    display = arg_int(params, "display", default=None)
    base = require_mode_readonly(ctx, ("system",), "logs_screenshot", arg_str(params, "serial"))
    serial = base["serial"]
    remote_png = remote_tmp_path(base, ".adm_screenshot.png")
    argv = ["screencap", remote_png]
    if display is not None:
        argv = ["screencap", "-d", str(display), remote_png]
    res = run_shell(ctx, serial, *argv)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.WRONG_MODE,
            f"screencap 失败（exit={res.exit_code}）",
            hint="recovery 可能无 screencap；仅系统域",
            evidence={"exitCode": res.exit_code, "stderr": res.stderr[:256]},
            level="L0",
            actionable="retryable",
        )
    if not pull_local:
        import tempfile
        fd, local = tempfile.mkstemp(prefix="adm_screenshot_", suffix=".png")
        os.close(fd)
        os.unlink(local)
        pull_local = local
    res_pull = ctx.transport.pull(serial, remote_png, pull_local, timeout_ms=None)
    if res_pull.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"截图拉取失败（设备在场，pull 未成功）: {remote_png}",
            hint="检查设备可达性与 pullLocal 可写",
            evidence={"remote": remote_png, "stderr": res_pull.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    width, height = _png_size(pull_local)
    return {"localPath": pull_local, "bytes": os.path.getsize(pull_local), "width": width, "height": height}


def logs_screenrecord(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    duration = arg_int(params, "durationSec", default=30, min=1, max=180)
    pull_local = arg_str(params, "pullLocal")
    bitrate = arg_int(params, "bitrate", default=None)
    confirm_token = arg_str(params, "confirmToken")
    base = require_mode_readonly(ctx, ("system",), "logs_screenrecord", arg_str(params, "serial"))
    serial = base["serial"]
    policy = ctx.policy if hasattr(ctx, "policy") else None
    remote_mp4 = remote_tmp_path(base, ".adm_screenrecord.mp4")
    plan = {"tool": "logs_screenrecord", "durationSec": duration, "remoteFile": remote_mp4, "bitrate": bitrate}
    if policy is not None:
        decision = policy.enforce(
            "L2", tool="logs_screenrecord", plan=plan, dry_run=confirm_token is None, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]
    cmd = f"screenrecord --time-limit {duration}"
    if bitrate is not None:
        cmd += f" --bit-rate {bitrate}"
    cmd += " " + remote_mp4
    job = _start_bg_cmd(ctx, serial, cmd, remote_mp4, base)
    info = wait_file_stable(ctx, serial, remote_mp4, timeout_ms=duration * 1000 + 60000, base=base)
    if not info.get("exists"):
        raise MCPError(
            ErrorCode.SHELL_TIMEOUT,
            "screenrecord 未产出 mp4",
            hint="检查域与 screenrecord 支持；后台状态",
            evidence={"remote": remote_mp4, "jobId": job, "info": info},
            level="L0",
            actionable="retryable",
        )
    if not pull_local:
        import tempfile
        fd, local = tempfile.mkstemp(prefix="adm_screenrecord_", suffix=".mp4")
        os.close(fd)
        os.unlink(local)
        pull_local = local
    res = ctx.transport.pull(serial, remote_mp4, pull_local, timeout_ms=None)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"录屏拉取失败（设备在场，pull 未成功）: {remote_mp4}",
            hint="检查设备可达性与 pullLocal 可写",
            evidence={"remote": remote_mp4, "stderr": res.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    return {"localPath": pull_local, "bytes": os.path.getsize(pull_local), "durationSec": duration}


# ---- 辅助 ----

def _safe_token(value: str) -> bool:
    return all(c.isalnum() or c in "._-" for c in value)


def _cat(ctx: Any, serial: str, remote: str) -> str:
    res = run_shell(ctx, serial, "cat", remote)
    if res.exit_code != 0:
        return ""
    return res.stdout


def _file_info(ctx: Any, serial: str, remote: str, *, base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    from ._common import file_info
    return file_info(ctx, serial, remote, base=base)


def _start_bg_cmd(ctx: Any, serial: str, cmdline: str, output: str, base: Optional[Dict[str, Any]]) -> str:
    """把一条设备命令写成脚本落盘后后台执行（命令内容受信/白名单构造，不含用户输入注入）。"""
    script_content = "#!/system/bin/sh\n" + cmdline + "\n"
    script_remote = remote_tmp_path(base, ".adm_cmd_" + _token() + ".sh")
    push_script(ctx, serial, script_content, script_remote)
    return shell_mod.start_bg_job(ctx, serial, script_remote, [], output, "shell")


def _token() -> str:
    import uuid
    return uuid.uuid4().hex[:8]


def _parse_logcat(text: str) -> List[Dict[str, Any]]:
    lines: List[Dict[str, Any]] = []
    for line in (text or "").splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        date, time_s, pid, tid, level, rest = parts
        tag, _, msg = rest.partition(":")
        lines.append(
            {"ts": f"{date} {time_s}", "pid": int(pid) if pid.isdigit() else None,
             "tid": int(tid) if tid.isdigit() else None, "level": level, "tag": tag.strip(), "msg": msg.strip()}
        )
    return lines


def _png_size(path: str) -> tuple:
    try:
        with open(path, "rb") as handle:
            head = handle.read(24)
        if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n":
            width, height = struct.unpack(">II", head[16:24])
            return width, height
    except OSError:
        pass
    return None, None
