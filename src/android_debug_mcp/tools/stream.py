"""stream 工具族：跑脚本时实时看日志（shell_stream_start / shell_stream_read / shell_stream_stop）。

设计取向（「绝不冒充成功」的延伸）：
- **不推送、不冒充流式**：设备侧只负责落盘，主机侧按行游标增量拉取。server.py 是单线程
  阻塞 stdio 循环，一次 tool call 执行期间不会再读 stdin —— 只有 start 立即返回、
  read 每次调用都短，调用方「先 start 再循环 poll 同一流」才成立。
- 通道不可用一律结构化上报 reason（WRONG_MODE / NO_LOGCAT / NO_DMESG / NO_ROOT），
  绝不用空 lines 假装「没有数据」。
- 内核通道**绝不使用 dmesg -c / -C**（R16/F29 销毁证据），也不依赖各机型支持不一的 dmesg -w，
  改为「整表 dump + kmsg 时间戳去重追加」。
- 游标 = 已交付的**完整行数**：wc -l 只数换行符，末尾半行不计入 → 游标天然落在整行处，
  不会切坏半行，也不受 UTF-8 多字节影响。
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from . import shell as shell_mod
from ._common import (
    ANNOT_READ,
    ANNOT_WRITE,
    SERIAL_ARG,
    arg_int,
    arg_list,
    arg_str,
    full_snapshot,
    policy_engine,
    push_script,
    read_only_snapshot,
    remote_tmp_path,
    run_script_checked,
    state_mgr,
)

# 通道全集。script 是主体（用户脚本输出），system/kernel 是旁路。
_CHANNELS = ("script", "system", "kernel")

# 流注册表：streamId → 通道落点与游标（跨调用共享，随进程生命周期，与 shell.py 的 _JOBS 同构）。
_STREAMS: Dict[str, Dict[str, Any]] = {}

_READ = """#!/system/bin/sh
# stream_read.sh <file> <skip_lines> <max_lines>
# 头协议：STATE / TOTAL / LINES / END，随后是数据行。
# 游标 = 已交付的**完整行数**：wc -l 只数 '\\n'，末尾半行不计入 → 游标天然落在整行处，
# 不会切坏半行，也不受 UTF-8 多字节影响。
f="$1"; skip="$2"; maxl="$3"
if [ ! -f "$f" ]; then
  echo "STATE missing"
  echo "TOTAL 0"
  echo "LINES 0"
  echo "END"
  exit 0
fi
total=$(wc -l < "$f" 2>/dev/null | tr -d ' ')
[ -z "$total" ] && total=0
echo "STATE ok"
echo "TOTAL $total"
if [ "$total" -le "$skip" ]; then
  echo "LINES 0"
  echo "END"
  exit 0
fi
want=$((total - skip))
[ "$want" -gt "$maxl" ] && want=$maxl
echo "LINES $want"
echo "END"
tail -n +$((skip + 1)) "$f" | head -n "$want"
"""

_SUPERVISE = """#!/system/bin/sh
# stream_supervise.sh <cmd_script> <out> <cap_bytes> <capflag>
# 采集器子进程 + 体积看门狗：超 cap 即 TERM/KILL **整个子进程组**并写 capflag。
# 不截断活跃 fd —— 那会在文件里留稀疏空洞，读数就成假数据。
# 子进程用 setsid 另开进程组：logcat 是它的孙进程，只杀 sh 壳会留下孤儿继续写日志。
# 内核轮询器由 su 拉起、是 root 进程且在别的进程组，须经 su 按 $out.poller.pid 补杀。
out="$2"
if command -v setsid >/dev/null 2>&1; then
  setsid sh "$1" >> "$out" 2>&1 < /dev/null &
else
  sh "$1" >> "$out" 2>&1 < /dev/null &
fi
child=$!
echo "$child" > "$out.child.pid"
while kill -0 "$child" 2>/dev/null; do
  sz=$(wc -c < "$out" 2>/dev/null | tr -d ' ')
  if [ -n "$sz" ] && [ "$sz" -ge "$3" ]; then
    kill -TERM -- -"$child" 2>/dev/null
    kill -TERM "$child" 2>/dev/null
    if [ -f "$out.poller.pid" ]; then
      pp=$(cat "$out.poller.pid" 2>/dev/null)
      [ -n "$pp" ] && su -c "kill -TERM -- -$pp" 2>/dev/null
    fi
    sleep 1
    kill -KILL -- -"$child" 2>/dev/null
    kill -KILL "$child" 2>/dev/null
    if [ -f "$out.poller.pid" ]; then
      pp=$(cat "$out.poller.pid" 2>/dev/null)
      [ -n "$pp" ] && su -c "kill -KILL -- -$pp" 2>/dev/null
    fi
    echo "cap_exceeded" > "$4"
    exit 0
  fi
  sleep 1
done
"""

_LAUNCH = """#!/system/bin/sh
# stream_launch.sh <supervise> <cmd_script> <out> <cap_bytes> <capflag> <pidfile>
: > "$3"
: > "$5"
: > "$6"
if command -v setsid >/dev/null 2>&1; then
  setsid sh "$1" "$2" "$3" "$4" "$5" < /dev/null > /dev/null 2>&1 &
else
  sh "$1" "$2" "$3" "$4" "$5" < /dev/null > /dev/null 2>&1 &
fi
# $! = 采集器进程组组长（setsid 后 PGID == pid）：停止时按进程组杀才能连子进程一起带走。
echo $! > "$6"
echo started
"""

_STATUS = """#!/system/bin/sh
# stream_status.sh <pidfile> <out> <capflag>
# 存活判据 = pidfile 里的组长进程是否还在（kill -0 只探测，不发信号）。
# 不用 pkill -f <路径>：toybox 0.8.9 不支持 -0，且 -f 会把状态脚本自己也匹配上。
pid=$(cat "$1" 2>/dev/null)
if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
  echo "alive=yes"
else
  echo "alive=no"
fi
if [ -s "$3" ]; then
  echo "stopped=$(cat "$3" 2>/dev/null)"
fi
echo "bytes=$(wc -c < "$2" 2>/dev/null | tr -d ' ')"
"""

_STOP = """#!/system/bin/sh
# stream_stop.sh <pidfile> <capflag> <reason> <out>
# 三类进程要一起带走，否则会留下孤儿继续写日志（真机实测会漏）：
#   1) 采集器子进程组 —— 子进程 setsid 另开组，logcat 是它的孙进程
#   2) supervisor 自己（pidfile 里的组长）
#   3) 内核轮询器 —— su 拉起的 root 进程，shell 用户 kill 不动，必须经 su
pid=$(cat "$1" 2>/dev/null)
out="$4"
cp=$(cat "$out.child.pid" 2>/dev/null)
pp=$(cat "$out.poller.pid" 2>/dev/null)
if [ -n "$cp" ]; then
  kill -TERM -- -"$cp" 2>/dev/null
  kill -TERM "$cp" 2>/dev/null
fi
if [ -n "$pid" ]; then
  kill -TERM -- -"$pid" 2>/dev/null
fi
if [ -n "$pp" ]; then
  su -c "kill -TERM -- -$pp" 2>/dev/null || kill -TERM -- -"$pp" 2>/dev/null
fi
i=0
while [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && [ "$i" -lt 5 ]; do
  sleep 1
  i=$((i + 1))
done
if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
  kill -KILL -- -"$pid" 2>/dev/null
  echo "stopped=killed"
else
  echo "stopped=term"
fi
if [ -n "$cp" ]; then
  kill -KILL -- -"$cp" 2>/dev/null
  kill -KILL "$cp" 2>/dev/null
fi
if [ -n "$pp" ]; then
  su -c "kill -KILL -- -$pp" 2>/dev/null || kill -KILL -- -"$pp" 2>/dev/null
fi
echo "$3" > "$2"
"""

_HAS_CMD = """#!/system/bin/sh
# has_cmd.sh <name>
if command -v "$1" >/dev/null 2>&1; then
  echo "has=1"
else
  echo "has=0"
fi
"""

_LOGCAT_CMD = """#!/system/bin/sh
# logcat follow（不带 -d）；由 supervisor 落盘并看门狗限容。
logcat -v threadtime
"""

# 用原始字符串 + 占位符 str.replace：脚本里有 awk 的 `%.6f`，用 % 格式化会直接抛 ValueError。
_KMSG_TEMPLATE = r"""#!/system/bin/sh
# kmsg_poll.sh —— 内核日志增量采集（整表 dump + kmsg 时间戳去重追加）。
# **绝不清空内核环形缓冲**（R16/F29 销毁证据，故本脚本不含任何 clear 参数）；
# 也不依赖各机型支持不一的 follow 参数，一律整表 dump + 时间戳去重。
out="__OUT__"
iv="__INTERVAL__"
st="__STATE__"
# 记录自身 pid：系统域经 su 拉起时轮询器落在**新进程组**（PGID == 自身 pid），
# 停止/超限只能按这个 pid 杀整个组，否则留下孤儿继续写日志（真机实测会漏）。
echo $$ > "$out.poller.pid"
tmp="$out.cur"
last=""
[ -f "$st" ] && last=$(cat "$st" 2>/dev/null)
while :; do
  if ! dmesg > "$tmp" 2>/dev/null; then
    rm -f "$tmp"
    break
  fi
  maxt=$(awk 'match($0, /^\[ *[0-9]+\.[0-9]+\]/) { t = substr($0, RSTART + 1, RLENGTH - 2) + 0; if (t > m) m = t } END { if (m != "") printf "%.6f", m }' "$tmp")
  if [ -n "$last" ] && [ -n "$maxt" ]; then
    back=$(awk -v a="$maxt" -v b="$last" 'BEGIN { print (a + 0 < b + 0) ? 1 : 0 }')
    if [ "$back" = "1" ]; then
      echo "anchor_reset" > "$st.reset"
      last=""
    fi
  fi
  if [ -z "$last" ]; then
    cat "$tmp" >> "$out"
  else
    awk -v L="$last" 'match($0, /^\[ *[0-9]+\.[0-9]+\]/) { t = substr($0, RSTART + 1, RLENGTH - 2) + 0; if (t > L + 0) print }' "$tmp" >> "$out"
  fi
  if [ -n "$maxt" ]; then
    last="$maxt"
    printf '%s' "$last" > "$st"
  fi
  rm -f "$tmp"
  sleep "$iv"
done
"""


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="shell_stream_start",
            description=(
                "跑脚本时实时看日志：设备侧落盘 + 主机侧按行游标增量读取（不推送、不冒充流式）。"
                "三通道 script（脚本 stdout+stderr）/ system（logcat follow）/ kernel（dmesg）。默认 dry-run。"
            ),
            input_schema={
                "type": "object",
                "required": ["remotePath"],
                "properties": {
                    "remotePath": {"type": "string", "description": "设备上已存在的脚本路径（先前 push）"},
                    "args": {"type": "array", "items": {"type": "string"}, "description": "脚本位置参数"},
                    "channels": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(_CHANNELS)},
                        "description": "缺省三通道全开；必须含 script（主体通道）",
                    },
                    "confirmToken": {"type": "string", "description": "L2 确认令牌"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=shell_stream_start,
        )
    )
    registry.register(
        Tool(
            name="shell_stream_read",
            description=(
                "增量读取日志通道（按行游标，只读 L0，可自由循环轮询不需确认令牌）。"
                "每通道返回 lines/cursor/total/pending/alive/state；不可用通道如实给 reason。"
            ),
            input_schema={
                "type": "object",
                "required": ["streamId"],
                "properties": {
                    "streamId": {"type": "string", "description": "shell_stream_start 返回的 streamId"},
                    "channels": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(_CHANNELS)},
                        "description": "缺省读全部通道",
                    },
                    "maxLines": {"type": "integer", "description": "本次最多交付行数（clamp 到 stream.read_max_lines）"},
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=shell_stream_read,
        )
    )
    registry.register(
        Tool(
            name="shell_stream_stop",
            description=(
                "停止流并上报每通道剩余未读行数（不推进游标）：调用方据此再 read 一次收尾。默认 dry-run。"
            ),
            input_schema={
                "type": "object",
                "required": ["streamId"],
                "properties": {
                    "streamId": {"type": "string"},
                    "reason": {"type": "string", "description": "停止原因（写进 cap 标记文件，便于事后取证）"},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌"},
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=shell_stream_stop,
        )
    )


# ---- 工具实现 ----

def shell_stream_start(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    remote_path = arg_str(params, "remotePath", required=True)
    args = arg_list(params, "args", default=[]) or []
    raw_channels = arg_list(params, "channels", default=None)
    confirm_token = arg_str(params, "confirmToken")

    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    mode = base.get("mode", "unknown")

    # 闸二：脚本语义扫描不能跳过 —— 采集器跑的就是这个脚本，语义风险与前台执行一致。
    content = shell_mod.read_script(ctx, serial, remote_path)
    policy = policy_engine(ctx)
    if policy is not None:
        policy.check_script(content, action="run")

    channels = _resolve_channels(raw_channels, require_script=True)

    token = uuid.uuid4().hex[:8]
    cap = int(ctx.config.get_policy("stream.max_file_bytes"))

    # plan 只含确定量（不含 token 派生的文件路径）：否则 dry-run 与 execute 两次调用
    # 的计划哈希不同 → 合法令牌被判「计划已变」。
    plan = {
        "tool": "shell_stream_start",
        "remotePath": remote_path,
        "args": list(args),
        "channels": channels,
        "mode": mode,
    }
    # 审批必须在真正启动任何采集器之前：dry-run 直接回显计划，设备侧一动不动。
    if policy is not None:
        decision = policy.enforce(
            "L2", tool="shell_stream_start", plan=plan, dry_run=confirm_token is None, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    started: Dict[str, Dict[str, Any]] = {}
    if "script" in channels:
        script_paths = _paths(base, token, "script")
        job_id = shell_mod.start_bg_job(ctx, serial, remote_path, args, script_paths["file"], "shell")
        started["script"] = {"available": True, "file": script_paths["file"], "jobId": job_id, "reason": None}
    if "system" in channels:
        started["system"] = _start_system(ctx, serial, base, token, mode, cap)
    if "kernel" in channels:
        started["kernel"] = _start_kernel(ctx, serial, base, token, mode, cap)

    cursor = {name: 0 for name in _CHANNELS}
    _STREAMS[token] = {
        "serial": serial,
        "base": base,
        "mode": mode,
        "startedAt": time.time(),
        "channels": started,
        "cursor": dict(cursor),
    }
    return {
        "streamId": token,
        "serial": serial,
        "mode": mode,
        "channels": started,
        "cursor": cursor,
        "maxLinesPerRead": int(ctx.config.get_policy("stream.read_max_lines")),
        "maxFileBytes": cap,
    }


def shell_stream_read(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    stream_id = arg_str(params, "streamId", required=True)
    stream = _get_stream(stream_id)
    serial = stream["serial"]
    base = stream["base"]

    max_policy = int(ctx.config.get_policy("stream.read_max_lines"))
    requested = _resolve_channels(arg_list(params, "channels", default=None), require_script=False)
    max_lines = arg_int(params, "maxLines", default=None)
    if max_lines is None:
        max_lines = max_policy
    max_lines = max(1, min(int(max_lines), max_policy))

    result: Dict[str, Any] = {}
    for channel in requested:
        info = stream["channels"].get(channel) or {}
        if not info.get("available"):
            entry: Dict[str, Any] = {
                "available": False,
                "reason": info.get("reason") or "NOT_STARTED",
                "lines": [],
            }
            if info.get("detail"):
                entry["detail"] = info["detail"]
            result[channel] = entry
            continue

        cursor = int(stream["cursor"].get(channel, 0))
        header, data = _read_once(ctx, serial, base, info["file"], cursor, max_lines)
        new_cursor = cursor + len(data)
        # 游标必须在这里推进：调用方不推进，就会重复交付同一批行。
        stream["cursor"][channel] = new_cursor
        total = _int_or_zero(header.get("TOTAL"))
        entry = {
            "available": True,
            "lines": data,
            "cursor": new_cursor,
            "total": total,
            "pending": max(total - new_cursor, 0),
            "alive": None,
            "state": header.get("STATE") or "unknown",
            "stopped": None,
            "bytes": 0,
            "exitCode": None,
        }
        if channel == "script":
            status = shell_mod.job_status(ctx, info["jobId"])
            entry["alive"] = status.get("alive")
            entry["exitCode"] = status.get("exitCode")
            entry["bytes"] = status.get("bytes", 0)
        else:
            status = _collector_status(ctx, serial, base, info)
            entry["alive"] = status["alive"]
            entry["stopped"] = status["stopped"]
            entry["bytes"] = status["bytes"]
        result[channel] = entry
    return {"streamId": stream_id, "channels": result, "maxLines": max_lines}


def shell_stream_stop(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    stream_id = arg_str(params, "streamId", required=True)
    reason = arg_str(params, "reason")
    confirm_token = arg_str(params, "confirmToken")
    stream = _get_stream(stream_id)
    serial = stream["serial"]
    base = stream["base"]

    plan = {"tool": "shell_stream_stop", "streamId": stream_id, "reason": reason or "stopped"}
    policy = policy_engine(ctx)
    if policy is not None:
        decision = policy.enforce(
            "L2", tool="shell_stream_stop", plan=plan, dry_run=confirm_token is None, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    result: Dict[str, Any] = {}
    for channel, info in stream["channels"].items():
        if not info.get("available"):
            result[channel] = {"stopped": None, "pending": 0, "reason": info.get("reason") or "NOT_STARTED"}
            continue
        if channel == "script":
            signaled = shell_mod.interrupt_job(ctx, info["jobId"], "TERM")
            stopped: Optional[str] = "term" if signaled else None
        else:
            stop_remote = remote_tmp_path(base, ".adm_stream_stop.sh")
            push_script(ctx, serial, _STOP, stop_remote)
            res = run_script_checked(
                ctx,
                serial,
                stop_remote,
                [info["pidFile"], info["capFlag"], reason or "stopped", info["file"]],
                timeout_ms=None,
                what="日志采集器停止脚本",
            )
            stopped = _parse_kv(res.stdout).get("stopped") or None
        # 探一次 TOTAL 让调用方知道还有多少行没读；maxLines=0 不交付数据、**不推进游标**。
        cursor = int(stream["cursor"].get(channel, 0))
        header, _data = _read_once(ctx, serial, base, info["file"], cursor, 0)
        result[channel] = {
            "stopped": stopped,
            "reason": reason or "stopped",
            "pending": max(_int_or_zero(header.get("TOTAL")) - cursor, 0),
        }
    return {"streamId": stream_id, "channels": result}


# ---- 通道启动 ----

def _start_system(
    ctx: Any, serial: str, base: Dict[str, Any], token: str, mode: str, cap: int
) -> Dict[str, Any]:
    if mode != "system":
        return {"available": False, "reason": "WRONG_MODE", "detail": "logcat 仅系统域（当前 mode=%s）" % mode}
    if not _has_cmd(ctx, serial, base, "logcat"):
        return {"available": False, "reason": "NO_LOGCAT", "detail": "设备上找不到 logcat 命令"}
    return _start_collector(ctx, serial, base, token, "system", _LOGCAT_CMD, cap)


def _start_kernel(
    ctx: Any, serial: str, base: Dict[str, Any], token: str, mode: str, cap: int
) -> Dict[str, Any]:
    if mode not in ("system", "recovery"):
        return {
            "available": False,
            "reason": "WRONG_MODE",
            "detail": "内核日志需系统域或 recovery 域（当前 mode=%s）" % mode,
        }
    if mode != "recovery":
        # 非 root 系统侧 dmesg 读不到属能力缺失（U3）。降级而非失败：脚本/系统通道照常可用。
        try:
            snap = full_snapshot(ctx, for_write=True, serial=serial)
            state = state_mgr(ctx)
            if state is not None:
                state.require_root(snap, "shell_stream_start")
        except MCPError as exc:
            return {"available": False, "reason": _code_str(exc), "detail": exc.message}
    if not _has_cmd(ctx, serial, base, "dmesg"):
        return {"available": False, "reason": "NO_DMESG", "detail": "设备上找不到 dmesg 命令"}

    paths = _paths(base, token, "kernel")
    state_path = remote_tmp_path(base, ".adm_stream_%s_kernel.state" % token)
    interval = int(ctx.config.get_policy("stream.kernel_poll_sec"))
    poller_text = (
        _KMSG_TEMPLATE.replace("__OUT__", paths["file"])
        .replace("__INTERVAL__", str(interval))
        .replace("__STATE__", state_path)
    )
    if mode == "recovery":
        # recovery 域 adb 即 uid=0，无需 su。
        return _start_collector(ctx, serial, base, token, "kernel", poller_text, cap)
    # 系统域：adb shell 用户读 dmesg 会 EPERM（真机报 klogctl: Permission denied），必须走 su。
    poller_remote = remote_tmp_path(base, ".adm_stream_%s_kernel.poller.sh" % token)
    push_script(ctx, serial, poller_text, poller_remote)
    wrapper = (
        "#!/system/bin/sh\n"
        "# 内核日志需 root：adb shell 用户读 dmesg 会 EPERM（真机报 klogctl: Permission denied）。\n"
        'exec su -c "sh %s"\n' % poller_remote
    )
    return _start_collector(ctx, serial, base, token, "kernel", wrapper, cap)


def _start_collector(
    ctx: Any, serial: str, base: Dict[str, Any], token: str, channel: str, cmd_text: str, cap: int
) -> Dict[str, Any]:
    """推送采集命令脚本 + supervisor + launcher 并拉起（采集器 setsid 分离，启动脚本立即返回）。"""
    paths = _paths(base, token, channel)
    sup_remote = remote_tmp_path(base, ".adm_stream_supervise.sh")
    launch_remote = remote_tmp_path(base, ".adm_stream_launch.sh")
    push_script(ctx, serial, cmd_text, paths["cmdScript"])
    push_script(ctx, serial, _SUPERVISE, sup_remote)
    push_script(ctx, serial, _LAUNCH, launch_remote)
    run_script_checked(
        ctx,
        serial,
        launch_remote,
        [
            sup_remote,
            paths["cmdScript"],
            paths["file"],
            str(cap),
            paths["capFlag"],
            paths["pidFile"],
        ],
        timeout_ms=None,
        what="日志采集器启动脚本",
    )
    return {"available": True, "reason": None, **paths}


# ---- 辅助 ----

def _paths(base: Optional[Dict[str, Any]], token: str, channel: str) -> Dict[str, str]:
    """落盘日志 / cap 标记 / 采集命令脚本 / 进程组 pid —— 全按 token+通道派生，多流并发互不踩。"""
    prefix = ".adm_stream_%s_%s" % (token, channel)
    return {
        "file": remote_tmp_path(base, prefix + ".log"),
        "capFlag": remote_tmp_path(base, prefix + ".stop"),
        "cmdScript": remote_tmp_path(base, prefix + ".cmd"),
        "pidFile": remote_tmp_path(base, prefix + ".pid"),
    }


def _resolve_channels(raw: Optional[List[str]], *, require_script: bool) -> List[str]:
    if raw is None:
        return list(_CHANNELS)
    unknown = [c for c in raw if c not in _CHANNELS]
    if unknown:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            "channels 含未知通道: %s" % ", ".join(unknown),
            hint="允许值: " + ", ".join(_CHANNELS),
            evidence={"given": list(raw), "choices": list(_CHANNELS)},
            level="L0",
            actionable="blocker",
        )
    if require_script and "script" not in raw:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            "channels 必须包含 script",
            hint="script 是主体通道（用户脚本的 stdout+stderr）；system/kernel 是旁路",
            evidence={"given": list(raw)},
            level="L0",
            actionable="blocker",
        )
    return [c for c in _CHANNELS if c in raw]


def _get_stream(stream_id: str) -> Dict[str, Any]:
    stream = _STREAMS.get(stream_id)
    if stream is None:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            "streamId 无效: %s" % stream_id,
            hint="用 shell_stream_start 返回的 streamId；登记表随进程生命周期，server 重启即失效",
            evidence={"streamId": stream_id},
            level="L0",
            actionable="blocker",
        )
    return stream


def _read_once(
    ctx: Any, serial: str, base: Dict[str, Any], file: str, cursor: int, max_lines: int
) -> Tuple[Dict[str, str], List[str]]:
    read_remote = remote_tmp_path(base, ".adm_stream_read.sh")
    push_script(ctx, serial, _READ, read_remote)
    res = run_script_checked(
        ctx,
        serial,
        read_remote,
        [file, str(cursor), str(max_lines)],
        timeout_ms=None,
        what="日志增量读取脚本",
    )
    return _parse_read(res.stdout)


def _collector_status(ctx: Any, serial: str, base: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    status_remote = remote_tmp_path(base, ".adm_stream_status.sh")
    push_script(ctx, serial, _STATUS, status_remote)
    res = run_script_checked(
        ctx,
        serial,
        status_remote,
        [info["pidFile"], info["file"], info["capFlag"]],
        timeout_ms=None,
        what="日志采集器状态脚本",
    )
    kv = _parse_kv(res.stdout)
    alive: Optional[bool] = None
    if "alive" in kv:
        alive = kv["alive"] == "yes"
    return {"alive": alive, "stopped": kv.get("stopped") or None, "bytes": _int_or_zero(kv.get("bytes"))}


def _has_cmd(ctx: Any, serial: str, base: Dict[str, Any], name: str) -> bool:
    remote = remote_tmp_path(base, ".adm_stream_has_cmd.sh")
    push_script(ctx, serial, _HAS_CMD, remote)
    res = run_script_checked(ctx, serial, remote, [name], timeout_ms=None, what="命令存在性探测脚本")
    return _parse_kv(res.stdout).get("has") == "1"


def _parse_read(stdout: str) -> Tuple[Dict[str, str], List[str]]:
    """解析 stream_read.sh 头协议：第一行恰好为 END 之前是 `key value` 头，之后全是数据行。

    **只按 "\\n" 切，不用 str.splitlines()**：后者还会在 \\v/\\f/\\x1c/\\u2028 等处断行，
    而设备侧游标用 `wc -l` 只数 "\\n" —— 主机多切一刀就会让游标越过实际行数、永久漏读
    （脚本 stdout 可以是任意字节，不是纯文本日志）。行尾 CR 单独剥掉，口径与 wc -l 对齐。
    """
    raw = (stdout or "").split("\n")
    if raw and raw[-1] == "":
        raw.pop()  # 末尾换行产生的空尾巴不是数据行
    lines = [line[:-1] if line.endswith("\r") else line for line in raw]
    header: Dict[str, str] = {}
    end_index: Optional[int] = None
    for index, line in enumerate(lines):
        if line.strip() == "END":
            end_index = index
            break
        parts = line.strip().split(None, 1)
        if not parts:
            continue
        header[parts[0]] = parts[1] if len(parts) > 1 else ""
    if end_index is None:
        # 没见到 END：协议不完整，绝不把剩余内容当数据行（否则会静默吞/错切）。
        return header, []
    return header, lines[end_index + 1:]


def _parse_kv(stdout: str) -> Dict[str, str]:
    """逐行 `k=v` 解析（设备侧脚本的状态协议）。"""
    out: Dict[str, str] = {}
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


def _int_or_zero(raw: Any) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return 0


def _code_str(exc: Any) -> str:
    return str(getattr(exc.code, "value", str(exc.code)))
