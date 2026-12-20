#!/system/bin/sh
# state_probe.sh —— 设备侧状态快照脚本（§5.1）。由 state.py 落盘推送后执行。
#
# 输出 PROBE_V1 行协议（KEY=VALUE / 结构化记录行），state.py 解析。
# 硬约束（正文级）：
#   - 只读探测（T9：/data 判定全部只读——/proc/mounts + 挂载标志 rw，不做真实写入探活；
#     影子目录防伪由 fstype 判 tmpfs/ramfs/rootfs 承担，见 state.py _determine_data）。
#   - 不假设 `/sbin`（F2）；不假设 `ip`/`route`（F3）——一律 `/proc` `/sys` 读取 + toybox。
#   - root 判定不用 `su 0 id`（F18）；`dmesg` 绝不带 `-c`（R16）。
#   - grep 一律 `-E`（F13）；此处避免 grep，用 shell 匹配。

echo "PROBE_V1"

# ---- 基础身份 ----
id_raw=$(id 2>/dev/null)
echo "idRaw=${id_raw:-unknown}"
echo "idUid=$(id -u 2>/dev/null)"

# ---- 属性（recovery 也读得到 ro.*）----
for k in ro.boot.slot_suffix ro.debuggable ro.build.type ro.secure sys.boot_completed \
         ro.product.device ro.product.name ro.boot.serialno ro.boot.hardware; do
  v=$(getprop "$k" 2>/dev/null)
  echo "prop.${k}=${v:-unknown}"
done

# ---- recovery 二进制旁证 ----
if [ -e /system/bin/recovery ]; then
  echo "recoveryBin=1"
else
  echo "recoveryBin=0"
fi

# ---- su 探测（F18：一律 su -c，不用 su 0 id）----
su_ctx=$(su -c id 2>/dev/null)
if [ -n "$su_ctx" ]; then
  echo "suContext=$su_ctx"
  echo "suUid=$(printf '%s' "$su_ctx" | sed -n 's/.*uid=\([0-9]*\).*/\1/p')"
else
  echo "suContext=none"
  echo "suUid=none"
fi
mag_v=$(magisk -v 2>/dev/null)
echo "magiskVersion=${mag_v:-none}"

# ---- /data 挂载与可写（F19：只看「能写」一定误判 → 先判真挂载点）----
# 只读判定依据：/proc/mounts 固定 6 字段（source target fstype opts freq passno）。
# 与 /proc/self/mountinfo 同源（内核挂载表），但 mountinfo 的 mount_point 是第 5 字段、
# `-` 分隔符之后才是 fstype；旧版把它错位读成「第 3 字段（maj:min）为 target」，
# 导致 /data 恒判未挂载（T9 根因，真机复现）。
data_mnt=0
data_opts="none"
data_fstype="none"
data_rw=0
data_known=0
if [ -r /proc/mounts ]; then
  data_known=1
  while read -r src target fstype opts freq passno; do
    if [ "$target" = "/data" ]; then
      data_mnt=1
      data_opts="$opts"
      data_fstype="$fstype"
      case ",$opts," in
        *,rw,*) data_rw=1 ;;
      esac
    fi
  done < /proc/mounts
fi
echo "dataMountKnown=$data_known"
echo "dataMountPoint=$data_mnt"
echo "dataMountOpts=$data_opts"
echo "dataFstype=$data_fstype"
echo "dataRw=$data_rw"

# /data/local/tmp 就绪（F6：tmpfs 不自动创建；只读存在性检查——判定不产生副作用）。
ltmp=0
if [ -d /data/local/tmp ]; then
  ltmp=1
fi
echo "dataLocalTmpReady=$ltmp"

# ---- 挂载表（供 is_mount_point / device_mounts；同源 /proc/mounts）----
if [ -r /proc/mounts ]; then
  while read -r src target fstype opts freq passno; do
    echo "mount:${target}|${fstype}|${opts}"
  done < /proc/mounts
fi

# ---- 分区表（device_partitions）----
if [ -r /proc/partitions ]; then
  while read -r _major _minor blocks name; do
    case "$name" in
      [0-9]*) continue ;;
      mmcblk*|sda*|sdb*|sdc*|sdd*|nvme*|vda*|loop*|zram*)
        echo "partition:${name}|${blocks}|unknown|block"
        ;;
    esac
  done < /proc/partitions
fi

# ---- 网络接口（net_interfaces；计数只作展示，不作连通性证据 F12）----
for iface in /sys/class/net/*; do
  [ -e "$iface" ] || continue
  name=${iface##*/}
  oper=$(cat "$iface/operstate" 2>/dev/null)
  rx_p=$(cat "$iface/statistics/rx_packets" 2>/dev/null)
  rx_b=$(cat "$iface/statistics/rx_bytes" 2>/dev/null)
  tx_p=$(cat "$iface/statistics/tx_packets" 2>/dev/null)
  tx_b=$(cat "$iface/statistics/tx_bytes" 2>/dev/null)
  tx_d=$(cat "$iface/statistics/tx_dropped" 2>/dev/null)
  addr="none"
  if command -v ifconfig >/dev/null 2>&1; then
    ifc_out=$(ifconfig "$name" 2>/dev/null)
    addr=$(printf '%s\n' "$ifc_out" | sed -n 's/.*inet addr:\([0-9.]*\).*/\1/p' | head -n 1)
    if [ -z "$addr" ] || [ "$addr" = "none" ]; then
      addr=$(printf '%s\n' "$ifc_out" | sed -n 's/.*inet \([0-9.]*\).*/\1/p' | head -n 1)
    fi
    [ -z "$addr" ] && addr="none"
  fi
  echo "iface:${name}|${oper:-unknown}|${addr}|${rx_p:-0}|${rx_b:-0}|${tx_p:-0}|${tx_b:-0}|${tx_d:-0}"
done

# ---- 路由（net_routes；recovery 无 route 命令 → 读 /proc/net/route）----
if [ -r /proc/net/route ]; then
  # 跳过表头行；列：Iface Destination Gateway Flags RefCnt Use Metric MTU Window IRTT
  while read -r iface dest gw flags _refcnt _use metric _rest; do
    case "$iface" in
      Iface) continue ;;
    esac
    echo "route:${iface}|${dest}|${gw}|${metric}|${flags}"
  done < /proc/net/route
fi

# ---- dmesg 可读性（R16：绝不 -c）----
if dmesg >/dev/null 2>&1; then
  echo "dmesgReadable=1"
else
  echo "dmesgReadable=0"
fi

echo "END"
