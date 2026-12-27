"""net 工具族（§2.6）：net_interfaces / net_routes / net_dns / net_verify / net_capture_start / net_capture_stop。

- net_verify：**真实连通性验证**（§11.1）。步骤固定：①确保被测接口唯一默认路由（必要时降其它接口）
  ②确保 ping_group_range 非空（临时写宽，用完**逐字节还原**）③发**真实 ICMP**（toybox ping -c N target）
  ④只信**业务接口**计数（rx_packets/rx_bytes 增长且 tx_dropped==0）。**禁止**只读计数器下「可用」结论
  （net.counter_is_evidence=false 不可改）。
- 主机侧命令一律参数数组（shell=False）；设备侧一律脚本落盘。
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Any, Dict, List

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
    policy_engine,
    push_script,
    read_only_snapshot,
    remote_tmp_path,
    run_script_checked,
    state_mgr,
    wait_file_stable,
)

# 设备侧脚本落盘路径统一走域感知（见 _common.remote_tmp_path）：system 态无 /tmp，
# 必须 /data/local/tmp；recovery 态 /tmp（tmpfs 恒存在）。不再硬编码 /tmp（MIX4 实机根因）。

_CAPTURES: Dict[str, Dict[str, Any]] = {}

_NET_IFACES = """#!/system/bin/sh
# net_ifaces.sh <iface?>
if [ -n "$1" ]; then
  list="$1"
else
  list=$(ls /sys/class/net 2>/dev/null)
fi
for name in $list; do
  [ -e "/sys/class/net/$name" ] || continue
  oper=$(cat "/sys/class/net/$name/operstate" 2>/dev/null)
  rx_p=$(cat "/sys/class/net/$name/statistics/rx_packets" 2>/dev/null)
  rx_b=$(cat "/sys/class/net/$name/statistics/rx_bytes" 2>/dev/null)
  tx_p=$(cat "/sys/class/net/$name/statistics/tx_packets" 2>/dev/null)
  tx_b=$(cat "/sys/class/net/$name/statistics/tx_bytes" 2>/dev/null)
  tx_d=$(cat "/sys/class/net/$name/statistics/tx_dropped" 2>/dev/null)
  addr="none"
  if command -v ifconfig >/dev/null 2>&1; then
    ifc=$(ifconfig "$name" 2>/dev/null)
    addr=$(printf '%s\\n' "$ifc" | sed -n 's/.*inet addr:\\([0-9.]*\\).*/\\1/p' | head -n1)
    if [ -z "$addr" ] || [ "$addr" = "none" ]; then
      addr=$(printf '%s\\n' "$ifc" | sed -n 's/.*inet \\([0-9.]*\\).*/\\1/p' | head -n1)
    fi
    [ -z "$addr" ] && addr="none"
  fi
  printf '%s|%s|%s|%s|%s|%s|%s|%s\\n' "$name" "${oper:-unknown}" "$addr" "${rx_p:-0}" "${rx_b:-0}" "${tx_p:-0}" "${tx_b:-0}" "${tx_d:-0}"
done
"""

_NET_ROUTES = """#!/system/bin/sh
# net_routes.sh <iface?>
if command -v ip >/dev/null 2>&1; then
  ip route 2>/dev/null
  echo "--ip-route--"
fi
if [ -r /proc/net/route ]; then
  while read -r iface dest gw flags _ _ metric _rest; do
    [ "$iface" = "Iface" ] && continue
    if [ -z "$1" ] || [ "$iface" = "$1" ]; then
      printf 'route:%s|%s|%s|%s|%s\\n' "$iface" "$dest" "$gw" "$metric" "$flags"
    fi
  done < /proc/net/route
fi
"""

_NET_DNS = """#!/system/bin/sh
if [ -r /etc/resolv.conf ]; then
  grep -E '^nameserver' /etc/resolv.conf 2>/dev/null
fi
echo "--props--"
getprop net.dns1 2>/dev/null
getprop net.dns2 2>/dev/null
# Android 10+ 无 resolv.conf/net.dns*；DNS 在 dumpsys connectivity 的 LinkProperties。
echo "--dumpsys--"
dumpsys connectivity 2>/dev/null | grep 'DnsAddresses' | grep -oE '[0-9]{1,3}(\\.[0-9]{1,3}){3}' | sort -u | head -n 4
"""

_NET_VERIFY = """#!/system/bin/sh
# net_verify.sh <iface> <target> <count> <restore 0|1>
iface="$1"; target="$2"; count="$3"; restore="$4"
rx0=$(cat "/sys/class/net/$iface/statistics/rx_packets" 2>/dev/null)
rxb0=$(cat "/sys/class/net/$iface/statistics/rx_bytes" 2>/dev/null)
tx0=$(cat "/sys/class/net/$iface/statistics/tx_packets" 2>/dev/null)
txd0=$(cat "/sys/class/net/$iface/statistics/tx_dropped" 2>/dev/null)
gw=""
downed=""
if [ -r /proc/net/route ]; then
  while read -r r_iface dest r_gw flags _ _ metric _rest; do
    [ "$r_iface" = "Iface" ] && continue
    if [ "$dest" = "00000000" ] && [ "$r_iface" = "$iface" ]; then
      gw="$r_gw"
    fi
    if [ "$dest" = "00000000" ] && [ "$r_iface" != "$iface" ]; then
      ifconfig "$r_iface" down 2>/dev/null && downed="$downed $r_iface"
    fi
  done < /proc/net/route
fi
pg=/proc/sys/net/ipv4/ping_group_range
pg_orig=""
if [ -r "$pg" ] && [ -w "$pg" ]; then
  pg_orig=$(cat "$pg" 2>/dev/null)
  printf '0 2147483647\\n' > "$pg" 2>/dev/null
fi
ping_out=$(toybox ping -c "$count" "$target" 2>&1)
sent=$(printf '%s\\n' "$ping_out" | grep -Eo '[0-9]+ packets transmitted' | grep -Eo '[0-9]+')
recv=$(printf '%s\\n' "$ping_out" | grep -Eo '[0-9]+ received' | grep -Eo '[0-9]+')
rx1=$(cat "/sys/class/net/$iface/statistics/rx_packets" 2>/dev/null)
rxb1=$(cat "/sys/class/net/$iface/statistics/rx_bytes" 2>/dev/null)
tx1=$(cat "/sys/class/net/$iface/statistics/tx_packets" 2>/dev/null)
txd1=$(cat "/sys/class/net/$iface/statistics/tx_dropped" 2>/dev/null)
if [ "$restore" = "1" ]; then
  if [ -n "$pg_orig" ]; then
    printf '%s\\n' "$pg_orig" > "$pg" 2>/dev/null
  fi
  for i in $downed; do
    ifconfig "$i" up 2>/dev/null
  done
fi
echo "iface=$iface"
echo "target=$target"
echo "count=$count"
echo "sent=${sent:-0}"
echo "received=${recv:-0}"
echo "gateway=$gw"
echo "rxPackets0=$rx0"
echo "rxBytes0=$rxb0"
echo "txPackets0=$tx0"
echo "txDropped0=$txd0"
echo "rxPackets1=$rx1"
echo "rxBytes1=$rxb1"
echo "txPackets1=$tx1"
echo "txDropped1=$txd1"
echo "downed=$downed"
echo "pgOrig=$pg_orig"
"""


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="net_interfaces",
            description="接口列表（/sys/class/net + operstate + 统计）。",
            input_schema={
                "type": "object",
                "properties": {"iface": {"type": "string"}, "serial": SERIAL_ARG},
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=net_interfaces,
        )
    )
    registry.register(
        Tool(
            name="net_routes",
            description="路由表（/proc/net/route + ip route，recovery 无 ip 则只读 proc）。",
            input_schema={
                "type": "object",
                "properties": {"iface": {"type": "string"}, "serial": SERIAL_ARG},
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=net_routes,
        )
    )
    registry.register(
        Tool(
            name="net_dns",
            description="DNS 配置（/etc/resolv.conf、getprop net.dns*、dumpsys connectivity）。",
            input_schema={"type": "object", "properties": {"serial": SERIAL_ARG}, "additionalProperties": False},
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=net_dns,
        )
    )
    registry.register(
        Tool(
            name="net_verify",
            description=(
                "真实连通性验证（§11.1）：①被测接口唯一默认路由 ②ping_group_range 临时写宽并逐字节还原 "
                "③真实 ICMP（toybox ping）④只信业务接口计数增长且 tx_dropped==0；计数器不得当证据。默认 dry-run。"
            ),
            input_schema={
                "type": "object",
                "required": ["iface"],
                "properties": {
                    "target": {"type": "string", "description": "默认 net.verify.icmp_target"},
                    "count": {"type": "integer", "description": "1–100，默认 5"},
                    "iface": {"type": "string", "description": "被测接口（必填）"},
                    "restore": {"type": "boolean", "description": "默认 true，结束后还原路由与 ping_group_range"},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=net_verify,
        )
    )
    registry.register(
        Tool(
            name="net_capture_start",
            description="抓包启停（tcpdump/dumpcap，若设备无则提示装探针或 host 侧抓）。默认 dry-run。",
            input_schema={
                "type": "object",
                "properties": {
                    "iface": {"type": "string"},
                    "filter": {"type": "string"},
                    "remoteFile": {"type": "string"},
                    "confirmToken": {"type": "string", "description": "L2 确认令牌"},
                    "serial": SERIAL_ARG,
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_WRITE),
            risk_level="L2",
            handler=net_capture_start,
        )
    )
    registry.register(
        Tool(
            name="net_capture_stop",
            description="停止抓包并拉回。",
            input_schema={
                "type": "object",
                "required": ["captureId"],
                "properties": {
                    "captureId": {"type": "string"},
                    "pullLocal": {"type": "string"},
                },
                "additionalProperties": False,
            },
            annotations=dict(ANNOT_READ),
            risk_level="L0",
            handler=net_capture_stop,
        )
    )


def net_interfaces(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    iface = arg_str(params, "iface")
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    remote = remote_tmp_path(base, ".adm_net_ifaces.sh")
    push_script(ctx, serial, _NET_IFACES, remote)
    res = run_script_checked(ctx, serial, remote, [iface or ""], timeout_ms=None, what="net_interfaces 脚本")
    interfaces: List[Dict[str, Any]] = []
    for line in res.stdout.splitlines():
        parts = line.split("|")
        if len(parts) < 8:
            continue
        interfaces.append(
            {
                "name": parts[0],
                "operstate": parts[1],
                "addr": None if parts[2] in ("", "none") else parts[2],
                "rxPackets": _to_int(parts[3]),
                "rxBytes": _to_int(parts[4]),
                "txPackets": _to_int(parts[5]),
                "txBytes": _to_int(parts[6]),
                "txDropped": _to_int(parts[7]),
            }
        )
    return {
        "interfaces": interfaces,
        # 脚本已执行（exit 0）但列表为空 = 真无数据（如无 /sys/class/net），如实标注。
        **({"note": "真无数据：脚本已执行但未发现网络接口"} if not interfaces else {}),
    }


def net_routes(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    iface = arg_str(params, "iface")
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    remote = remote_tmp_path(base, ".adm_net_routes.sh")
    push_script(ctx, serial, _NET_ROUTES, remote)
    res = run_script_checked(ctx, serial, remote, [iface or ""], timeout_ms=None, what="net_routes 脚本")
    routes: List[Dict[str, Any]] = []
    in_ip = False
    for line in res.stdout.splitlines():
        line = line.strip()
        if line == "--ip-route--":
            in_ip = True
            continue
        if line.startswith("route:"):
            parts = line[len("route:"):].split("|")
            if len(parts) < 5:
                continue
            routes.append(
                {
                    "iface": parts[0],
                    "dest": _hex_to_ip(parts[1]),
                    "via": _hex_to_ip(parts[2]),
                    "metric": _to_int(parts[3]),
                    "onlink": bool(int(parts[4], 16) & 0x4),
                }
            )
        elif in_ip and line:
            parsed = _parse_ip_route(line)
            if parsed:
                if iface and parsed["iface"] != iface:
                    continue
                routes.append(parsed)
    return {
        "routes": routes,
        # 脚本已执行（exit 0）但列表为空 = 真无数据（如无路由表），如实标注。
        **({"note": "真无数据：脚本已执行但未发现路由"} if not routes else {}),
    }


def net_dns(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    remote = remote_tmp_path(base, ".adm_net_dns.sh")
    push_script(ctx, serial, _NET_DNS, remote)
    res = run_script_checked(ctx, serial, remote, [], timeout_ms=None, what="net_dns 脚本")
    servers: List[str] = []
    props: Dict[str, str] = {}
    in_props = False
    in_dumpsys = False
    for line in res.stdout.splitlines():
        line = line.strip()
        if line == "--props--":
            in_props = True
            continue
        if line == "--dumpsys--":
            in_props = False
            in_dumpsys = True
            continue
        if in_dumpsys:
            if line and line not in servers:
                servers.append(line)
        elif in_props:
            if line:
                props.setdefault("net.dns%d" % (len(props) + 1), line)
        elif line.startswith("nameserver"):
            parts = line.split()
            if len(parts) >= 2:
                servers.append(parts[1])
    return {
        "servers": servers, "systemProps": props,
        # 脚本已执行（exit 0）但 servers/props 全空 = 真无数据，如实标注。
        **({"note": "真无数据：脚本已执行但未发现 DNS 配置"} if not servers and not props else {}),
    }


def net_verify(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    iface = arg_str(params, "iface", required=True)
    target = arg_str(params, "target", default=str(ctx.config.get_policy("net.verify.icmp_target")))
    count = arg_int(params, "count", default=int(ctx.config.get_policy("net.verify.icmp_count")), min=1, max=100)
    restore = arg_bool(params, "restore", True)
    confirm_token = arg_str(params, "confirmToken")

    if not ctx.config.get_policy("net.counter_is_evidence") is False:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            "net.counter_is_evidence 必须为 false（F12/G10：计数器不是证据）",
            hint="配置不可改；必须发真实流量并把路由绑到被测接口",
            level="L2",
            actionable="blocker",
        )

    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    policy = policy_engine(ctx)
    steps = [
        f"① 确保 {iface} 唯一默认路由（必要时降其它接口）",
        "② ping_group_range 非空（临时写宽，用完逐字节还原）",
        f"③ 真实 ICMP：toybox ping -c {count} {target}",
        "④ 只信业务接口计数（rx_packets/rx_bytes 增长且 tx_dropped==0）",
    ]
    plan = {"tool": "net_verify", "iface": iface, "target": target, "count": count, "restore": restore, "steps": steps,
            "state": {"serial": serial, "mode": base.get("mode")}}
    if policy is not None:
        decision = policy.enforce(
            "L2", tool="net_verify", plan=plan, dry_run=confirm_token is None, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]

    verify_sh = remote_tmp_path(base, ".adm_net_verify.sh")
    push_script(ctx, serial, _NET_VERIFY, verify_sh)
    res = run_script_checked(
        ctx, serial, verify_sh, [iface, target, str(count), "1" if restore else "0"],
        timeout_ms=None, what="net_verify 脚本",
    )
    out = _parse_kv(res.stdout)
    sent = _to_int(out.get("sent"))
    received = _to_int(out.get("received"))
    loss = round((sent - received) / sent * 100.0, 1) if sent else 100.0
    rx_grew = _to_int(out.get("rxPackets1")) > _to_int(out.get("rxPackets0")) and _to_int(out.get("rxBytes1")) > _to_int(out.get("rxBytes0"))
    tx_dropped_ok = _to_int(out.get("txDropped1")) == 0 and _to_int(out.get("txDropped0")) == 0
    gateway = _hex_to_ip(out.get("gateway", "")) or ""
    gateway_no_icmp = bool(gateway and gateway == target and received == 0)
    accept_loss = int(ctx.config.get_policy("net.verify.accept_loss_percent"))
    available = (sent > 0 and loss <= accept_loss and rx_grew and tx_dropped_ok) or (gateway_no_icmp and rx_grew and tx_dropped_ok)
    baseline = {"rxPackets": _to_int(out.get("rxPackets0")), "rxBytes": _to_int(out.get("rxBytes0")),
                "txPackets": _to_int(out.get("txPackets0")), "txDropped": _to_int(out.get("txDropped0"))}
    after = {"rxPackets": _to_int(out.get("rxPackets1")), "rxBytes": _to_int(out.get("rxBytes1")),
             "txPackets": _to_int(out.get("txPackets1")), "txDropped": _to_int(out.get("txDropped1"))}
    return {
        "sent": sent,
        "received": received,
        "lossPercent": loss,
        "iface": iface,
        "gatewayNoIcmp": gateway_no_icmp,
        "available": available,
        "evidence": {"baseline": baseline, "after": after, "downed": out.get("downed", ""), "pgOrig": out.get("pgOrig", "")},
    }


def net_capture_start(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    iface = arg_str(params, "iface")
    filter_ = arg_str(params, "filter")
    confirm_token = arg_str(params, "confirmToken")
    base = read_only_snapshot(ctx, arg_str(params, "serial"))
    serial = base["serial"]
    remote_file = arg_str(params, "remoteFile")
    if not remote_file:
        remote_file = remote_tmp_path(base, ".adm_capture.pcap")
    policy = policy_engine(ctx)
    plan = {"tool": "net_capture_start", "iface": iface, "filter": filter_, "remoteFile": remote_file,
            "state": {"serial": serial, "mode": base.get("mode")}}
    if policy is not None:
        decision = policy.enforce(
            "L2", tool="net_capture_start", plan=plan, dry_run=confirm_token is None, confirm_token=confirm_token
        )
        if decision.get("action") == "plan":
            return decision["payload"]
    snap = full_snapshot(ctx, for_write=True, serial=serial)
    state = state_mgr(ctx)
    if state is not None:
        state.require_root(snap, "net_capture_start")
    # 探测 tcpdump / dumpcap
    has_tcpdump = _which(ctx, serial, "tcpdump")
    if not has_tcpdump:
        raise MCPError(
            ErrorCode.TOOL_MISSING,
            "本域无 tcpdump/dumpcap",
            hint="提示装探针（probe_push）或 host 侧抓；不静默降级",
            level="L2",
            actionable="retryable",
        )
    cmd = "tcpdump -i " + (iface or "any")
    if filter_:
        cmd += " -f " + _quote_filter(filter_)
    cmd += " -w " + remote_file
    script = "#!/system/bin/sh\n" + cmd + "\n"
    script_remote = remote_tmp_path(base, ".adm_capture_" + uuid.uuid4().hex[:8] + ".sh")
    push_script(ctx, serial, script, script_remote)
    job_id = shell_mod.start_bg_job(ctx, serial, script_remote, [], remote_tmp_path(base, ".adm_capture_out.txt"), "shell")
    capture_id = uuid.uuid4().hex[:12]
    _CAPTURES[capture_id] = {"jobId": job_id, "serial": serial, "remoteFile": remote_file}
    return {"captureId": capture_id, "remoteFile": remote_file}


def net_capture_stop(params: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
    capture_id = arg_str(params, "captureId", required=True)
    pull_local = arg_str(params, "pullLocal")
    cap = _CAPTURES.get(capture_id)
    if cap is None:
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"captureId 无效: {capture_id}",
            hint="用 net_capture_start 返回的 captureId",
            level="L0",
            actionable="blocker",
        )
    serial = cap["serial"]
    # 中断抓包（KILL，属本工具域内清理，不走 L2 闸）。
    _signal_capture(ctx, cap["jobId"])
    base = read_only_snapshot(ctx)
    info = wait_file_stable(ctx, serial, cap["remoteFile"], timeout_ms=60000, base=base)
    if not pull_local:
        import tempfile
        fd, local = tempfile.mkstemp(prefix="adm_capture_", suffix=".pcap")
        os.close(fd)
        os.unlink(local)
        pull_local = local
    res = ctx.transport.pull(serial, cap["remoteFile"], pull_local, timeout_ms=None)
    if res.exit_code != 0:
        raise MCPError(
            ErrorCode.BUSINESS_FAILURE,
            f"抓包文件拉取失败（设备在场，pull 未成功）: {cap['remoteFile']}",
            hint="检查设备可达性与 remoteFile 是否已产出",
            evidence={"remote": cap["remoteFile"], "stderr": res.stderr[:256]},
            level="L0",
            actionable="blocker",
        )
    return {"captureId": capture_id, "localPath": pull_local, "bytes": info.get("bytes", 0)}


# ---- 辅助 ----

def _to_int(value: Any) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _hex_to_ip(hexstr: str) -> str:
    # /proc/net/route 用小端 8 位 hex（如 0102A8C0 → 192.168.2.1）
    h = str(hexstr).strip()
    if not h or h == "0" * 8:
        return ""
    if len(h) != 8:
        return ""
    try:
        return ".".join(str(int(h[i:i + 2], 16)) for i in (6, 4, 2, 0))
    except ValueError:
        return ""


def _parse_ip_route(line: str) -> Dict[str, Any]:
    toks = line.split()
    if not toks or toks[0] == "default":
        if toks and toks[0] == "default":
            dest = "0.0.0.0"
            toks = toks[1:]
        else:
            return {}
    else:
        return {}
    parsed: Dict[str, Any] = {"iface": "", "dest": dest, "via": "", "metric": 0, "onlink": False}
    for tok in toks:
        if tok.startswith("via"):
            parsed["via"] = toks[toks.index(tok) + 1] if toks.index(tok) + 1 < len(toks) else ""
        elif tok.startswith("dev"):
            parsed["iface"] = toks[toks.index(tok) + 1] if toks.index(tok) + 1 < len(toks) else ""
        elif tok.startswith("metric"):
            try:
                parsed["metric"] = int(toks[toks.index(tok) + 1])
            except (ValueError, IndexError):
                pass
        elif tok == "onlink":
            parsed["onlink"] = True
    return parsed


def _parse_kv(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if "=" in line:
            k, _, v = line.partition("=")
            out[k] = v
    return out


def _which(ctx: Any, serial: str, name: str) -> bool:
    res = ctx.transport.run_adb(["-s", serial, "shell", "which", name], timeout_ms=None)
    return res.exit_code == 0 and bool(res.stdout.strip())


def _quote_filter(f: str) -> str:
    # tcpdump 过滤表达式：单引号包裹（设备侧脚本内安全；过滤表达式不含用户注入的引号）
    return "'" + f.replace("'", "") + "'"


def _signal_capture(ctx: Any, job_id: str) -> None:
    """中断抓包作业（复用 shell 后台作业通道；域感知路径 + 退出码校验，绝不静默失效）。"""
    from .shell import _BG_SIGNAL, _JOBS, _push_helper

    job = _JOBS.get(job_id)
    if job is None:
        return
    serial = job["serial"]
    signal_remote = remote_tmp_path(job.get("base"), ".adm_bg_signal.sh")
    _push_helper(ctx, serial, _BG_SIGNAL, signal_remote)
    run_script_checked(
        ctx, serial, signal_remote, [job["pidFile"], job["script"], "KILL"],
        timeout_ms=None, what="抓包中断脚本",
    )
