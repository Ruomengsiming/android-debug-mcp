# Skyward recovery 自带帧缓冲截图机制 — 排查证据

- 目标设备：Mi MIX4，Skyward recovery，`adb devices -l` 显示状态 `recovery`
- serial 已按约定去敏化为 `<serial_A>`（排查时使用了设备的真实 serial，本文件及所有代码/文档/证据中一律不出现真实 serial）
- adb：`C:\adb\adb.exe`，PowerShell 5.1（不用 `&&`；所有 adb shell 字符串用单引号包裹）
- 性质：阶段 A 只读枚举 + 阶段 B 一次授权验证截图；**未做任何代码改动**

---

## 结论（TL;DR）

**找到。** Skyward 的「recovery capture」不是一个独立二进制，而是 **`/system/bin/recovery` 本体的一个子命令 `capture`**。

- 二进制：`/system/bin/recovery`（11369160 字节，`skyward 0.6.1`）
- 子命令签名：`recovery capture [--count N] [--interval MS] [--card PATH] <OUT>`
- 输出：`<OUT>/cap-000.rgba`、`cap-001.rgba` … **raw RGBA**，**无 PNG/JPEG 封装、无文件头**
- 尺寸：**1080×2400**，每像素 4 字节 → **10368000 字节/帧**（实测精确吻合）
- 后端：**DRM/KMS**（`/dev/dri/card0`），**不是 fbdev**（设备上无 fbdev 节点）

---

## 阶段 A — 只读枚举真实输出

### A1. 目录枚举（找名字含 screencap|capture|snapshot|screen|shot|fb|dump|grab）

命令：`& "C:\adb\adb.exe" -s <serial_A> shell 'ls /system/bin /system/xbin /sbin /tmp /vendor/bin 2>/dev/null'`

`/system/bin` 完整清单（按字母序；其中**无 `screencap`、无 `input`、无 `snapshot`**）：

```
7za, acpi, adbd, aera-cellular-launch.sh, aera-cellular-provider, avbctl, base64,
basename, blockdev, bootstrap, cal, cat, charger, chattr, chcon, chgrp, chmod, chown,
chroot, chrt, cksum, clear, cmp, comm, cp, cpio, crash_dump64, cut, date, dd,
defrag.f2fs, devmem, df, diff, dirname, dmesg, dos2unix, du, dump.f2fs, e2fsck,
e2fsdroid, echo, egrep, env, expand, expr, fallocate, false, fastbootd, fgrep, file,
find, flock, fmt, free, fsck.f2fs, fsync, gatekeeperd, getconf, getenforce, getevent,
getprop, grep, groups, gunzip, gzip, head, hostname, hwclock, hwservicemanager,
i2cdetect, i2cdump, i2cget, i2cset, iconv, id, ifconfig, init, inotifyd, insmod,
install, ionice, iorenice, keystore, kill, killall, linker64, linker_asan64, ln,
load_policy, log, logcat, logd, logname, losetup, ls, lsattr, lsmod, lsof, lspci,
lsusb, magisk, magisk-alpha, magisk-runtime, make_f2fs, md5sum, microcom, mkdir,
mke2fs, mkfifo, mkfs.ext2, mkfs.ext3, mkfs.ext4, mknod, mkswap, mktemp,
modem_loader.ko, modinfo, modprobe, more, mount, mountpoint, mv, nc, netcat,
netstat, nice, nl, nohup, nproc, nsenter, od, paste, patch, pgrep, pidof, pkill,
pmap, printenv, printf, ps, pwd, readelf, readlink, realpath, reboot, recovery,
renice, resetprop, resize.f2fs, restorecon, rm, rmdir, rmmod, runcon, sdcard, sed,
sendevent, seq, servicemanager, setenforce, setprop, setsid, sgdisk, sh, sha1sum,
sha224sum, sha256sum, sha384sum, sha512sum, sleep, sload_f2fs, sort, split, start,
stat, stop, strings, stty, swapoff, swapon, sync, sysctl, tac, tail, tar, taskset,
tee, test, time, timeout, toolbox, top, touch, toybox, tr, true, truncate, tty,
ueventd, ulimit, umount, uname, uniq, unix2dos, unlink, unshare, update_engine_sideload,
uptime, usleep, uudecode, uuencode, uuidgen, vdc, vmstat, vold,
vold_prepare_subdirs, wait_for_keymaster, watch, watchdogd, wc, which, whoami, xargs,
xxd, yes, zcat, zstd
```

`/tmp`（枚举时）：

```
aera-cellular           (dir)
aera-cellular-daemon.lock
aera-cellular-operation.lock
cap                     (dir)   <-- 见 A2，内含 cap-000.rgba
tap.sh
```

`/vendor/bin` 与关键词最接近的一个候选：`capture.sh` — **是误报，见 A4。**
`/vendor/bin` 另有大量音频工厂测试二进制（`audio-factory-test`、`cplay`、`playback.sh` 等）。
`/system/xbin` 未出现在输出中（该目录不存在）。
`/sbin` 无输出（该目录不存在或为空）。

### A2. `which` 与可执行性判定

命令：`& "C:\adb\adb.exe" -s <serial_A> shell 'which screencap capture screenshot snapshot screen shot 2>/dev/null'`

输出：**空**（只有我加的 `---which-done---` 分隔符）。
→ 确认 **`screencap` / `input` / `screenshot` / `snapshot` 等均不存在**，与已知前提一致。

命令：对候选逐个判可执行

```
== /vendor/bin/capture.sh ==
EXEC
== /tmp/cap ==
EXEC            (注：这是目录，"EXEC" 对目录测试无意义)
== /tmp/tap.sh ==
NOT-EXEC
== /system/bin/recovery ==
EXEC
```

### A3. fbdev 枚举 — **不存在**

命令：`& "C:\adb\adb.exe" -s <serial_A> shell 'ls -l /dev/fb0 /dev/graphics/fb0 2>/dev/null; ls /sys/class/graphics/ 2>/dev/null; cat /sys/class/graphics/fb0/* 2>/dev/null | head -20'`

输出：**三项全空。**

→ **设备上没有任何 fbdev 节点**：无 `/dev/fb0`、无 `/dev/graphics/fb0`、`/sys/class/graphics/` 为空。
→ 因此 Skyward 的 capture 不可能走 Linux framebuffer 接口，只能走 DRM/KMS（见 A5）。

补充：`/proc/cmdline` 里有 `video=vfb:640x400,bpp=32,memsize=3072000`，但那是内核虚拟 framebuffer 参数，**不产生可打开的设备节点**，与截图无关。

### A4. `/vendor/bin/capture.sh` 排除理由（误报）

命令：`head -40 /vendor/bin/capture.sh`；`file /vendor/bin/capture.sh /tmp/cap`

真实输出：

```
/vendor/bin/capture.sh: symbolic link to /vendor/bin/audio-factory-test
/tmp/cap:               directory
```

- `capture.sh` 是 **符号链接 → `/vendor/bin/audio-factory-test`**，是一个 **ELF 二进制**。
- 其 `strings` 内容全是音频工厂测试：`mixer_open`、`mixer_get_ctl_by_name`、
  `fd-spk`、`top-spk`、`main-mic`、`us_mic`、`ultrasound`、`KHZ_48`/`KHZ_96`/`KHZ_192`、
  `/system/bin/tinycap`、`/system/bin/tinyplay`、`/vendor/etc/audio-test-config`。
- → **它是音频采集/播放的产线测试工具，与屏幕帧缓冲无关。** 名字里带 `capture` 纯属误导。

### A5. `/tmp/cap` 是目录，内含一帧原始帧缓冲

命令：`ls -la /tmp/cap`

```
total 10128
drwxrwxrwx 2 root root       60 2026-12-20 06:36 .
drwxrwxrwt 33 root root     1140 1971-02-09 00:19 ..
-rw-rw-rw- 1 root root 10368000 2026-12-20 06:36 cap-000.rgba
```

- `10368000 = 1080 × 2400 × 4` → 恰好一帧 1080×2400 RGBA。
- 该文件时间戳 **06:36，早于本次排查运行（06:38）**，说明在子代理到达之前已有一次 capture 落盘。
  这是 Skyward 自身产出该文件的**间接证据**（文件名模式 `cap-000.rgba` 与 recovery 的帮助文案完全一致）。

### A6. `/system/bin/recovery --help` — 找到 `capture` 子命令

命令：`& "C:\adb\adb.exe" -s <serial_A> shell '/system/bin/recovery --help 2>&1 | head -30'`

相关行（原文）：

```
Skyward recovery

Usage: recovery <COMMAND>

  ...
  kms         List the display connectors, their modes, CRTCs and planes
  haptic      Play the vibration motor's click once, ...
  capture     Save what the panel shows, as raw RGBA files cap-000.rgba onwards
  clock       Set the system clock from the RTC ...
  ...
  ui          Drive the panel and touchscreen with the recovery UI
  help        Print this message or the help of the given subcommand(s)

Options:
  -h, --help     Print help
  -V, --version  Print version
```

命令：`/system/bin/recovery --version`

```
skyward 0.6.1
```

### A7. `recovery capture --help` — **调用签名**

命令：`/system/bin/recovery capture --help`（真实输出，exit 0）

```
Save what the panel shows, as raw RGBA files cap-000.rgba onwards

Usage: recovery capture [OPTIONS] <OUT>

Arguments:
  <OUT>

Options:
      --count <COUNT>        [default: 1]
      --interval <INTERVAL>  Pause between captures, in milliseconds [default: 100]
      --card <CARD>          [default: /dev/dri/card0]
  -h, --help                 Print help
```

- `<OUT>`：输出**目录**（不是文件路径）
- `--card` 默认 `/dev/dri/card0` → **走 DRM，印证 A3 无 fbdev**
- `--count`/`--interval`：连拍张数与间隔

### A8. Skyward 身份 / 分区

`/etc/recovery.fstab`（节选，已去版权头）：

```
#device         mount point      fstype        [device2] [length=]
system                                                  /system                erofs   ro                                                   wait,slotselect,avb=vbmeta_system,logical,first_stage_mount
system_ext                                              /system_ext            erofs   ro                                                   wait,slotselect,avb=vbmeta_system,logical,first_stage_mount
```

`/proc/cmdline`（节选）：

```
ramoops_memreserve=4M log_buf_len=256K rcupdate.rcu_expedited=1 rcu_nocbs=0-7 kpti=off
console=ttyMSM0,115200n8 androidboot.hardware=qcom ... video=vfb:640x400,bpp=32,memsize=3072000
... androidboot.usbcontroller=a600000.dwc3 ...
```

`ls /system`：

```
bin
etc
lib64
```

- `/system/build.prop`：**不存在**（空输出）。
- 注：`/system` 只有 bin/etc/lib64 三项，是 recovery 分区视角，不是完整 Android 系统分区。

### A9. `/dev/dri` 与运行进程

```
=== /dev/dri ===
crw-rw-rw- 1 root graphics 226,   0 1971-02-09 00:19 card0
crw-rw-rw- 1 root graphics 226, 128 1971-02-09 00:19 renderD128

=== ps | grep recov ===
root  446  1  463900  86564 do_sys_poll  0 S recovery
root  628  2      0      0 [cds_recovery_wor k] 0 I
```

- `/dev/dri/card0`（DRM control）与 `/dev/dri/renderD128`（GEM/render）均存在。
- `recovery` 由 init 作为 PID 446（PPID 1）常驻运行 — 这正是 adb 连接到的进程。
- 另注：`/tmp/drmscreen64` 本次**未推送**（本次排查未占用，也未依赖它）。

---

## 阶段 B — 验证一次 capture

### B0. 选输出目录

`mount | grep -E 'sdcard|tmp'` 判定（PowerShell 单引号传入 `grep -E` 管道模式在设备端 sh 被二次解析，实际只匹配到 sdcard 侧；结论如下）：

- `/sdcard` 存在但为 **空目录**（`drwxr-xr-x 2 root root 40 1970-01-01 00:00`）——recovery 态下实际存储**未挂载**，不可作为写盘目标。
- `/tmp` 是 tmpfs，且 A5 已证明 Skyward 自己能往里写 10MB 文件 → **选 `/tmp`**。

`mkdir -p /tmp/sky_cap_test` → `mkdir exit=0`

### B1. 运行

命令：

```
& "C:\adb\adb.exe" -s <serial_A> shell '/system/bin/recovery capture --count 1 /tmp/sky_cap_test 2>&1; echo "CAPTURE_EXIT=$?"; echo "=== result ==="; ls -la /tmp/sky_cap_test'
```

真实输出：

```
/tmp/sky_cap_test/cap-000.rgba 1080x2400 in 48 ms
CAPTURE_EXIT=0
=== result ===
total 10128
drwxrwxrwx 2 root root     60 2026-12-20 06:38 .
drwxrwxrwt 5 root shell   160 2026-12-20 06:38 ..
-rw-rw-rw- 1 root root 10368000 2026-12-20 06:38 cap-000.rgba
```

记录：

| 项目 | 值 |
|---|---|
| 命令串 | `/system/bin/recovery capture --count 1 /tmp/sky_cap_test` |
| 退出码 | **0** |
| stdout 自报 | `/tmp/sky_cap_test/cap-000.rgba 1080x2400 in 48 ms` |
| 设备落盘路径 | `/tmp/sky_cap_test/cap-000.rgba` |
| 输出字节数 | **10368000** |
| 格式 | **raw RGBA**（非 PNG、非 JPEG、无文件头） |
| 尺寸 | **1080 × 2400**，4 字节/像素（10368000 = 1080×2400×4，精确吻合，无额外帧头） |
| 耗时 | 48 ms |

### B2. pull 与本地校验

```
& "C:\adb\adb.exe" -s <serial_A> pull /tmp/sky_cap_test/cap-000.rgba "I:\MiMo\android-debug-mcp\probes\sky_cap_test_cap-000.rgba"
```

真实输出：

```
/tmp/sky_cap_test/cap-000.rgba: 1 file pulled, 0 skipped. 26.8 MB/s (10368000 bytes in 0.369s)
```

本地 Python（`$env:MIMO_PYTHON`，未 pip install 任何包）校验：

```python
f=open(r'...\probes\sky_cap_test_cap-000.rgba','rb'); d=f.read(16)
```

输出：

```
first16 f3f3f3fff3f3f3fff3f3f3fff3f3f3ff
not-png
not-jpeg
size 10368000
expected 1080x2400x4 = 10368000
```

结论：

- 文件头 `89 50 4E 47` (PNG) → **否**；`FF D8` (JPEG) → **否**。确认 **raw**。
- 首 16 字节 = 4 个像素 `F3 F3 F3 FF`，即 **R=243, G=243, B=243, A=255** —— 正是 Skyward 主页的浅灰白背景。
- 第 4 字节恒为 `FF`，说明是 **不透明 alpha**；布局为 `R,G,B,A`（与 `drmscreen64` 走 `rgbx` 时的末字节 padding/alpha 一致，两者可直接互换使用）。
- `size == 1080×2400×4`，**零字节帧头**，可 `PIL.Image.frombytes('RGBA',(1080,2400),bytes)` 直接还原。

---

## 结论汇总

| 项 | 结论 |
|---|---|
| 找到与否 | **找到** |
| 机制 | Skyward recovery **自带**的 `recovery capture` 子命令（非独立二进制） |
| 二进制路径 | `/system/bin/recovery`（`skyward 0.6.1`，11369160 字节，常驻 PID，PPID 1） |
| 调用签名 | `recovery capture [--count N] [--interval MS] [--card PATH] <OUT>` |
| 参数含义 | `<OUT>`=输出**目录**；`--count` 默认 1；`--interval` 默认 100ms；`--card` 默认 `/dev/dri/card0` |
| 输出格式 | **raw RGBA**，文件名 `cap-000.rgba` 起递增；无 PNG/JPEG 封装 |
| 尺寸 | **1080×2400**，10368000 字节/帧，无文件头 |
| 后端 | **DRM/KMS**（`/dev/dri/card0`、`renderD128`）；**fbdev 不存在** |
| 退出码 | **0**；stdout 自报 `1080x2400 in 48 ms` |
| pull 校验 | 10368000 字节，非 PNG/JPEG，首字节 `F3F3F3FF`，与 1080×2400×4 精确吻合 |
| 排除项 | `/vendor/bin/capture.sh` 是 `audio-factory-test` 的符号链接（音频产线测试，误报）；`screencap`/`input`/`screenshot`/`snapshot` 均不存在 |

---

## 该机制如何被 `recovery_screenshot` 复用（仅描述，不实现）

`recovery_screenshot` 不必再依赖自研 `drmscreen64` 探针：Skyward 的 recovery 二进制**已经内置**了同一条
DRM → 帧内存 → 原始 RGBA 的取帧路径，只是把它暴露成了一个 CLI 子命令。复用方式可以完全退化为
**一次 adb shell + 一次 adb pull + 一段纯 Python 包装**：

1. 在设备上执行 `mkdir -p <OUT>` 后调用 `/system/bin/recovery capture --count 1 <OUT>`
   （`<OUT>` 用 `/tmp/...`；`/sdcard` 在 recovery 态未挂载、不可写）。
2. 读取它自报的 stdout（形如 `<OUT>/cap-000.rgba 1080x2400 in <ms> ms`）以确定实际落盘文件名与尺寸，
   而不是硬编码。
3. `adb pull` 该 `.rgba` 文件到本地，按 1080×2400、4 字节/像素、无帧头，用
   `PIL.Image.frombytes('RGBA', (1080, 2400), data)` 还原，再 `.convert('RGB').save(...)` 得到 PNG。
4. 这样 `drmscreen64`（`GETFB`→`PRIME_HANDLE_TO_FD`→`mmap`）就降为**兜底路径**：
   仅当设备未运行 Skyward（例如裸 TWRP，`recovery` 二进制里没有 `capture` 子命令）时才需要它。
   两条路径的像素布局一致（末字节均为不透明 padding/alpha），因此封装成一个统一的 raw→PNG 步骤即可。
5. 附加红利：`recovery kms` 可直接列出 connectors/modes/CRTCs/planes，用于在需要时枚举显示平面，
   而不是只能靠硬编码 `/dev/dri/card0`。

---

## 未改动声明

- 无代码改动；未触碰 `I:\MiMo\mix4-twrp`；未改动系统 Python 安装；未 pip install。
- 未执行 git init/add/commit/push。
- 设备侧仅新增 `/tmp/sky_cap_test/cap-000.rgba`（本次授权截图产物，**故意保留作为证据**，未清理）。
- 本地证据：`I:\MiMo\android-debug-mcp\probes\sky_cap_test_cap-000.rgba`（10368000 字节）。