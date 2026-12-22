"""执行层（§13 exec.py）：脚本落盘执行、超时、后台作业、取消、CRLF→LF 归一。

硬红线（§14.1）：主机侧命令一律**参数数组**调用，绝不经过 shell 解析
（Windows/PowerShell 会吃掉 `$`、`$(...)`、`2>/dev/null`、管道与嵌套引号）。
设备侧命令一律**落盘为脚本文件**推送后执行，本模块不提供任何内联命令参数。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .errors import ErrorCode, MCPError


def normalize_lf(text: str) -> str:
    """CRLF / CR → LF 归一（F16：`sh` 读 CRLF 脚本会报语法错）。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str


@dataclass
class BackgroundJob:
    """后台作业（宿主侧子进程；设备侧后台作业由 tools 层落盘 + 文件轮询）。"""

    job_id: str
    cmd: List[str]
    output_path: str
    started_at: float
    _proc: Optional[subprocess.Popen] = field(default=None, repr=False)

    def poll(self) -> Dict[str, Any]:
        code = self._proc.poll() if self._proc is not None else None
        return {
            "job_id": self.job_id,
            "done": code is not None,
            "exit_code": code,
            "output_path": self.output_path,
            "running": code is None,
        }

    def cancel(self, signal: str = "TERM") -> bool:
        """取消后台作业。signal 仅用于语义（INT/TERM/KILL），Windows 无 SIGTERM。"""
        if self._proc is None or self._proc.poll() is not None:
            return False
        if signal == "KILL":
            self._proc.kill()
        else:
            self._proc.terminate()
        return True


def run_host(
    cmd_args: Sequence[str],
    *,
    timeout_ms: Optional[int],
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> ExecResult:
    """宿主侧执行**参数数组**命令（shell=False），带超时。

    cmd_args 形如 [adb_path, "-s", serial, "shell", "id"]——绝不拼接成字符串。
    `timeout_ms=None` = **显式不设超时**（长操作如 fastboot flash）；不是「用默认值」。
    过去这里是 `timeout_ms: int` 且直接 `timeout_ms / 1000.0`，传 None 会抛
    `TypeError: NoneType / float`（MIX4 实机暴露：fastboot_flash/reboot/set_active），
    现改为 Optional 并显式归一化，语义不再靠崩溃来传达。
    触及 timeout_ms → 抛 SHELL_TIMEOUT（§6.1 不重试同参数，转后台）。
    """
    args = [str(a) for a in cmd_args]
    if not args:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            "空命令参数数组",
            hint="cmd_args 必须至少包含一个可执行程序",
            level="L0",
            actionable="blocker",
        )
    timeout_s: Optional[float] = None if timeout_ms is None else timeout_ms / 1000.0
    try:
        proc = subprocess.run(
            args,
            shell=False,
            capture_output=True,
            timeout=timeout_s,
            cwd=cwd,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise MCPError(
            ErrorCode.SHELL_TIMEOUT,
            f"命令超时（>{timeout_ms}ms）: {args[0]}",
            hint="改后台（shell_bg_start）+ 文件轮询，勿前台硬等",
            evidence={"cmd": args, "timeout_ms": timeout_ms},
            level="L0",
            actionable="retryable",
        ) from exc
    return ExecResult(
        exit_code=proc.returncode,
        stdout=normalize_lf(proc.stdout.decode("utf-8", "replace")),
        stderr=normalize_lf(proc.stderr.decode("utf-8", "replace")),
    )


def stage_script(content: str, *, suffix: str = ".sh") -> str:
    """把设备侧脚本落盘为 LF 归一化的本地临时文件，返回路径。

    设备侧命令的**唯一**下发方式：stage → push → run。
    """
    fd, path = tempfile.mkstemp(prefix="adm_", suffix=suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(normalize_lf(content))
    except Exception:
        if os.path.exists(path):
            os.remove(path)
        raise
    return path


def push_script(adb_path: str, serial: str, local_path: str, remote_path: str, *, timeout_ms: int) -> ExecResult:
    """把本地脚本推送到设备。路径均为参数数组元素，不经 shell。"""
    return run_host([adb_path, "-s", serial, "push", str(local_path), str(remote_path)],
                    timeout_ms=timeout_ms)


# adb shell 会把 shell 之后的参数拼成一条命令行交给**设备 shell**解析，含 shell 元字符的
# arg 会被设备 shell 解释（实测 filter="a|b" 被拆成管道执行）。对这类 arg 做单引号包裹，
# 设备 shell 解析后脚本仍收到字面量。不含元字符的 arg 原样透传；空串原样保留，以维持既有
# 「adb 丢弃空参数」语义（脚本侧用 "-" 哨兵防错位）。
_DEVICE_SHELL_META = frozenset("|&;<>()$`\\\"'!\n\r\t ")


def _device_shell_quote(value: str) -> str:
    """按设备 shell 语义包裹一个 argv 元素（宿主侧仍不经 shell 解析）。"""
    if not value or not any(c in _DEVICE_SHELL_META for c in value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


def run_remote_script(
    adb_path: str,
    serial: str,
    remote_path: str,
    args: Optional[Sequence[str]] = None,
    *,
    timeout_ms: int,
    runner: Optional[Callable[..., ExecResult]] = None,
) -> ExecResult:
    """在设备上执行**已落盘**脚本：`adb -s <serial> shell sh <remote_path> [args...]`。

    只接受 remotePath（设备端已存在）——本函数没有接收内联命令字符串的参数，
    从签名上杜绝把用户输入拼进 shell。
    """
    argv = [adb_path, "-s", serial, "shell", "sh", str(remote_path)]
    argv += [_device_shell_quote(str(a)) for a in (args or [])]
    runner = runner or run_host
    return runner(argv, timeout_ms=timeout_ms)


def start_background(
    cmd_args: Sequence[str],
    output_path: str,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> BackgroundJob:
    """后台作业：输出写入文件（§2.2 shell_bg_start 的宿主侧等价物），可轮询/取消。"""
    job_id = uuid.uuid4().hex[:12]
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8", newline="\n") as handle:
        proc = subprocess.Popen(
            [str(a) for a in cmd_args],
            stdout=handle,
            stderr=subprocess.STDOUT,
            cwd=cwd,
            env=env,
            shell=False,
        )
    return BackgroundJob(
        job_id=job_id, cmd=[str(a) for a in cmd_args], output_path=str(output_path),
        started_at=time.monotonic(), _proc=proc,
    )


def find_command(name: str) -> Optional[str]:
    """按配置的工具名解析可执行文件（支持裸命令名走 PATH）。"""
    if os.path.sep in name or (os.path.altsep is not None and os.path.altsep in name):
        return str(Path(name)) if os.path.isfile(name) else None
    return shutil.which(name)


def searched_paths() -> List[str]:
    """TOOL_MISSING 的可审计证据：搜过的目录（§1.4 evidence.searched）。"""
    raw = os.environ.get("PATH", "")
    return [p for p in raw.split(os.pathsep) if p]
