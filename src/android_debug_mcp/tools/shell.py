"""shell 工具族（§2.2）：shell_run / shell_bg_start / shell_bg_wait / shell_bg_logs / shell_interrupt。

工程约束（§2.2 头部）：
- 设备侧命令**一律脚本落盘**（stage→push→run），`shell_run` 只接受 remotePath，
  绝不接收内联命令字符串（G1）。
- 前台 `adb shell` 有 ~220 s 硬上限（F5/G4）：`timeoutMs` 不得超过 `transport.shell_hard_cap_ms`，
  超限直接 SHELL_TIMEOUT，改后台 + 文件轮询。
- 业务层不自动重试（§7）。
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Any, Dict, List, Optional

from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from ._common import (
    ANNOT_READ,
    ANNOT_WRITE,
    SERIAL_ARG,
    arg_bool,
    arg_int,
    arg_list,
    arg_str,
    full_snapshot,
    policy_engine,
    read_only_snapshot,
    remote_tmp_path,
    run_script_checked,
    run_shell,
    stage_push_run,
)

# 设备侧助手脚本落盘位置由 `remote_tmp_path(base, "<name>")` 按域现算：system 态无 /tmp
# （实测 MIX4 adb push 到 /tmp 落不了盘 → exit 127/空 stdout），recovery 态才有 /tmp。
# 模块级常量写死 /tmp 是故障源头，故不保留常量。

# 后台作业注册表：jobId → 设备侧落点（跨调用共享，随进程生命周期）。
_JOBS: Dict[str, Dict[str, Any]] = {}

_BG_LAUNCH = """#!/system/bin/sh
# bg_launch.sh <script> <output> <pidfile> <exitfile>
: > "$2"
: > "$4"
if command -v setsid >/dev/null 2>&1; then
  setsid sh %(wrap)s "$1" "$4" > "$2" 2>&1 < /dev/null &
else
  sh %(wrap)s "$1" "$4" > "$2" 2>&1 < /dev/null &
fi
echo $! > "$3"
echo started
"""

_BG_WRAP = """#!/system/bin/sh
# bg_wrap.sh <script> <exitfile>
sh "$1"
echo $? > "$2"
"""

_BG_STATUS = """#!/system/bin/sh
# bg_status.sh <pidfile> <output> <exitfile>
pid=$(cat "$1" 2>/dev/null)
if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
  echo "alive=yes"
else
  echo "alive=no"
fi
if [ -s "$3" ]; then
  echo "exitCode=$(cat "$3" 2>/dev/null)"
fi
echo "bytes=$(wc -c < "$2" 2>/dev/null | tr -d ' ')"
"""

_BG_TAIL = """#!/system/bin/sh
# bg_tail.sh <output> <n|all>
if [ -f "$1" ]; then
  if [ -n "$2" ] && [ "$2" != "all" ]; then
    tail -n "$2" "$1" 2>/dev/null
  else
    cat "$1" 2>/dev/null
  fi
fi
"""

_BG_SIGNAL = """#!/system/bin/sh
# bg_signal.sh <pidfile> <script> <sig>
# setsid 让后台作业自成进程组（PGID == pidfile 里的 pid）→ 杀进程组才能把 wrap 壳
# 和它跑的用户脚本一起带走；只杀 pid 会留下孤儿脚本进程。
pid=$(cat "$1" 2>/dev/null)
if [ -n "$pid" ]; then
  kill -"$3" -- -"$pid" 2>/dev/null
  kill -"$3" "$pid" 2>/dev/null
fi
# 兜底：按 cmdline 匹配（F26/G18）。本脚本 argv 里就含目标脚本路径，不先忽略同信号
# 就会把自己也杀掉（真机实测：信号脚本 exit 143 = SIGTERM 自杀）。
if [ "$3" != "KILL" ]; then
  trap '' "$3" 2>/dev/null
  pkill -"$3" -f "$2" 2>/dev/null
fi
if [ -n "$pid" ]; then
  kill -0 "$pid" 2>/dev/null && echo "signaled=0" || echo "signaled=1"
else
  echo "signaled=1"
fi
"""

_SU_RUN = """#!/system/bin/sh
# su_run.sh <mode> <script> [args...]
# 以 su / magisk su 身份执行**已落盘**脚本；位置参数经 POSIX 单引号转义转发（不内联用户输入）。
mode="$1"
script="$2"
shift 2
case "$mode" in
  su) subin="su" ;;
  magisk_su) subin="magisk su" ;;
  *) echo "unknown mode: $mode" >&2; exit 2 ;;
esac
cmd="sh $script"
for a in "$@"; do
  esc=$(printf '%s' "$a" | sed "s/'/'\\\\''/g")
  cmd="$cmd '$esc'"
done
# shellcheck disable=SC2086
exec $subin -c "$cmd"
"""


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="shell_run",
            description=(
                "在设备上执行已落盘脚本（sh <remotePath>）。只接受 remotePath，不接收内联命令（G1）；"
                "前台 timeoutMs 不得超过 transport.shell_hard_cap_ms（F5），长任务改 shell_bg_start。"
            ),
            input_schema={
                "type": "object",
                "required": ["remotePath"],
                "properties": {
                    "remotePath": {"type": "string", "description": "设备上已存在的脚本路径（先前 push）"},
                    "args": {"type": "array", "items": {"type": "string"}, "description": "脚本位置参数"},
                    "as": {
                        "type": "string",
                        "enum": ["shell", "su", "magisk_su"],
                        "description": "默认 su（recovery 用 shell）",
                    },
                    "timeoutMs": {"type": "integer", "description": "≤ transport.shell_hard_cap_ms"},
                    "background": {"type": "boolean", "description": "默认 false"},
                    "outputFile": {"type": "string", "description": "后台时必填（设备端落盘路径）"},
                    "pullLocal": {"type": "string", "description": "每轮拉取本地副本"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L1",
            handler=shell_run,
        )
    )
    registry.register(
        Tool(
            name="shell_bg_start",
            description="后台作业（setsid/nohup），输出写设备端文件（F5）。默认 dry-run。",
            input_schema={
                "type": "object",
                "required": ["remotePath", "outputFile"],
                "properties": {
                    "remotePath": {"type": "string", "description": "设备上已存在的脚本路径"},
                    "args": {"type": "array", "items": {"type": "string"}},
                    "outputFile": {"type": "string", "description": "设备端输出文件（必填）"},
                    "as": {"type": "string", "enum": ["shell", "su", "magisk_su"]},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=shell_bg_start,
        )
    )
    registry.register(
        Tool(
            name="shell_bg_wait",
            description="等待后台作业，轮询文件增长；每轮拉取 pullLocal 本地副本。",
            input_schema={
                "type": "object",
                "required": ["jobId"],
                "properties": {
                    "jobId": {"type": "string"},
                    "timeoutMs": {"type": "integer"},
                    "pullLocal": {"type": "string"},
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L0",
            handler=shell_bg_wait,
        )
    )
    registry.register(
        Tool(
            name="shell_bg_logs",
            description="取后台作业当前输出（设备端文件 + 本地副本）。",
            input_schema={
                "type": "object",
                "required": ["jobId"],
                "properties": {
                    "jobId": {"type": "string"},
                    "tail": {"type": "integer", "description": "末 N 行"},
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=shell_bg_logs,
        )
    )
    registry.register(
        Tool(
            name="shell_interrupt",
            description="中断/取消后台作业（按 cmdline 匹配，F26）。默认 dry-run。",
            input_schema={
                "type": "object",
                "required": ["jobId"],
                "properties": {
                    "jobId": {"type": "string"},
                    "signal": {"type": "string", "enum": ["INT", "TERM", "KILL"], "description": "默认 TERM"},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌"},
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=shell_interrupt,
        )
    )


# ---- 公共逻辑 ----

def _resolve_as(params: Dict[str, Any], ctx: Any, serial: str, mode: str) -> str:
    as_ = arg_str(params, "as", choices=["shell", "su", "magisk_su"])
    if as_ is None:
        # recovery 直接 root（uid=0），无需 su（§5.4）；系统域默认 su。
        return "shell" if mode == "recovery" else "su"
    return as_


def read_script(ctx: Any, serial: str, remote_path: str, *, tool: str = "shell") -> str:
    """读回已落盘脚本内容（只读 cat），用于闸二脚本语义扫描（§8 按脚本语义判断）。"""
    res = run_shell(ctx, serial, "cat", remote_path)
    if res.exit_code != 0 or not res.stdout.strip():
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"脚本不存在或不可读: {remote_path}",
            hint="脚本已 push；检查 remotePath 是否真的存在（system 态落 /data/local/tmp、recovery 态落 /tmp；/tmp 是 tmpfs，reboot 即空需重推）",
            evidence={"remotePath": remote_path, "exitCode": res.exit_code, "stderr": res.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    return res.stdout


def _push_helper(ctx: Any, serial: str, content: str, remote: str) -> None:
    """推送固定内容的设备侧助手脚本（内容受信，不含用户输入）。"""
    execmod = ctx.exec
    local = execmod.stage_script(content)
    try:
        ctx.transport.push(serial, local, remote, timeout_ms=None)
    finally:
        try:
            os.unlink(local)
        except OSError:
            pass


def _run_script(ctx: Any, serial: str, remote_path: str, args: Optional[List[str]], as_: str, *, timeout_ms: Optional[int], base: Optional[Dict[str, Any]]) -> Any:
    """按 as_ 执行已落盘脚本（shell / su -c / magisk su -c）。"""
    if as_ == "shell":
        return run_script_checked(ctx, serial, remote_path, args, timeout_ms=timeout_ms, what="shell_run 脚本")
    su_run_remote = remote_tmp_path(base, ".adm_su_run.sh")
    _push_helper(ctx, serial, _SU_RUN, su_run_remote)
    argv = [as_, remote_path, *[str(a) for a in (args or [])]]
    return run_script_checked(ctx, serial, su_run_remote, argv, timeout_ms=timeout_ms, what="su 包装脚本")


def shell_run(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    remote_path = arg_str(params, "remotePath", required=True)
    args = arg_list(params, "args", default=[]) or []
    background = arg_bool(params, "background", False)
    output_file = arg_str(params, "outputFile")
    pull_local = arg_str(params, "pullLocal")
    timeout_ms = arg_int(params, "timeoutMs")

    hard_cap = int(ctx.config.get_policy("transport.shell_hard_cap_ms"))
    if timeout_ms is not None and timeout_ms > hard_cap:
        raise MCPError(
            ErrorCode.SHELL_TIMEOUT,
            f"`adb shell` 单次上限约 {hard_cap}ms，本调用将超 {timeout_ms}ms",
            hint="改后台（shell_bg_start）+ 文件轮询，不前台硬等",
            evidence={"timeoutMs": timeout_ms, "shell_hard_cap_ms": hard_cap},
            level="L1",
            actionable="retryable",
        )

    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    mode = base.get("mode", "unknown")
    as_ = _resolve_as(params, ctx, serial, mode)

    # 闸二：脚本语义扫描（按脚本语义而非文件名，§8）。只读 cat，不触碰 /data 写探针。
    content = read_script(ctx, serial, remote_path)
    policy = policy_engine(ctx)
    if policy is not None:
        policy.check_script(content, action="run")

    if background:
        if not output_file:
            raise MCPError(
                ErrorCode.INVALID_ARG,
                "background=true 需 outputFile（设备端落盘路径）",
                hint="background=true 需传 outputFile（设备端落盘路径，后台作业输出写到该文件）",
                level="L1",
                actionable="blocker",
            )
        job_id, _output = _start_bg(ctx, serial, remote_path, args, output_file, as_, base=base)
        if pull_local:
            try:
                ctx.transport.pull(serial, output_file, pull_local, timeout_ms=None)
            except MCPError:
                pass
        return {
            "exitCode": None,
            "stdout": "",
            "stderr": "",
            "background": True,
            "polledBytes": 0,
            "jobId": job_id,
        }

    if timeout_ms is None:
        timeout_ms = int(ctx.config.get_policy("transport.shell_timeout_ms"))
        if timeout_ms > hard_cap:
            timeout_ms = hard_cap

    # 闸一：前置状态快照（L1 写操作要求快照；判不出就拒，§9）。
    snap = full_snapshot(ctx, for_write=True, serial=serial)

    plan = {"tool": "shell_run", "remotePath": remote_path, "args": list(args), "as": as_, "background": False}
    if policy is not None:
        decision = policy.enforce("L1", tool="shell_run", plan=plan, dry_run=False, snapshot=snap)
        if decision.get("action") == "plan":
            return decision["payload"]

    res = _run_script(ctx, serial, remote_path, args, as_, timeout_ms=timeout_ms, base=base)
    polled_bytes = len(res.stdout.encode("utf-8", "replace"))
    if pull_local:
        try:
            ctx.transport.pull(serial, remote_path, pull_local, timeout_ms=None)
        except MCPError:
            pass
    return {
        "exitCode": res.exit_code,
        "stdout": res.stdout,
        "stderr": res.stderr,
        "background": False,
        "polledBytes": polled_bytes,
    }


def shell_bg_start(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    remote_path = arg_str(params, "remotePath", required=True)
    args = arg_list(params, "args", default=[]) or []
    output_file = arg_str(params, "outputFile", required=True)
    confirm_token = arg_str(params, "confirmToken")
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    mode = base.get("mode", "unknown")
    as_ = _resolve_as(params, ctx, serial, mode)

    policy = policy_engine(ctx)
    plan = {"tool": "shell_bg_start", "remotePath": remote_path, "args": list(args), "outputFile": output_file, "as": as_}
    if policy is not None:
        dry_run = confirm_token is None
        decision = policy.enforce(
            "L2", tool="shell_bg_start", plan=plan, dry_run=dry_run, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    job_id, output = _start_bg(ctx, serial, remote_path, args, output_file, as_, base=base)
    return {"jobId": job_id, "outputFile": output}


def shell_bg_wait(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    job_id = arg_str(params, "jobId", required=True)
    timeout_ms = arg_int(params, "timeoutMs", default=None)
    pull_local = arg_str(params, "pullLocal")
    job = _JOBS.get(job_id)
    if job is None:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"jobId 无效: {job_id}",
            hint="用 shell_bg_start 返回的 jobId",
            level="L0",
            actionable="blocker",
        )
    serial = job["serial"]
    poll_interval = int(ctx.config.get_policy("transport.poll_interval_ms"))
    if timeout_ms is None:
        timeout_ms = int(ctx.config.get_policy("transport.poll_max_wait_ms"))
    t0 = time.monotonic()
    last_bytes = -1
    done = False
    exit_code = None
    bytes_ = 0
    while True:
        status = _bg_status(ctx, serial, job)
        bytes_ = status.get("bytes", 0)
        if status.get("exitCode") is not None:
            exit_code = status["exitCode"]
        if status.get("alive") is False:
            done = True
            break
        if bytes_ != last_bytes and pull_local:
            try:
                ctx.transport.pull(serial, job["outputFile"], pull_local, timeout_ms=None)
            except MCPError:
                pass
        last_bytes = bytes_
        if (time.monotonic() - t0) * 1000.0 >= timeout_ms:
            raise MCPError(
                ErrorCode.SHELL_TIMEOUT,
                f"等待后台作业超时（>{timeout_ms}ms）；作业仍在运行",
                hint="后台作业不占前台 220 s 上限；延长 timeoutMs 或再调 shell_bg_wait",
                evidence={"jobId": job_id, "pollIntervalMs": poll_interval, "bytes": bytes_},
                level="L0",
                actionable="retryable",
            )
        time.sleep(poll_interval / 1000.0)
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if done and exit_code is None and bytes_ != last_bytes:
        # 作业结束但退出码文件未写（setsid 分离后记录者被 SIGHUP）→ 如实给 null，不猜。
        pass
    return {"jobId": job_id, "done": done, "exitCode": exit_code, "polledBytes": bytes_, "elapsedMs": elapsed_ms}


def shell_bg_logs(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    job_id = arg_str(params, "jobId", required=True)
    tail = arg_int(params, "tail", default=None)
    job = _JOBS.get(job_id)
    if job is None:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"jobId 无效: {job_id}",
            hint="用 shell_bg_start 返回的 jobId",
            level="L0",
            actionable="blocker",
        )
    serial = job["serial"]
    tail_remote = remote_tmp_path(job["base"], ".adm_bg_tail.sh")
    _push_helper(ctx, serial, _BG_TAIL, tail_remote)
    tail_arg = str(tail) if tail is not None else "all"
    res = run_script_checked(
        ctx, serial, tail_remote, [job["outputFile"], tail_arg], timeout_ms=None, what="后台日志 tail 脚本"
    )
    status = _bg_status(ctx, serial, job)
    return {"jobId": job_id, "stdout": res.stdout, "bytes": status.get("bytes", 0)}


def shell_interrupt(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    job_id = arg_str(params, "jobId", required=True)
    signal = arg_str(params, "signal", default="TERM", choices=["INT", "TERM", "KILL"])
    confirm_token = arg_str(params, "confirmToken")
    job = _JOBS.get(job_id)
    if job is None:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"jobId 无效: {job_id}",
            hint="用 shell_bg_start 返回的 jobId",
            level="L0",
            actionable="blocker",
        )
    policy = policy_engine(ctx)
    plan = {"tool": "shell_interrupt", "jobId": job_id, "signal": signal, "pidfile": job["pidFile"], "script": job["script"]}
    if policy is not None:
        dry_run = confirm_token is None
        decision = policy.enforce(
            "L2", tool="shell_interrupt", plan=plan, dry_run=dry_run, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]
    signaled = interrupt_job(ctx, job_id, signal)
    return {"jobId": job_id, "signaled": signaled, "signal": signal}


def interrupt_job(ctx: Any, job_id: str, signal: str = "TERM") -> bool:
    """公共入口：给后台作业发信号（**不含**闸三审批；闸三由调用方先行 enforce）。

    供 shell_interrupt 与 shell_stream_stop 复用，避免两处各写一遍信号脚本。
    """
    job = _JOBS.get(job_id)
    if job is None:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"jobId 无效: {job_id}",
            hint="用 shell_bg_start 返回的 jobId",
            level="L0",
            actionable="blocker",
        )
    serial = job["serial"]
    signal_remote = remote_tmp_path(job["base"], ".adm_bg_signal.sh")
    _push_helper(ctx, serial, _BG_SIGNAL, signal_remote)
    res = run_script_checked(
        ctx, serial, signal_remote, [job["pidFile"], job["script"], signal], timeout_ms=None,
        what="后台作业中断信号脚本",
    )
    return res.stdout.strip().endswith("signaled=1")


# ---- 后台作业辅助 ----

def start_bg_job(ctx: Any, serial: str, remote_path: str, args: List[str], output_file: str, as_: str = "shell") -> str:
    """公共入口：启动设备侧后台作业，返回 jobId（供 logs/net 等复用）。

    落盘目录需按域确定，而调用方（logs/net）未必持有状态快照，故在此取只读快照
    （read_only_snapshot 仅 `adb devices -l`，不触发设备侧写探针）。
    """
    base = read_only_snapshot(ctx, serial)
    job_id, _output = _start_bg(ctx, serial, remote_path, args, output_file, as_, base=base)
    return job_id


def job_status(ctx: Any, job_id: str) -> Dict[str, Any]:
    """公共入口：查后台作业状态（alive/exitCode/bytes）。"""
    job = _JOBS.get(job_id)
    if job is None:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"jobId 无效: {job_id}",
            hint="用 shell_bg_start 返回的 jobId",
            level="L0",
            actionable="blocker",
        )
    return _bg_status(ctx, job["serial"], job)


def _start_bg(ctx: Any, serial: str, remote_path: str, args: List[str], output_file: str, as_: str, *, base: Optional[Dict[str, Any]]) -> tuple:
    wrap_remote = remote_tmp_path(base, ".adm_bg_wrap.sh")
    status_remote = remote_tmp_path(base, ".adm_bg_status.sh")
    _push_helper(ctx, serial, _BG_WRAP, wrap_remote)
    _push_helper(ctx, serial, _BG_STATUS, status_remote)
    # 后台作业目录与文件用 uuid 避免冲突（不写死路径）。
    token = uuid.uuid4().hex[:8]
    job_id = token
    pid_file = remote_tmp_path(base, ".adm_bg_" + token + ".pid")
    exit_file = remote_tmp_path(base, ".adm_bg_" + token + ".exit")
    launch_remote = remote_tmp_path(base, ".adm_bg_launch.sh")
    _push_helper(
        ctx,
        serial,
        _BG_LAUNCH.replace("%(wrap)s", wrap_remote),
        launch_remote,
    )
    run_script_checked(
        ctx, serial, launch_remote, [remote_path, output_file, pid_file, exit_file],
        timeout_ms=None, what="后台作业启动脚本",
    )
    _JOBS[job_id] = {
        "serial": serial,
        "base": base,
        "script": remote_path,
        "outputFile": output_file,
        "pidFile": pid_file,
        "exitFile": exit_file,
        "startedAt": time.time(),
    }
    return job_id, output_file


def _bg_status(ctx: Any, serial: str, job: Dict[str, Any]) -> Dict[str, Any]:
    status_remote = remote_tmp_path(job["base"], ".adm_bg_status.sh")
    _push_helper(ctx, serial, _BG_STATUS, status_remote)
    res = run_script_checked(
        ctx, serial, status_remote, [job["pidFile"], job["outputFile"], job["exitFile"]],
        timeout_ms=None, what="后台作业状态脚本",
    )
    out: Dict[str, Any] = {"alive": None, "exitCode": None, "bytes": 0}
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.startswith("alive="):
            out["alive"] = line[len("alive="):] == "yes"
        elif line.startswith("exitCode="):
            raw = line[len("exitCode="):]
            try:
                out["exitCode"] = int(raw)
            except ValueError:
                out["exitCode"] = None
        elif line.startswith("bytes="):
            try:
                out["bytes"] = int(line[len("bytes="):])
            except ValueError:
                pass
    return out
