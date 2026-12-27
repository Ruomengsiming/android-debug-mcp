"""power 工具族（§2.7）：power_battery / power_thermal / power_sample。

只读探测（/sys/class/power_supply / thermal_zone / proc/stat / proc/meminfo）；
power_sample 可后台跑（durationSec，输出写设备端文件后拉回）。
"""

from __future__ import annotations

import os
import tempfile
from typing import Any, Dict, List

from ..errors import ErrorCode, MCPError
from ..registry import Tool, ToolRegistry
from . import shell as shell_mod
from ._common import (
    ANNOT_READ,
    ANNOT_WRITE,
    SERIAL_ARG,
    arg_int,
    arg_str,
    full_snapshot,
    policy_engine,
    push_script,
    read_only_snapshot,
    remote_tmp_path,
    run_script_checked,
    state_mgr,
    wait_file_stable,
)

# 设备侧脚本/产物落盘路径统一走域感知（见 _common.remote_tmp_path）：system 态无 /tmp，
# 必须 /data/local/tmp；recovery 态 /tmp（tmpfs 恒存在）。不再硬编码 /tmp（MIX4 实机根因）。
_POWER_BATTERY = """#!/system/bin/sh
# battery.sh：优先读 sysfs（root/权限足够时）；SELinux 常拒 shell 读
# vendor_sysfs_battery_supply（MIX4 实机：avc denied { search } name=battery），
# 此时回落 dumpsys battery（system 域标准数据源，shell 可执行）。
shown=0
for d in /sys/class/power_supply/*; do
  [ -e "$d" ] || continue
  name=$(basename "$d")
  cap=$(cat "$d/capacity" 2>/dev/null)
  st=$(cat "$d/status" 2>/dev/null)
  hl=$(cat "$d/health" 2>/dev/null)
  tmp=$(cat "$d/temp" 2>/dev/null)
  vol=$(cat "$d/voltage_now" 2>/dev/null)
  if [ -n "$cap" ] || [ -n "$st" ]; then
    printf '%s|%s|%s|%s|%s|%s\\n' "$name" "$cap" "$st" "$hl" "$tmp" "$vol"
    shown=1
  fi
done
[ "$shown" = "1" ] && exit 0
o=$(dumpsys battery 2>/dev/null)
lv=$(printf '%s\\n' "$o" | sed -n 's/^[[:space:]]*level:[[:space:]]*//p')
stn=$(printf '%s\\n' "$o" | sed -n 's/^[[:space:]]*status:[[:space:]]*//p')
hln=$(printf '%s\\n' "$o" | sed -n 's/^[[:space:]]*health:[[:space:]]*//p')
tp=$(printf '%s\\n' "$o" | sed -n 's/^[[:space:]]*temperature:[[:space:]]*//p')
vl=$(printf '%s\\n' "$o" | sed -n 's/^[[:space:]]*voltage:[[:space:]]*//p')
case "$stn" in
  1) sts="Unknown";; 2) sts="Charging";; 3) sts="Discharging";; 4) sts="Not charging";; 5) sts="Full";;
  *) sts="$stn";;
esac
case "$hln" in
  1) hls="Unknown";; 2) hls="Good";; 3) hls="Overheat";; 4) hls="Dead";; 5) hls="Over voltage";;
  6) hls="Unspecified failure";; 7) hls="Cold";; *) hls="$hln";;
esac
vuv=""
[ -n "$vl" ] && vuv=$(( vl * 1000 ))
printf 'battery|%s|%s|%s|%s|%s\\n' "$lv" "$sts" "$hls" "$tp" "$vuv"
"""

_THERMAL = """#!/system/bin/sh
for z in /sys/class/thermal/thermal_zone*; do
  [ -e "$z" ] || continue
  t=$(cat "$z/type" 2>/dev/null)
  tmp=$(cat "$z/temp" 2>/dev/null)
  printf '%s|%s\\n' "$t" "$tmp"
done
"""

_SAMPLE = """#!/system/bin/sh
# power_sample.sh <out> <interval_ms> <duration_sec>
out="$1"; iv="$2"; dur="$3"
: > "$out"
read -r _ u1 n1 s1 i1 _rest < /proc/stat
mem_total=$(grep -E '^MemTotal' /proc/meminfo 2>/dev/null | awk '{print $2}')
[ -z "$mem_total" ] && mem_total=0
end=$(( $(date +%s) + dur ))
while [ "$(date +%s)" -lt "$end" ]; do
  sleep "$(awk "BEGIN{print $iv/1000}")"
  read -r _ u2 n2 s2 i2 _rest < /proc/stat
  du=$((u2 - u1)); dn=$((n2 - n1)); ds=$((s2 - s1)); di=$((i2 - i1))
  total=$((du + dn + ds + di))
  if [ "$total" -gt 0 ]; then
    cpu=$(( (du + dn) * 100 / total ))
  else
    cpu=0
  fi
  u1=$u2; n1=$n2; s1=$s2; i1=$i2
  mem_avail=$(grep -E '^MemAvailable' /proc/meminfo 2>/dev/null | awk '{print $2}')
  if [ -n "$mem_avail" ] && [ "$mem_total" -gt 0 ]; then
    used_kb=$((mem_total - mem_avail))
  else
    used_kb=0
  fi
  printf '%s|%s|%s|%s\\n' "$(date +%s)" "$cpu" "$used_kb" "$mem_total" >> "$out"
done
echo "samples=$(wc -l < "$out" 2>/dev/null | tr -d ' ')"
"""


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="power_battery",
            description="电池状态（/sys/class/power_supply/*、dumpsys battery）。",
            input_schema={"type": "object", "properties": {"serial": SERIAL_ARG}, "additionalProperties": False},
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=power_battery,
        )
    )
    registry.register(
        Tool(
            name="power_thermal",
            description="温度（/sys/class/thermal/thermal_zone*）。",
            input_schema={"type": "object", "properties": {"serial": SERIAL_ARG}, "additionalProperties": False},
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=power_thermal,
        )
    )
    registry.register(
        Tool(
            name="power_sample",
            description="CPU/内存采样（/proc/stat、/proc/meminfo、top 或 toybox top），可后台跑。",
            input_schema={
                "type": "object",
                "properties": {
                    "intervalMs": {"type": "integer", "description": "默认 1000"},
                    "durationSec": {"type": "integer", "description": "后台采样时长"},
                    "pullLocal": {"type": "string"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L1",
            handler=power_sample,
        )
    )


def power_battery(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    remote = remote_tmp_path(base, ".adm_power_battery.sh")
    push_script(ctx, serial, _POWER_BATTERY, remote)
    res = run_script_checked(ctx, serial, remote, [], timeout_ms=None, what="power_battery 脚本")
    level, status, health, temp_c, volt_uv = None, None, None, None, None
    for line in res.stdout.splitlines():
        parts = line.split("|")
        if len(parts) < 2:
            continue
        name, cap, st, hl, tmp, vol = (parts + ["", "", "", "", "", ""])[:6]
        if name in ("battery",) or "battery" in name:
            if cap:
                level = _to_int(cap)
            if st:
                status = st
            if hl:
                health = hl
            if tmp:
                temp_c = _to_int(tmp) / 10.0
            if vol:
                volt_uv = _to_int(vol)
        if level is None and cap:
            level = _to_int(cap)
    return {
        "level": level, "status": status, "health": health, "tempC": temp_c, "voltageUv": volt_uv,
        # 脚本已执行（exit 0）但字段全空 = 真无数据（如无电池节点），如实标注，绝不静默假成功。
        **({"note": "真无数据：脚本已执行但未发现电池节点"} if level is None and status is None else {}),
    }


def power_thermal(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    remote = remote_tmp_path(base, ".adm_power_thermal.sh")
    push_script(ctx, serial, _THERMAL, remote)
    res = run_script_checked(ctx, serial, remote, [], timeout_ms=None, what="power_thermal 脚本")
    zones: List[Dict[str, Any]] = []
    for line in res.stdout.splitlines():
        parts = line.split("|")
        if len(parts) < 2:
            continue
        zones.append({"name": parts[0], "tempC": _to_int(parts[1]) / 1000.0})
    return {
        "zones": zones,
        # 脚本已执行（exit 0）但 zones 为空 = 真无数据（如无 thermal_zone），如实标注。
        **({"note": "真无数据：脚本已执行但未发现 thermal_zone"} if not zones else {}),
    }


def power_sample(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    interval_ms = arg_int(params, "intervalMs", default=1000, min=200)
    duration_sec = arg_int(params, "durationSec", default=None, min=1)
    pull_local = arg_str(params, "pullLocal")
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]

    remote_out = remote_tmp_path(base, ".adm_power_sample.txt")
    if duration_sec is not None:
        # 后台采样（写临时目录输出后拉回）；L1 要求前置状态快照。
        snap = full_snapshot(ctx, for_write=True, serial=serial)
        state = state_mgr(ctx)
        if state is not None:
            state.require_known(snap, for_write=True)
        sample_sh = remote_tmp_path(base, ".adm_power_sample.sh")
        script = "#!/system/bin/sh\n" + "sh " + sample_sh + " " + remote_out + " " + str(interval_ms) + " " + str(duration_sec) + "\n"
        script_remote = remote_tmp_path(base, ".adm_sample_cmd_" + _token() + ".sh")
        push_script(ctx, serial, script, script_remote)
        job_id = shell_mod.start_bg_job(ctx, serial, script_remote, [], remote_tmp_path(base, ".adm_sample_out.txt"), "shell")
        info = wait_file_stable(ctx, serial, remote_out, timeout_ms=duration_sec * 1000 + 120000, base=base)
        pull_local = _pull_sample_output(ctx, serial, remote_out, pull_local)
        samples = _parse_samples(_read_local(pull_local))
        return {"samples": samples, "localPath": pull_local, "jobId": job_id}
    # 前台单次（或短时）采样：数据写设备端文件，脚本 stdout 仅输出计数行，故统一拉回文件解析。
    sample_sh = remote_tmp_path(base, ".adm_power_sample.sh")
    push_script(ctx, serial, _SAMPLE, sample_sh)
    run_script_checked(ctx, serial, sample_sh, [remote_out, str(interval_ms), "1"], timeout_ms=None, what="power_sample 脚本")
    pull_local = _pull_sample_output(ctx, serial, remote_out, pull_local)
    samples = _parse_samples(_read_local(pull_local))
    return {"samples": samples, "localPath": pull_local}


def _pull_sample_output(ctx, serial, remote_out, pull_local):
    if not pull_local:
        fd, local = tempfile.mkstemp(prefix="adm_power_sample_", suffix=".txt")
        os.close(fd)
        os.unlink(local)
        pull_local = local
    res = ctx.transport.pull(serial, remote_out, pull_local, timeout_ms=None)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"采样输出拉取失败（设备在场，pull 未成功）: {remote_out}",
            hint="检查设备可达性与 pullLocal 可写",
            evidence={"remote": remote_out, "stderr": res.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    return pull_local


def _parse_samples(text: str) -> List[Dict[str, Any]]:
    samples: List[Dict[str, Any]] = []
    for line in (text or "").splitlines():
        parts = line.split("|")
        if len(parts) < 4:
            continue
        samples.append(
            {"ts": _to_int(parts[0]), "cpuPct": _to_int(parts[1]), "memUsedKb": _to_int(parts[2]), "memTotalKb": _to_int(parts[3])}
        )
    return samples


def _read_local(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def _to_int(value: Any) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _token() -> str:
    import uuid
    return uuid.uuid4().hex[:8]
