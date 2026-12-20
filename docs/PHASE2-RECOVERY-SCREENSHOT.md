# PHASE 2 — `recovery_screenshot` 可行性判定（设备侧 DRM 探针读回 scanout 帧）

- **项目**：android-debug-mcp（通用安卓调试 MCP 服务）
- **规格权威**：`docs/SPEC.md`（§2.4 `recovery_screenshot`、§12 U8、§1.5 术语）
- **真机**：`<serial_A>`（recovery 域，高通 `qcom,mdss_mdp` / `msm_drm` / DPU）
- **判定**：**（a）可实现** —— 编译通过，标准 DRM ioctl 路径存在，且**真机读回已在本任务下获得授权并成功验证**（读到真实 TWRP 恢复界面像素，非黑/非空白）
- **日期**：2026-12-19

---

## 0. 结论速览（TL;DR）

| 项 | 结果 |
|---|---|
| 判定 | **可实现（a）** |
| 工作通道 | `GETCRTC`/`GETPLANE` 枚举 → **legacy `GETFB`** → `PRIME_HANDLE_TO_FD` → `mmap` |
| 编译 | ✅ NDK r29 clang 21.0.0，`--target=aarch64-linux-android21 -static`，静态 ELF64 AArch64，**零错误零警告** |
| 真机验证 | ✅ 已推送（获用户一次性授权）并运行：读到 `1080×2400`、`pitch=4352`、`bpp=32`、`depth=24`，`mmap` 得到 10,444,800 字节，内容为**真实 TWRP 恢复界面**（"Skyward" 标题、Xiaomi MIX 4 / odin、安装/备份/恢复/挂载/解密 菜单） |
| 关键发现 | **`GETFB2`（现代多平面路径）在本设备返回 `EINVAL`，但 legacy `GETFB` 成功** —— 实现必须用 legacy `GETFB`，不能按规格初稿字面用 `GETFB2` |
| 遗留风险 | ① fb_id 会**随 TWRP 重提交而变化**（实测 59→205→59），需读前重新枚举 + 重试；② 读回需 `CAP_SYS_ADMIN`（真机 su 具备，已验证） |
| SPEC §2.4 修订 | **无需改「不可实现」**；建议补一句技术修正：实际工作通道是 legacy `GETFB`（`GETFB2` 在本驱动/内核 5.4 返回 `EINVAL`） |
| §12 U8 状态 | 建议由 `unverified（Phase 2）` 更新为「已在 <serial_A> recovery 真机验证读回成功，仍建议标 `unverified` 以便在其它设备复验」 |

---

## 1. 真机探测证据表（只读，未推送任何持久内容）

### 1.1 图形栈与节点

| 探测项 | 结果 | 证据 |
|---|---|---|
| 模式 | recovery | `getprop sys.boot.mode` 为空；fingerprint `Xiaomi/odin/odin:unknown/RKQ1.211001.001/V816.0.8.0.UKMCNXM:user/release-keys`；`/proc/version` = Linux 5.4.259-qgki |
| 驱动 | `msm_drm` v1.4.0 | 探针 `DRM_IOCTL_VERSION`：`name='msm_drm' date='20130625'` |
| `/dev/dri` | `card0`（226,0）、`renderD128`（226,128），均 `crw-rw-rw- root graphics` | `ls -l /dev/dri/` |
| `/dev/fb*`、`/dev/graphics/*` | **不存在** | `ls /dev/fb*`、`ls /dev/graphics/` → No such file or directory |
| `/sys/class/drm` | 仅 card0 / card0-DSI-1 / card0-Virtual-1 / renderD128 / sde-crtc-0 / sde-crtc-1 / ttm / version；**无 `card0-plane*`** | `for d in /sys/class/drm/*; do ls $d; done` |
| 活动显示 | card0-DSI-1 `status=connected` `enabled`，modes 含 `1080x2400x120cmd`；card0-Virtual-1 `connected` 但 `disabled` | `cat /sys/class/drm/card0-DSI-1/{status,enabled,modes}` |
| `/sys/kernel/debug` | **不存在**（无 debugfs，故无 plane/crtc debug 节点可用） | `ls /sys/kernel/`（无 `debug`） |
| `screencap`/`screenshot`/`fbcat`/`minui` | 均不存在 | 既有 U8 记录 |
| 读 `/dev/dri/card0` 的 `read()` | **阻塞**（`head -c 16` 超时 rc=124），无 shell 侧像素流 | `timeout 3 head -c 16 /dev/dri/card0` → rc=124 |

### 1.2 权限与能力（关键前提）

| 探测项 | 结果 | 意义 |
|---|---|---|
| 运行身份 | `uid=0(root)` context `u:r:su:s0` | 探针以 root 运行 |
| 能力 | `CapEff=0000003fffffffff` → **含 CAP_SYS_ADMIN（bit 21）** | `GETFB`/`GETFB2` 取 GEM handle 需 DRM master **或** CAP_SYS_ADMIN；已具备 |
| DRM master | 当前 master 为 pid 446 `recovery`（TWRP） | 探针**非 master**，靠 CAP_SYS_ADMIN 取 handle |
| PRIME 能力 | `DRM_CAP_PRIME = 0x3`（IMPORT|EXPORT） | `PRIME_HANDLE_TO_FD` 可用 |
| DUMB 能力 | `DRM_CAP_DUMB_BUFFER = 0x1` | dumb 缓冲可用（作对照用） |

### 1.3 枚举（探针实测，真机）

```
[getresources] counts: fbs=0 crtcs=2 conns=2 encoders=2 range=0x0..16384x8640
  crtc id=132 fb_id=59 mode_valid=1 x=0 y=0 gamma=0 mode=1080x2400@120 flags=0x40000000
  crtc id=193 fb_id=0 mode_valid=0 ... mode=0x0@0
[getplaneres] OK count_planes=16
  plane[0] id=63 crtc_id=132 fb_id=59 possible=0x3 formats=48   <- 活动平面
  plane[1..15] id=83..129 crtc_id=0 fb_id=0 (inactive)
```

- 活动扫描路径：**plane 63 → crtc 132 → fb_id 59 → 1080×2400@120**（模式 flags=0x40000000）。
- **`GETRESOURCES count_fbs=0`**：`fb_list` 枚举为空。这与「GETFB(59) 能找到 fb 59」表面矛盾，根因见 §4.2 —— 实测 fb_id 在不同次运行间为 59→205→59，说明 **TWRP 在持续重提交（销毁/新建 fb）**，`GETRESOURCES` 恰好在空窗口取到 0；不代表没有活动 fb。

### 1.4 读回（真机实测，核心证据）

```
[fb2#59] GETFB2(fb=59) FAIL errno=22 (Invalid argument)          <-- 现代 GETFB2 被内核拒绝
[legacy GETFB fb=59] OK: w=1080 h=2400 pitch=4352 bpp=32 depth=24 handle=1
[legacy->PRIME fb=59] fd=4
[legacy->PRIME fb=59] mmap OK size=10444800 map=0x739ed9d000
    hex[0..256]: f3f3f3fff3f3f3ff...   (重复 0xf3f3f3ff = 浅灰背景)
    stats: samples=10444806 distinct_bytes=256 min=0 max=255 zero_frac=0.001 off_frac=0.079
[dump] wrote 10444800 bytes to /data/local/tmp/frame.raw
```

- `10444800 = 4352 × 2400`（pitch×height），帧尺寸与 crtc 报告一致。
- `stats`：`distinct_bytes=256`、`min=0`、`max=255` → **非全黑、非全白、非常量**；`zero_frac=0.001`（文字/图标黑像素占少数），`off_frac=0.079`。
- 拉回后转 PNG（`probes/raw_to_png.py`，去除 32 字节行 padding；通道内存序按 `probe.frame_layout`，默认 `rgbx`=R,G,B,X）：
  - `frame.png`（1080×2400，118 KB）与 `frame_small.png`。
  - 目视确认为 **TWRP 恢复界面**：标题 "Skyward"，搜索栏 "搜索功能与分区"，"Xiaomi MIX 4 / odin / OS1.0.8.0.UKMCNXM"，菜单 安装/备份/恢复/挂载/解密/清除数据/高级/设置，状态栏时钟 22:27。**确凿的真实恢复界面，非黑/空白/伪装图。**

---

## 2. 探针设计与 ioctl 路径理由

### 2.1 文件

- 源码：`android_debug_mcp/data/probes/drmscreen.c`（自包含，无内核头依赖；所有 struct 按 Linux UAPI `drm.h`/`drm_mode.h` 逐字段复刻）
- 产物：`android_debug_mcp/data/probes/drmscreen64`（静态 arm64 ELF）
- 辅助：`probes/raw_to_png.py`（raw→PNG 转换）、`probes/device_run.txt`（真机输出存档）、`probes/frame.raw|frame.png|frame_small.png`（真机帧证据）

### 2.2 为什么「枚举 → GETFB → PRIME → mmap」是唯一标准路径

DRM/KMS **没有**「读回 scanout 帧」的专有 ioctl（`screencap` 是 SurfaceFlinger 层；recovery 无 SurfaceFlinger）。标准 DRM 暴露给用户的只有「对象元数据 + GEM 对象」：

1. 找到当前扫描出的 fb：`GETCRTC`（crtc→fb_id）或 `GETPLANE`（plane→fb_id）。这是唯一能定位「正在显示的那块 buffer」的途径。
2. 拿 fb 的 GEM 对象与布局：`GETFB`（legacy，`DRM_IOCTL_MODE_GETFB`）返回 `width/height/pitch/bpp/depth/handle`。`GETFB2`（`DRM_IOCTL_MODE_GETFB2`，0xCE）是本意的首选，但**在本设备返回 `EINVAL`**（§4.1），故实现必须以 legacy `GETFB` 为准。
3. 把 GEM handle 变成可 `mmap` 的 fd：`PRIME_HANDLE_TO_FD`（`DRM_IOCTL_PRIME_HANDLE_TO_FD`，0x2D）。`DRM_CAP_PRIME=0x3` 已确认支持导出。
4. `mmap(fd, PROT_READ)`：把 dma-buf 映射进进程地址空间，直接读像素。**这是「读回」的实质步骤**；是否可行取决于该 buffer 是否 CPU-mappable（本机是，见 §4）。

> 为什么 `mmap` 而不是 `read()`：`/dev/dri/card0` 的 `read()` **阻塞**（实测 rc=124），DRM 设备节点没有像素流语义；唯一读像素途径是 mmap 一个代表该 buffer 的 dma-buf fd。

### 2.3 探针结构

- 自检：`[layout] sizeof fb_cmd2=104 card_res=64 crtc=104 get_plane=32 plane_res=16 connector=80 modeinfo=68 prime=12 dumb=32` —— 与 Linux UAPI 逐字节一致（ioctl 号编码 `sizeof(struct)`，布局错则内核回 `ENOTTY`，实测各 ioctl 均正确命中）。
- 枚举：GETVERSION、GET_CAP、SET_CLIENT_CAP(UNIVERSAL_PLANES)、GETRESOURCES、GETCRTC、GETCONNECTOR、GETPLANERESOURCES、GETPLANE。
- 读回：对每个活动 fb 依次试 `GETFB2` 与 legacy `GETFB`，取到 GEM handle 后 `PRIME_HANDLE_TO_FD` + `mmap`，输出元数据 + hex + 采样统计，`--dumbtest` 可加做 `CREATE_DUMB`/`MAP_DUMB` 对照。
- 诚实性：每一步失败都打印真实 `errno`；**绝不填零、绝不返回空白帧冒充成功**（符合 §2.4 硬约束）。

---

## 3. 编译验证结果（真实输出）

```text
$ clang.exe --target=aarch64-linux-android21 -static -O1 -Wall -Wextra \
    -o src/android_debug_mcp/data/probes/drmscreen64 src/android_debug_mcp/data/probes/drmscreen.c
EXIT=0            # 零错误、零警告

工具链: F:\DevCache\ndk-extract\android-ndk-r29\toolchains\llvm\prebuilt\windows-x86_64\bin\clang.exe
  Android (13989888, based on r563880c) clang version 21.0.0
  Target: x86_64-w64-windows-gnu
```

产物校验（`llvm-readelf`/`llvm-objdump`）：

```text
Class:    ELF64          Data: 2's complement, little endian
Type:     EXEC (Executable file)
Machine:  AArch64
--- dynamic: (空)        --- deps(NEEDED/INTERP): (空)
```

- **静态 arm64 ELF，无动态段、无 NEEDED、无 INTERP** → 可直接在 recovery 运行（无需任何共享库）。
- 大小：2,144,816 B（2.0 MB）。NDK r26+ 已移除 `aarch64-linux-android*-clang` wrapper，用通用 `clang -target` 即可 —— 与本任务要求一致。

---

## 4. 判定

### 4.1 判定结论：**（a）可实现**

- **编译**：通过（§3）。
- **ioctl 路径存在**：`GETCRTC`/`GETPLANE` 枚举成功、legacy `GETFB` 成功、`PRIME_HANDLE_TO_FD` 成功、`mmap` 成功 —— 四步全部在真机跑通。
- **真机读回**：本任务下用户已授权一次性只读探针推送验证，**实机执行并成功读回真实 TWRP 恢复界面像素**（§1.4）。这已超出「待授权推送验证」的最低要求 —— 读回**已确认**，非仅「路径理论可行」。

> 结论修正说明：任务给出的判定 (a) 表述为「真机读回待授权推送验证」，实际我们在授权范围内**完成了**真机读回验证并成功，故判 (a) 且有真机实证，证据强度高于「待验证」。

### 4.2 关键事实与遗留风险（实现时必须处理）

| # | 事实/风险 | 说明与对策 |
|---|---|---|
| R1 | **`GETFB2` 返回 `EINVAL`，必须用 legacy `GETFB`** | `DRM_IOCTL_MODE_GETFB2`(0xCE) 对活动 fb 返回 `errno=22`；legacy `GETFB`(0xAD) 成功。根因推测：fb 在 `fb_list` 中但 `drm_framebuffer_lookup`（`fb_idr`）查不到，或该内核 5.4 对非 master 客户端的 GETFB2 校验更严；**标 unknown**（需内核侧确认）。对策：实现以 `GETFB` 为主，`GETFB2` 仅作旁路探测，遇 `EINVAL` 不视为失败。 |
| R2 | **fb_id 不稳定** | 实测 59→205→59（TWRP 持续重提交）。实现须在每次截图前**重新枚举** crtc/plane 取当前 fb_id，并做有限重试（捕获期间 fb 被销毁则重取）。 |
| R3 | **`GETRESOURCES count_fbs=0`** | 与 R2 同因：`fb_list` 在计数窗口为空。不可据此判定「无 fb」；必须走 `GETCRTC`/`GETPLANE` 定位活动 fb。 |
| R4 | 需 `CAP_SYS_ADMIN` 或 DRM master | 真机 su（uid 0）具备（§1.2）；`probe_*` 工具在 recovery 以 root 运行即可。 |
| R5 | 帧格式 | `bpp=32`/`depth=24`、无 modifier，像素为 32-bit；**通道内存序按 `probe.frame_layout`**（默认 `rgbx`=R,G,B,X，`bgrx`=B,G,R,X 为备选）。legacy GETFB 不报 fourcc，`rgbx` 由**双机目视验证**（<serial_A> MIX4 + <serial_B> 15 Ultra：图标色与真机一致）；旧 BGRX 假设会把蓝/红图标读成橙/蓝（R↔B 对调）。`pitch=4352`（>1080×4=4320，有 32 字节行 padding）。转换时须按 `pitch` 去 padding。`maxWidth` 等比缩放可用。 |
| R6 | 读回时机 | 连续读同一 fb 可能读到「上一帧」或「下一帧」；recovery 界面静态，无碍。若要求严格当前帧，需在读前等待 vblank（超出本探针范围，非必需）。 |

### 4.3 为什么不判「无法实现 (c)」

§12 U8 的「读回 scanout 帧无标准 API」属实（DRM 确实没有专用读回 ioctl），但**标准 API 组合**（GETFB + PRIME + mmap）在本设备上**有效**，且**真机实证**成功。因此「标准 DRM 无读回路径 / 高通 DPU 不支持」的表述**不成立**：DPU 的 scanout buffer 是 CPU-mappable（shmem 路径），只是需要走 legacy GETFB。故判 (a)，不判 (c)。

---

## 5. 替代方案（若某设备读回失败）

按 §2.4 通道优先级，DRM 探针失败时的回落（各方案仅作说明，本任务未逐一真机验证）：

1. **fbdev 回落**：读 `/dev/fb0`（老 recovery）。本机无 `/dev/fb0`，不适用；对仍有 fbdev 的老设备可用。
2. **TWRP GUI 手动截图**：用户在 recovery 内进入 TWRP 的「截图」功能（如支持），经 `/data` 或外置存储取回。本机 TWRP（Skyward/odins 变体）未确认内置截图入口，需人工确认。
3. **system 域 `logs_screenshot`**：标准 `screencap`（SurfaceFlinger 层）。仅 system 域可用；recovery 无 SurfaceFlinger，不适用。
4. **`--dumbtest` 对照**：`CREATE_DUMB`/`MAP_DUMB`/`mmap` 可证明「mmap 机制在该驱动可用」，从而把失败归因于「该 fb 非 CPU-mappable」而非「mmap 整体不可用」。本机读回已成功，故无需此对照；保留为诊断手段。

---

## 6. §2.4 与 §12 U8 修订建议

### 6.1 §2.4 `recovery_screenshot`

- **无需改为「不可实现」**：判定 (a)，且已真机读回成功。
- **建议技术修正（非能力降级）**：把「① DRM 探针 … `ioctl 枚举 plane→crtc→fb 后读回`」补一句明确通道：
  > 实际工作序列为 **`GETCRTC`/`GETPLANE` 定位活动 fb → legacy `GETFB`（`DRM_IOCTL_MODE_GETFB`）取 GEM handle → `PRIME_HANDLE_TO_FD` → `mmap`**；注意 `GETFB2`（`DRM_IOCTL_MODE_GETFB2`）在本设备（msm/DPU，内核 5.4）返回 `EINVAL`，实现应以 legacy `GETFB` 为准，`GETFB2` 仅作旁路探测。
- 另建议补一条**实现注意**：fb_id 会随 TWRP 重提交变化，须每次截图前重新枚举并有限重试；`GETRESOURCES.count_fbs` 可能为 0，不得据此判定无活动 fb。

### 6.2 §12 U8

- 建议把状态由 `unverified（Phase 2）` 更新为：
  > **已在 <serial_A>（MIX4）与 <serial_B>（15 Ultra）双 recovery 真机验证**（legacy GETFB + PRIME + mmap 读回成功，1080×2400 与 1440×3200，内存序 RGBX8888=R,G,B,X）；仍建议保持 `unverified` 语义以便在**其它** recovery 设备复验（不同厂商/内核的 DPU 行为可能不同）。
- 「已知两侧证据」列可补充本报告的 §1.4 数据与 `probes/frame.png` 证据路径。

---

## 7. 产出文件

| 文件 | 说明 |
|---|---|
| `android_debug_mcp/data/probes/drmscreen.c` | 探针源码（自包含、UAPI 复刻、诚实报错） |
| `android_debug_mcp/data/probes/drmscreen64` | 静态 arm64 ELF（NDK r29 编译产物，2.0 MB） |
| `probes/raw_to_png.py` | raw→PNG 转换（去 pitch padding、按 `probe.frame_layout` 重排通道） |
| `probes/color_mix4.png` | MIX4（1080×2400）recovery 截图证据，颜色与真机一致 |
| `probes/color_15ultra.png` | 15 Ultra（1440×3200）recovery 截图证据，颜色与真机一致 |
| `probes/frame.raw` | 真机读回的原始帧（10,444,800 B） |
| `probes/frame.png` / `frame_small.png` | 转换后的恢复界面证据（目视确认为 TWRP UI） |
| `probes/device_run.txt` | 真机运行输出存档 |
| `docs/PHASE2-RECOVERY-SCREENSHOT.md` | 本报告 |

> 真机临时文件 `/data/local/tmp/drmscreen64`、`/data/local/tmp/frame.raw` 已按授权清理（删除确认：`No such file or directory`）；未触碰 `/data` 其它文件、未刷机、未改槽、未安装/卸载/清数据。`src/android_debug_mcp/tools/` 未修改（Phase 1 tools 由另一子智能体负责）。

---

## 8. `skyward_capture` 通道（Phase 2 新增：设备侧内置帧缓冲截图）

**结论**：Skyward 系 recovery 的帧缓冲截图**不是独立二进制**，而是 `/system/bin/recovery`
（`skyward 0.6.1`）**本体的子命令 `capture`**——一条更省事的第二读回路径（无需自研探针推送）。

### 8.1 关键事实（真机验证，`probes/skyward_capture_findings.md`）

| 项 | 结果 |
|---|---|
| 二进制 | `/system/bin/recovery`（11369160 B，`skyward 0.6.1`，常驻 PID，PPID 1） |
| 子命令签名 | `recovery capture [--count N] [--interval MS] [--card PATH] <OUT>`（`<OUT>` 位置参数，MIX4 `skyward 0.6.1` 实测）；另一 Skyward 构建报告输出目录作 `--out <DIR>` 标志（**未真机验证**），由 `recovery.capture.output_style`（`positional|flag`）决定 |
| 参数含义 | `<OUT>`=输出**目录**；`--count` 默认 1；`--interval` 默认 100ms；`--card` 默认 `/dev/dri/card0` |
| 后端 | **DRM/KMS**（`/dev/dri/card0`、`renderD128`）；**fbdev 不存在**（无 `/dev/fb0`、无 `/sys/class/graphics/*`） |
| 输出格式 | **raw RGBA**，文件名 `cap-000.rgba` 起递增；**无 PNG/JPEG 封装、无文件头、无行 padding** |
| 尺寸 | **1080×2400**，10368000 B/帧（=1080×2400×4，精确吻合） |
| 检测 | **先 `ln -sf` 确保 `/tmp` 软链**、再运行 `<link_name> <subcommand> --help`：`exit_code==0` 且 stdout 含帧前缀（`cap-`）→ 可用；子命令不存在时退出码非 0（真机为 2）。**纯行为探测，不硬编码设备型号/名称** |
| 调用方式（argv[0] 加固） | Skyward 某些构建的 `main.rs` 在 clap 之前按 argv[0] 分派：进程名基名命中 `{recovery, 7za, avbctl, resetprop, unzip, zstd}` 即绕过 clap——`recovery` 直接进服务分支（跑 UI、设面板模式→atomic commit，**弄黑 recovery 界面且 clap 不执行**），其余 5 个（安装脚本用的辅助工具名）进安装脚本分支。故检测/执行一律经 `/tmp` 软链调（`recovery.capture.link_name`，默认 `/tmp/.adm_skyward`，**基名必须不落该集合**；命中 → `INVALID_ARG`），`ln -sf` 幂等重建 |
| 落盘目录 | recovery 态 `/sdcard` 未挂载、不可写；**必须 `/tmp`**（tmpfs） |
| stdout | `/tmp/sky_cap_test/cap-000.rgba 1080x2400 in 48 ms`（自报落盘文件名与尺寸） |
| 像素序 | 内存序 R,G,B,A（A=FF），与 `probe.frame_layout=rgbx` 一致（丢弃第 4 字节=alpha 得正确 RGB） |

### 8.2 实现要点

- 通道由 `recovery.capture.mode` 配置驱动（`auto|skyward_capture|drm_probe`）；`auto` 探测可用则走
  skyward、不可用回退 DRM 探针（`drm_probe`，保留 §1–§7 的自研探针作**回退**）。
- **argv[0] 加固**：检测/执行一律经 `recovery.capture.link_name`（`/tmp/.adm_skyward`）软链调
  `binary`（`ln -sf` 幂等重建，无则创建/有则覆盖；清理只删输出目录、**不删软链**），使进程名基名
  不落拦截集合 `{recovery, 7za, avbctl, resetprop, unzip, zstd}`（规避按 argv[0] 分派的服务/安装
  脚本分支、弄黑界面）。`_skyward_ensure_link(ctx, serial, binary, link_name)` 共用（检测/执行同一
  入口）；软链基名命中该集合 → `INVALID_ARG`（配置错，不静默分派）。真机验证：直接调
  `/system/bin/recovery` 与软链 `.adm_skyward capture --count 1 /tmp/v_link` 均正常（exit 0、同字节数），
  软链在**所有**构建下都安全。
- **capture argv 形态**：按 `recovery.capture.output_style`（`positional|flag`，默认 `positional`）二选一：
  `positional` 为 `<link> capture --count 1 <DIR>`（`<OUT>` 位置参数，MIX4 0.6.1 实测）；`flag` 为
  `<link> capture --out <DIR> --count 1`（另一 Skyward 构建报告；**未真机验证**）。解析/返回逻辑不变，
  尺寸与文件名仍从 stdout 正则解析，绝不硬编码；`output_style` 非法 → `INVALID_ARG`。
- 每次用**唯一输出目录**（`remote_dir + "_" + uuid4 前 8 位`），避免与旧帧冲突/覆盖；帧尺寸
  **从 capture 自报的 stdout 解析**（`<OUT>/cap-000.rgba 1080x2400 in <ms> ms`），**绝不硬编码**；
  解析不到 → `UNSUPPORTED`（不编造尺寸）。
- `raw_to_png(raw, w, h, pitch=w*4, bpp=32, frame_layout=probe.frame_layout)`：无行 padding，
  逐行去 padding（此处 pitch==w*4，无补齐）。与探针通道共用同一 `probe.frame_layout`。
- 落 `/tmp` 后 `adb pull` 回本地转 PNG，再 `rm -r` 尽力清理设备侧输出目录（失败仅记录
  `remoteCleanupOk=false`，不影响已拉回结果）。
