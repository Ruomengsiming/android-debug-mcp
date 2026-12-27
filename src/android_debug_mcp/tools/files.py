"""files 工具族（§2.3）：files_push / files_pull / files_ls / files_stat / files_checksum。

所有设备端路径（除 files_pull 的取证读）必须命中 `security.path_whitelist`（§8 闸二），否则 PATH_DENIED。
三个只读工具（files_ls / files_stat / files_checksum）另走 `check_path_readonly`，
即 `path_whitelist` ∪ `readonly_path_whitelist`（默认放行 `/sys/kernel/debug/**`）；
files_push **不变**，写入仍只认 `path_whitelist` —— 放行 debugfs 读不会连带开放 debugfs 写。
`/data` 写需 `require_data_writable`（§5.5 影子写入：先 is_mount_point，再写探针）。
files_push 为 L1（前置状态快照 + 路径白名单，不需确认令牌）；其余只读 L0。

**debugfs 挂载语义（四个只读工具都适用）**：
Android 态默认**不挂载** debugfs，`/sys/kernel/debug/**` 读不到是正常态 —— 读不到就如实报
UNSUPPORTED / 读失败，绝不编造内容。四个只读工具读前都会调
`check_dangerous_debugfs_read`，命中 `security.dangerous_debugfs_read_paths` 前缀即 UNSUPPORTED
（真机实测：读 `/sys/kernel/debug/ipa/ip4_rt`、`ip4_rt_hw`、`ip6_rt_hw` 会触发内核崩机重启，
不是读失败；同目录 `ip4_flt` / `ip4_flt_hw` 安全）。

**禁止用 `unshare -m` 去挂载 debugfs**：本机 toybox 的 `unshare` 不隔离 mount namespace，
mount 会变成**全局挂载**，后续 `umount` 可能连带卸掉系统原有挂载（破坏设备态）。
"""

from __future__ import annotations

import hashlib
import os
from typing import Any, Dict, List

from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from ._common import (
    ANNOT_READ,
    ANNOT_WRITE,
    SERIAL_ARG,
    arg_bool,
    arg_str,
    full_snapshot,
    policy_engine,
    read_only_snapshot,
    remote_tmp_dir,
    remote_tmp_path,
    run_script_checked,
    state_mgr,
    stage_push_run,
)

_FILES_PREP = """#!/system/bin/sh
# files_prep.sh <op> <target> <mode>
# op=mkdir：mkdir -p dirname(target)；op=chmod：chmod <mode> <target>
if [ "$1" = "mkdir" ]; then
  d=$(dirname "$2")
  mkdir -p "$d"
  echo "ok=$?"
elif [ "$1" = "chmod" ]; then
  chmod "$3" "$2"
  echo "ok=$?"
fi
"""

_FILES_LS = """#!/system/bin/sh
# files_ls.sh <dir> <recursive 0|1> <tmpdir>
# 输出：name|path|size|mtime|mode
dir="$1"; rec="$2"
tmp="$3/.adm_ls_$$"
if [ "$rec" = "1" ]; then
  find "$dir" -maxdepth 4 -mindepth 1 -print 2>/dev/null > "$tmp"
else
  for p in "$dir"/*; do
    [ -e "$p" ] && printf '%s\\n' "$p"
  done > "$tmp"
fi
if [ ! -s "$tmp" ]; then
  rm -f "$tmp"
  exit 0
fi
while IFS= read -r p; do
  [ -n "$p" ] || continue
  info=$(ls -ld "$p" 2>/dev/null)
  [ -n "$info" ] || continue
  mode=$(printf '%s' "$info" | cut -c1-11)
  size=$(printf '%s' "$info" | awk '{print $5}')
  mtime=$(printf '%s' "$info" | awk '{print $6" "$7" "$8}')
  printf '%s|%s|%s|%s|%s\\n' "${p##*/}" "$p" "$size" "$mtime" "$mode"
done < "$tmp"
rm -f "$tmp"
"""

_FILES_STAT = """#!/system/bin/sh
# files_stat.sh <path>
# 输出：exists/mode/size/mtime/fstype
p="$1"
if [ -e "$p" ]; then
  info=$(ls -ld "$p" 2>/dev/null)
  if [ -z "$info" ]; then
    echo "exists=0"
    echo "fstype=unknown"
    exit 0
  fi
  mode=$(printf '%s' "$info" | cut -c1-11)
  size=$(printf '%s' "$info" | awk '{print $5}')
  mtime=$(printf '%s' "$info" | awk '{print $6" "$7" "$8}')
  echo "exists=1"
  echo "mode=$mode"
  echo "size=$size"
  echo "mtime=$mtime"
else
  echo "exists=0"
fi
if [ -r /proc/self/mountinfo ]; then
  fs="unknown"
  while read -r a b c d target opts rest; do
    [ -n "$target" ] || continue
    case "$p" in
      "$target" | "$target"/*)
        cand=$(printf '%s' "$rest" | sed 's/.* - //' | awk '{print $1}')
        [ -n "$cand" ] && fs="$cand"
        ;;
    esac
  done < /proc/self/mountinfo
  echo "fstype=$fs"
fi
"""

_FILES_SUM = """#!/system/bin/sh
# files_sum.sh <path> <algo>
# sha256sum/md5sum，缺失时回落 toybox
p="$1"; algo="$2"
cmd=""
if command -v "${algo}sum" >/dev/null 2>&1; then
  cmd="${algo}sum"
elif command -v toybox >/dev/null 2>&1; then
  cmd="toybox ${algo}sum"
fi
if [ -z "$cmd" ]; then
  echo "tool_missing=1"
  exit 0
fi
$cmd "$p" 2>/dev/null
"""


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="files_push",
            description="推送本地文件/脚本到设备（mkdir -p 目标目录；chmod）。remotePath 必须命中 path_whitelist。L1：前置状态快照，不需确认令牌。",
            input_schema={
                "type": "object",
                "required": ["localPath", "remotePath"],
                "properties": {
                    "localPath": {"type": "string", "description": "本地文件路径"},
                    "remotePath": {"type": "string", "description": "设备端路径（白名单）"},
                    "mode": {"type": "string", "description": "octal，默认 0755（脚本）"},
                    "confirmToken": {
                        "type": "string",
                        "description": "已弃用：files_push 现为 L1，不再需要令牌；仅为调用兼容保留，传入无效果",
                    },
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L1",
            handler=files_push,
        )
    )
    registry.register(
        Tool(
            name="files_pull",
            description="拉取设备文件到本地（取证）。",
            input_schema={
                "type": "object",
                "required": ["remotePath", "localPath"],
                "properties": {
                    "remotePath": {"type": "string"},
                    "localPath": {"type": "string"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=files_pull,
        )
    )
    registry.register(
        Tool(
            name="files_ls",
            description="列目录。remotePath 必须命中 path_whitelist。",
            input_schema={
                "type": "object",
                "required": ["remotePath"],
                "properties": {
                    "remotePath": {"type": "string"},
                    "recursive": {"type": "boolean", "description": "默认 false"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=files_ls,
        )
    )
    registry.register(
        Tool(
            name="files_stat",
            description="stat 单文件/目录（存在性/大小/mtime/mode/fstype）。",
            input_schema={
                "type": "object",
                "required": ["remotePath"],
                "properties": {
                    "remotePath": {"type": "string"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=files_stat,
        )
    )
    registry.register(
        Tool(
            name="files_checksum",
            description="校验和（sha256sum/md5sum，缺失时回落 toybox）。",
            input_schema={
                "type": "object",
                "required": ["remotePath"],
                "properties": {
                    "remotePath": {"type": "string"},
                    "algo": {"type": "string", "enum": ["sha256", "md5"], "description": "默认 sha256"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=files_checksum,
        )
    )


def files_push(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    local_path = arg_str(params, "localPath", required=True)
    remote_path = arg_str(params, "remotePath", required=True)
    mode = arg_str(params, "mode", default="0755")

    if not os.path.isfile(local_path):
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"本地文件不存在: {local_path}",
            hint="检查 localPath 是否为本机可读文件",
            evidence={"localPath": local_path},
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

    policy = policy_engine(ctx)
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    state_summary = {"serial": serial, "mode": base.get("mode")}

    # 闸二：路径白名单（纯策略判定，无需快照，不下发命令）
    if policy is not None:
        policy.check_path(remote_path)

    plan = {
        "tool": "files_push",
        "localPath": local_path,
        "remotePath": remote_path,
        "mode": mode,
        "state": state_summary,
    }

    # 闸一：L1 写操作要求前置状态快照（判不出就拒）；/data 写额外要求真挂载可写（§5.5）。
    # /data 写强制重探（refresh）：挂载/解密可在写前瞬间变化，StateManager 缓存（refresh_stale_ms）
    # 会拿到挂载前的旧判定，造成「已解密仍拒」与「未挂载却放行」两类误判；重探保证判据如实。
    # 非 /data 写（/tmp 等）无挂载门限，仍走缓存，不额外消耗探针往返。
    snap = full_snapshot(ctx, for_write=True, refresh=_under_data(remote_path), serial=serial)
    if _under_data(remote_path):
        state = state_mgr(ctx)
        if state is not None:
            state.require_data_writable(snap, "files_push")

    # 闸三 L1：前置状态快照已备，免确认令牌。
    if policy is not None:
        decision = policy.enforce("L1", tool="files_push", plan=plan, dry_run=False, snapshot=snap)
        if decision.get("action") == "plan":
            return decision["payload"]

    _push_helper(ctx, serial, _FILES_PREP, remote_tmp_path(base, ".adm_files_prep.sh"))
    res = stage_push_run(ctx, serial, _FILES_PREP, ["mkdir", remote_path, mode], timeout_ms=None, base=base)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"目标目录创建失败（exit={res.exit_code}）",
            hint="检查 remotePath 所在目录能否创建；system 态 /data/local/tmp 需先建（mkdir -p）",
            evidence={"remotePath": remote_path, "stderr": res.stderr[:256]},
            level="L0",
            actionable="retryable",
        )
    pushed = ctx.transport.push(serial, local_path, remote_path, timeout_ms=None)
    if pushed.exit_code != 0:
        raise MCPError(
            ErrorCode.DATA_NOT_WRITABLE,
            f"推送失败（exit={pushed.exit_code}）",
            hint="换持久目录（/data/local/tmp 需先建）；检查解密状态",
            evidence={"remotePath": remote_path, "stdout": pushed.stdout[-256:], "stderr": pushed.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    res2 = stage_push_run(ctx, serial, _FILES_PREP, ["chmod", remote_path, mode], timeout_ms=None, base=base)
    if res2.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"chmod 失败（exit={res2.exit_code}）",
            hint="检查目标文件属主与权限",
            evidence={"remotePath": remote_path, "mode": mode, "stderr": res2.stderr[:256]},
            level="L0",
            actionable="retryable",
        )
    digest = _sha256_file(local_path)
    size = os.path.getsize(local_path)
    return {"remotePath": remote_path, "bytes": size, "sha256": digest, "mode": mode}


def files_pull(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    remote_path = arg_str(params, "remotePath", required=True)
    local_path = arg_str(params, "localPath", required=True)
    policy = policy_engine(ctx)
    if policy is not None:
        # 取证读豁免白名单，但仍须挡 debugfs 危险读路径（读即内核重启）。
        policy.check_dangerous_debugfs_read(remote_path)
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    res = ctx.transport.pull(serial, remote_path, local_path, timeout_ms=None)
    if res.exit_code != 0 or not os.path.isfile(local_path):
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"拉取失败（设备在场，pull 未成功）: {remote_path}",
            hint="检查 remotePath 是否存在；确认 pullLocal 目录可写",
            evidence={"remotePath": remote_path, "exitCode": res.exit_code, "stderr": res.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    digest = _sha256_file(local_path)
    return {"localPath": local_path, "bytes": os.path.getsize(local_path), "sha256": digest}


def files_ls(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    remote_path = arg_str(params, "remotePath", required=True)
    recursive = arg_bool(params, "recursive", False)
    policy = policy_engine(ctx)
    if policy is not None:
        # 危险读防护优先于白名单：命中即 UNSUPPORTED，不依赖白名单是否覆盖。
        policy.check_dangerous_debugfs_read(remote_path)
        policy.check_path_readonly(remote_path)
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    remote = remote_tmp_path(base, ".adm_files_ls.sh")
    _push_helper(ctx, serial, _FILES_LS, remote)
    res = run_script_checked(
        ctx, serial, remote,
        [remote_path, "1" if recursive else "0", remote_tmp_dir(base)],
        timeout_ms=None, what="files_ls 采集脚本",
    )
    entries: List[Dict[str, Any]] = []
    for line in res.stdout.splitlines():
        parts = line.split("|")
        if len(parts) < 5:
            continue
        try:
            size = int(parts[2])
        except ValueError:
            size = 0
        entries.append(
            {
                "name": parts[0],
                "path": parts[1],
                "size": size,
                "mtime": parts[3],
                "mode": parts[4],
            }
        )
    return {"entries": entries}


def files_stat(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    remote_path = arg_str(params, "remotePath", required=True)
    policy = policy_engine(ctx)
    if policy is not None:
        policy.check_dangerous_debugfs_read(remote_path)
        policy.check_path_readonly(remote_path)
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    remote = remote_tmp_path(base, ".adm_files_stat.sh")
    _push_helper(ctx, serial, _FILES_STAT, remote)
    res = run_script_checked(ctx, serial, remote, [remote_path], timeout_ms=None, what="files_stat 采集脚本")
    out: Dict[str, Any] = {
        "path": remote_path,
        "exists": False,
        "size": 0,
        "mtime": "",
        "mode": "",
        "fstype": "unknown",
    }
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.startswith("exists="):
            out["exists"] = line[len("exists="):] == "1"
        elif line.startswith("mode="):
            out["mode"] = line[len("mode="):]
        elif line.startswith("size="):
            try:
                out["size"] = int(line[len("size="):])
            except ValueError:
                pass
        elif line.startswith("mtime="):
            out["mtime"] = line[len("mtime="):]
        elif line.startswith("fstype="):
            out["fstype"] = line[len("fstype="):]
    return out


def files_checksum(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    remote_path = arg_str(params, "remotePath", required=True)
    algo = arg_str(params, "algo", default="sha256", choices=["sha256", "md5"])
    policy = policy_engine(ctx)
    if policy is not None:
        policy.check_dangerous_debugfs_read(remote_path)
        policy.check_path_readonly(remote_path)
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    remote = remote_tmp_path(base, ".adm_files_sum.sh")
    _push_helper(ctx, serial, _FILES_SUM, remote)
    res = run_script_checked(
        ctx, serial, remote, [remote_path, algo], timeout_ms=None, what="files_checksum 脚本"
    )
    if "tool_missing=1" in res.stdout:
        raise MCPError(
            ErrorCode.TOOL_MISSING,
            f"本域无 {algo}sum，toybox 回落也缺",
            hint="本域缺 sha256sum/md5sum 且 toybox 回落也缺；改用 files_pull 拉到本机再本地算校验和",
            evidence={"algo": algo, "stdout": res.stdout[:256], "stderr": res.stderr[:256]},
            level="L0",
            actionable="retryable",
        )
    digest = res.stdout.strip().split()[0] if res.stdout.strip() else ""
    if not digest:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"校验和为空: {remote_path}",
            hint="检查文件是否存在/可读",
            evidence={"remotePath": remote_path, "algo": algo},
            level="L0",
            actionable="retryable",
        )
    return {"path": remote_path, "algo": algo, "digest": digest}


# ---- 辅助 ----

def _push_helper(ctx: Any, serial: str, content: str, remote: str) -> None:
    execmod = ctx.exec
    local = execmod.stage_script(content)
    try:
        ctx.transport.push(serial, local, remote, timeout_ms=None)
    finally:
        try:
            os.unlink(local)
        except OSError:
            pass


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
