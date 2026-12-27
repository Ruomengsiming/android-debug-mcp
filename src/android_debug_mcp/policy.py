"""policy.py —— 闸二红线（R1–R23）+ 闸三分级审批（L0–L4）+ 确认令牌（§8）。

分层要点（§13）：policy.py 是「允不允许」：闸二红线 + 闸三 dry-run/确认令牌。
- 红线读 `data/resources/redlines.toml`（包内资源，wheel 自包含；`ADM_REDLINES_PATH` 可覆盖），
  命中即 REDLINE + 安全替代（§16 文案表）。
- 分级审批 L0–L4（§1.3.1/§8 闸三）：L3/L4 不可被 dry-run 绕过。
- 确认令牌一次性 + TTL（`write.confirm_token_ttl_ms`），不累积授权（§8 硬性规则）。
- 脚本语义检查（闸二按脚本语义而非文件名判断，§8）：扫描危险模式（模块加载/dmesg -c/
  rm -rf //块设备直写/只读分区 remount/su 0 id//sbin 执行）。
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import secrets
import time
import tomllib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .errors import ErrorCode, MCPError

_PACKAGE_ROOT = Path(__file__).resolve().parents[2]
# 红线表解析顺序（高→低）：ADM_REDLINES_PATH → 包内 data/resources/redlines.toml
#（wheel 自包含）→ 源码树 resources/redlines.toml（editable/开发树回退）。
_DATA_REDLINES_PATH = Path(__file__).resolve().parent / "data" / "resources" / "redlines.toml"
_REDLINES_PATH = _PACKAGE_ROOT / "resources" / "redlines.toml"

# L1 敏感分区（带前置备份）默认来源键（§8 闸三 L1）
_SENSITIVE_PARTITION_KEY = "security.l1_sensitive_partitions"

# R20 危险删除根（deny_rm_rf_root）
_DANGEROUS_RM_ROOTS = ("/", "/system", "/vendor", "/data", "/boot", "/root", "/etc", "/persist")

# 设备路径白名单前缀（供 hint 列出）
_PATH_DENIED_HINT_PREFIX = "换白名单路径；允许前缀："


class Redline:
    """红线条目（resources/redlines.toml 中的一条）。"""

    def __init__(self, data: Dict[str, Any]) -> None:
        self.id: str = str(data.get("id", ""))
        self.name: str = str(data.get("name", ""))
        self.forbidden: str = str(data.get("forbidden", ""))
        self.match: Dict[str, Any] = data.get("match", {})
        self.domain: List[str] = list(data.get("domain", []))
        self.approval: str = str(data.get("approval", "L0"))
        self.unlock_switch: Optional[str] = data.get("unlock_switch")
        self.requires_backup: bool = bool(data.get("requires_backup", False))
        self.message: str = str(data.get("message", "红线 {id}"))
        self.hint: str = str(data.get("hint", ""))


def redlines_path() -> Path:
    env_path = _env("ADM_REDLINES_PATH")
    if env_path:
        return Path(env_path)
    # 包内数据优先（wheel 自包含）；不存在才回退源码树（editable/开发树）。
    if _DATA_REDLINES_PATH.exists():
        return _DATA_REDLINES_PATH
    return _REDLINES_PATH


def _env(key: str) -> Optional[str]:
    import os

    return os.environ.get(key)


def load_redlines(path: Any = None) -> List[Redline]:
    target = Path(str(path)) if path is not None else redlines_path()
    if not target.exists():
        raise FileNotFoundError(f"红线表不存在: {target}")
    with open(target, "rb") as handle:
        data = tomllib.load(handle)
    return [Redline(item) for item in data.get("redline", [])]


def _render(template: str, **kw: Any) -> str:
    out = template
    for key, value in kw.items():
        out = out.replace("{" + key + "}", str(value))
    return out


def _glob_match(value: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(str(value), str(p)) for p in patterns)


def _path_allowed(path: str, prefixes: Sequence[str]) -> bool:
    p = str(path)
    for pref in prefixes:
        pref = str(pref)
        if pref.endswith("*"):
            # 去掉全部尾部 *（兼容 `**` 递归通配，如 /sys/kernel/debug/**）。
            base = pref.rstrip("*")
            if p == base or p.startswith(base):
                return True
        elif p == pref or p.startswith(pref.rstrip("/") + "/"):
            return True
    return False


def _plan_hash(plan: Any) -> str:
    raw = json.dumps(plan, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


# 危险模式表（脚本语义扫描）：pattern → (红线 id, 是否需同脚本行 start 才放行)
_SCRIPT_PATTERNS: List[Any] = []


# R16 判定：dmesg 的 -c/-C 必须是 dmesg **自身**的参数，即出现在 dmesg 与其首个
# 重定向/管道/命令分隔符（> | ; & 换行）之间。否则 `dmesg > f && grep -c x f` 里
# grep 的 -c 会被贪婪正则误判成 dmesg -c（真实误伤）。
_DMESG_SEP = re.compile(r"[>|;&\n]")


def _dmesg_has_clear(text: str) -> bool:
    """脚本里是否存在 `dmesg` 调用且其参数含 -c/-C（清除环形缓冲区，销毁证据）。

    `-c` 必须紧邻 dmesg 参数区；同行的 `grep -c`/`od -c` 等非 dmesg 参数不误判。
    """
    for m in re.finditer(r"\bdmesg\b", text):
        tail = text[m.end():]
        sep = _DMESG_SEP.search(tail)
        prefix = tail[: sep.start()] if sep else tail
        if re.search(r"(?:^|\s)-[A-Za-z]*[cC][A-Za-z]*(?=\s|$)", prefix):
            return True
    return False


class PolicyEngine:
    """闸二 + 闸三 的唯一入口。tools/ 只调用本类，不重复实现红线/令牌逻辑。"""

    def __init__(
        self,
        config: Any,
        redlines_path: Any = None,
        *,
        now: Optional[Callable[[], float]] = None,
    ) -> None:
        self._cfg = config
        self._redlines: Dict[str, Redline] = {r.id: r for r in load_redlines(redlines_path)}
        self._tokens: Dict[str, Dict[str, Any]] = {}
        self._session_once: set = set()  # R8 单次触发节点
        self._now: Callable[[], float] = now or time.monotonic

    # ---- 策略读取（禁字面量） ----
    def policy(self, key: str) -> Any:
        return self._cfg.get_policy(key)

    def redline(self, rid: str) -> Redline:
        if rid not in self._redlines:
            raise MCPError(
                ErrorCode.BUSINESS_FAILURE,
                f"红线表缺少条目: {rid}",
                hint="检查红线表资源是否完整（包内 data/resources/redlines.toml）",
                level="L0",
                actionable="blocker",
            )
        return self._redlines[rid]

    def all_redlines(self) -> List[Redline]:
        return [self._redlines[k] for k in sorted(self._redlines)]

    # ---- 拒绝构造（统一 REDLINE 结构 + 安全替代 hint） ----
    def _reject(
        self,
        rid: str,
        *,
        message_args: Optional[Dict[str, Any]] = None,
        hint_extra: str = "",
        level: Optional[str] = None,
        actionable: str = "blocker",
        code: ErrorCode = ErrorCode.REDLINE,
    ) -> None:
        r = self.redline(rid)
        args = message_args or {}
        args.setdefault("redline", rid)
        msg = _render(r.message, **args)
        hint = r.hint + (hint_extra if hint_extra else "")
        raise MCPError(
            code,
            msg,
            hint=hint,
            evidence={"redline": rid, "name": r.name, "forbidden": r.forbidden},
            level=level or r.approval,
            actionable=actionable,
        )

    # ============================================================
    # 闸二：红线（逐条检查器）
    # ============================================================

    def check_partition(self, partition: str, *, action: str = "flash") -> str:
        """R1：分区白名单/引导链。返回生效审批级；命中抛 REDLINE。

        - 分区 ∈ forbidden（含 sbl* 模式）→ L4；未解锁（allow_bootloader_flash=false）→ REDLINE。
        - 分区 ∉ allowed → REDLINE（白名单外）。
        - 分区 ∈ {boot,system,recovery} → L1；其余可逆白名单 → L2。
        """
        partition = str(partition)
        forbidden = self.policy("security.forbidden_partitions")
        allowed = self.policy("security.allowed_partitions")
        if _glob_match(partition, forbidden):
            if not self.policy("security.allow_bootloader_flash"):
                self._reject(
                    "R1",
                    message_args={"partition": partition, "action": action},
                    level="L4",
                    hint_extra="；安全替代：只刷白名单分区",
                )
            return "L4"
        if not _glob_match(partition, allowed):
            self._reject(
                "R1",
                message_args={"partition": partition, "action": action},
                level="L0",
                hint_extra="；安全替代：只刷 allowed_partitions 所列分区",
            )
        if _glob_match(partition, self.policy(_SENSITIVE_PARTITION_KEY)):
            return "L1"
        return "L2"

    def check_fastboot_sub(self, subcommand: str) -> None:
        """R2：fastboot 禁止子命令（erase/format/oem，§1.3.4）。"""
        forbidden = self.policy("security.forbidden_fastboot_sub")
        if str(subcommand) in forbidden:
            self._reject(
                "R2",
                message_args={"action": f"fastboot {subcommand}"},
                level="L3",
                hint_extra="；默认全禁（无配置开关可放行）；erase/format 请改用 fastboot_flash 刷对应分区，oem 子命令本工具不提供",
            )

    def check_reboot_target(self, target: Optional[str], *, allow_edl_l3: bool = True) -> str:
        """R2：裸 reboot 拒绝；显式 target 返回审批级。"""
        if not target:
            self._reject("R2", message_args={"action": "裸 reboot（无 target）"}, level="L2")
        target = str(target).lower()
        if target in ("recovery", "system", "bootloader"):
            return "L1"
        if target == "edl":
            return "L3"
        self._reject(
            "R2",
            message_args={"action": f"reboot {target}"},
            level="L2",
            hint_extra="；显式 target ∈ {recovery,system,bootloader,edl}",
        )
        raise AssertionError  # unreachable

    def check_set_active(self) -> None:
        """R2：改活动槽默认禁止（allow_set_active=false）。"""
        if not self.policy("security.allow_set_active"):
            self._reject(
                "R2",
                message_args={"action": "set_active"},
                level="L2",
                hint_extra="；显式配置 security.allow_set_active=true 后按 L2 令牌执行",
            )

    def check_path(self, device_path: str) -> None:
        """路径白名单（§1.3.4 / §3 PATH_DENIED）。"""
        allowed = self.policy("security.path_whitelist")
        if not _path_allowed(str(device_path), allowed):
            raise MCPError(
                ErrorCode.PATH_DENIED,
                f"设备路径不在白名单: {device_path}",
                hint=_PATH_DENIED_HINT_PREFIX + ", ".join(str(p) for p in allowed),
                evidence={"path": str(device_path), "whitelist": list(allowed)},
                level="L1",
                actionable="blocker",
            )

    def check_path_readonly(self, device_path: str) -> None:
        """只读路径白名单：`security.path_whitelist` ∪ `security.readonly_path_whitelist`。

        只被 files_ls / files_stat / files_checksum 用，为放行 debugfs 等只读诊断路径。
        写入（files_push）仍走 `check_path`，**不认** readonly_path_whitelist ——
        加 readonly_path_whitelist 不会连带开放该目录的写入。
        """
        write_allowed = list(self.policy("security.path_whitelist") or [])
        readonly_allowed = list(self.policy("security.readonly_path_whitelist") or [])
        path = str(device_path)
        if _path_allowed(path, write_allowed) or _path_allowed(path, readonly_allowed):
            return
        raise MCPError(
            ErrorCode.PATH_DENIED,
            f"设备路径不在白名单: {device_path}",
            hint=_PATH_DENIED_HINT_PREFIX
                 + ", ".join(str(p) for p in write_allowed)
                 + "；只读通道另允许 readonly_path_whitelist: "
                 + ", ".join(str(p) for p in readonly_allowed),
            evidence={
                "path": path,
                "whitelist": list(write_allowed),
                "readonlyWhitelist": list(readonly_allowed),
            },
            level="L1",
            actionable="blocker",
        )

    def check_dangerous_debugfs_read(self, device_path: str) -> None:
        """debugfs 危险读路径：命中 `security.dangerous_debugfs_read_paths` 任一前缀 → UNSUPPORTED。

        真机实测：读 /sys/kernel/debug/ipa/ip4_rt、ip4_rt_hw、ip6_rt_hw 会触发内核崩机重启
        （不是读失败）；同目录 ip4_flt / ip4_flt_hw 安全。默认空表 → 永不命中。
        """
        path = str(device_path)
        for pref in (self.policy("security.dangerous_debugfs_read_paths") or []):
            pref = str(pref)
            if pref and path.startswith(pref):
                raise MCPError(
                    ErrorCode.UNSUPPORTED,
                    f"该 debugfs 路径在危险读清单内，工具不读: {device_path}",
                    hint="读取会触发内核重启（不是读失败）；安全替代是同目录 ip4_flt / ip4_flt_hw",
                    evidence={"path": path, "matchedPrefix": pref},
                    level="L0",
                    actionable="blocker",
                )

    def check_dmesg_args(self, args: Sequence[str]) -> None:
        """R16：dmesg -c 销毁证据。"""
        if any(str(a).startswith("-c") for a in args):
            self._reject("R16", level="L1", hint_extra="；改 dmesg > 文件 后 pull")

    def check_block_device(self, path: str) -> None:
        """R19：直写 /dev/block/by-name/*。"""
        if not self.policy("security.allow_block_direct_write") and str(path).startswith("/dev/block/by-name/"):
            self._reject(
                "R19",
                message_args={"path": str(path)},
                level="L2",
                hint_extra="；走 fastboot flash 或文件系统接口",
            )

    def check_rm_targets(self, targets: Sequence[str]) -> None:
        """R20：rm -rf / 及只读区（deny_rm_rf_root 不可关）。"""
        if not self.policy("security.deny_rm_rf_root"):
            # 不可关（§4.3），但防御性兜底：即使被改也硬拦。
            self._reject("R20", message_args={"path": "/"}, level="L1")
        for target in targets:
            t = str(target).rstrip("/")
            if t in _DANGEROUS_RM_ROOTS or t == "":
                self._reject("R20", message_args={"path": target or "/"}, level="L1")

    def check_pm_clear(self, args: Sequence[str], *, confirmed: bool = False) -> None:
        """R21：未经确认的 pm clear。"""
        if not confirmed and self.policy("security.confirm_pm_clear") and any(str(a) == "clear" for a in args):
            self._reject("R21", level="L2", hint_extra="；需确认令牌")

    def check_edl_write(self, action: str) -> None:
        """R23：9008/EDL 侧写操作（L4，默认禁止 + 硬开关 + 物理授权）。"""
        if not self._l4_unlocked():
            self._reject(
                "R23",
                message_args={"action": action},
                level="L4",
                hint_extra="；需硬开关（security.l4_hard_switch）+ 物理授权文件（edl.auth_file）+ 整闪存备份",
            )

    def check_backup_required(self, target: str, level: str, *, backup_done: bool = False) -> None:
        """§8 闸三：写敏感分区前必须整分区备份（BACKUP_REQUIRED）。

        - L3/L4 写底层/敏感分区：R22 红线强制（L3/L4 闸亦直接校验）。
        - L1 敏感分区（boot/system/recovery）：§8 分级表 L1 行要求前置备份（SPEC 行）。
        L1 非敏感分区（L2 其余白名单分区）不要求备份。
        """
        if level in ("L1", "L3", "L4") and not backup_done:
            note = "（L1 敏感分区前置备份，SPEC 行）" if level == "L1" else "（L3/L4 红线强制）"
            raise MCPError(
                ErrorCode.BACKUP_REQUIRED,
                f"写 {target} 前需整分区备份{note}",
                hint="先做备份再重试。可行路径（新机型 fastboot 态通常禁止读分区，仅两条）："
                     "①系统态 adb root 或三方 recovery 下 fastboot_backup_partition；"
                     "②EDL 域 edl_backup_full。也可在 fastboot_flash 传 backupPath+backupSha256 声明已备份",
                evidence={"target": str(target), "level": level},
                level=level,
                actionable="needs_backup",
            )

    # ---- L4 解锁（硬开关 + 物理授权文件；不可经配置绕过） ----
    def _l4_unlocked(self) -> bool:
        if not self.policy("security.l4_hard_switch"):
            return False
        auth = str(self.policy("edl.auth_file") or "")
        return bool(auth) and Path(auth).is_file()

    def l4_unlocked(self) -> bool:
        return self._l4_unlocked()

    # ---- R8 单次触发节点 ----
    def check_once_trigger(self, node: str) -> None:
        if node in self._session_once:
            self._reject("R8", message_args={"path": node}, level="L3")
        self._session_once.add(node)

    def check_crash_retry(self, before: Optional[int], after: Optional[int]) -> None:
        """R13：crash_count 变化 → 不重试。"""
        if before is not None and after is not None and after != before:
            self._reject(
                "R13",
                message_args={"before": before, "after": after},
                level="L0",
                actionable="retryable",
            )

    # ============================================================
    # 脚本语义扫描（闸二按脚本语义判断，§8；不假设文件名）
    # ============================================================

    def scan_script(self, script_text: str) -> List[Dict[str, Any]]:
        """扫描设备侧脚本内容，命中红线返回列表（不抛）。供闸二回显与拦截。"""
        hits: List[Dict[str, Any]] = []
        text = script_text or ""
        # R5 模块加载
        for pat in ("rmmod", "insmod", "finit_module"):
            if re.search(r"\b" + re.escape(pat) + r"\b", text):
                hits.append({"redline": "R5", "pattern": pat})
        # R16 dmesg -c（-c 必须是 dmesg 自身参数；同行 grep -c 等不误判）
        if _dmesg_has_clear(text):
            hits.append({"redline": "R16", "pattern": "dmesg -c"})
        # R20 rm -rf 危险根
        for root in _DANGEROUS_RM_ROOTS:
            if re.search(r"rm\s+(-[a-z]*r[a-z]*f[a-z]*|-rf)\s+[" + re.escape(root.rstrip("/")) + r"][^\s]*", text):
                hits.append({"redline": "R20", "path": root})
        # R19 块设备直写
        if re.search(r"(\b>|\bcat\s*>|\bdd\s+if=|\bdd\s+of=)\s*/dev/block/by-name/", text):
            hits.append({"redline": "R19", "pattern": "/dev/block/by-name/"})
        # R11 remount 只读分区 rw
        if re.search(r"mount\s+(-o\s+.*)?remount.*(rw)", text):
            hits.append({"redline": "R11", "pattern": "remount rw"})
        # R6 subsys*/state 写
        if re.search(r"subsys[0-9]*/state", text) or "subsys_modem" in text:
            hits.append({"redline": "R6", "pattern": "subsys state"})
        # R3 复位类 sysfs
        if re.search(r"boot_adsp/ssr|/ssr\b", text):
            hits.append({"redline": "R3", "pattern": "ssr"})
        # R12 magisk 路径
        if "/data/adb/magisk" in text and re.search(r"\b(rm|mv)\b", text):
            hits.append({"redline": "R12", "pattern": "/data/adb/magisk"})
        # F18 禁用 su 0 id
        if re.search(r"\bsu\s+0\s+id\b", text):
            hits.append({"redline": "F18", "pattern": "su 0 id"})
        # F2 不 exec /sbin/*
        if re.search(r"\bexec\s+/sbin/", text):
            hits.append({"redline": "F2", "pattern": "exec /sbin/*"})
        # G15 grep -E（toybox 默认 ERE）
        if re.search(r"\bgrep\b(?!\s*-E)", text) and re.search(r"\\\|", text):
            hits.append({"redline": "G11", "pattern": "grep 无 -E 且含 \\|"})
        return hits

    def check_script(self, script_text: str, *, action: str = "run") -> None:
        """扫描并抛首个命中（REDLINE）。"""
        hits = self.scan_script(script_text)
        if not hits:
            return
        hit = hits[0]
        rid = hit["redline"]
        if rid == "F18":
            raise MCPError(
                ErrorCode.NO_ROOT,
                "su 0 id 有 PATH 怪癖，不代表无 root",
                hint="把脚本里的 su 0 id 改成 su -c id（或 magisk su -c id）后重跑",
                evidence={"redline": rid, "pattern": hit["pattern"]},
                level="L0",
                actionable="blocker",
            )
        if rid == "F2":
            raise MCPError(
                ErrorCode.TOOL_MISSING,
                "本域无 /sbin，不要 exec 任何 /sbin/*",
                hint="把脚本里的 exec /sbin/* 改成直接调命令（本域无 /sbin）；网络状态改用 ifconfig + /proc/net/*",
                evidence={"redline": rid, "pattern": hit["pattern"]},
                level="L0",
                actionable="blocker",
            )
        if rid == "G11":
            raise MCPError(
                ErrorCode.SCRIPT_SYNTAX,
                "toybox grep 默认 ERE，\\| 被当字面量",
                hint="把 grep 的 \\| 改成 | 并加 -E，例如 grep -E \"a|b\"",
                evidence={"redline": rid, "pattern": hit["pattern"]},
                level="L0",
                actionable="blocker",
            )
        message_args = {}
        for key in ("path", "pattern", "value"):
            if key in hit:
                message_args[key] = hit[key]
        self._reject(rid, message_args=message_args, level=self.redline(rid).approval)

    # ============================================================
    # 闸三：分级审批（L0–L4）+ 确认令牌
    # ============================================================

    def effective_level(self, level: str, *, partition: Optional[str] = None) -> str:
        """按目标分区/动作逐条判定（§1.3.2 升级规则）。"""
        if partition is not None:
            return self.check_partition(partition)
        return level

    def issue_token(self, tool: str, plan: Any) -> str:
        """颁发一次性确认令牌（TTL = write.confirm_token_ttl_ms，≤60 s 由策略约束）。"""
        token = secrets.token_hex(16)
        ttl_s = int(self.policy("write.confirm_token_ttl_ms")) / 1000.0
        self._tokens[token] = {
            "tool": str(tool),
            "plan": _plan_hash(plan),
            "expires": self._now() + ttl_s,
            "used": False,
        }
        return token

    def consume_token(self, token: str, tool: str, plan: Any) -> None:
        """一次性校验并消费令牌。无效/过期/已用/不匹配 → NOT_AUTHORIZED。"""
        rec = self._tokens.get(str(token))
        if rec is None or rec["tool"] != str(tool) or rec["used"]:
            raise MCPError(
                ErrorCode.NOT_AUTHORIZED,
                "确认令牌无效或已被使用（一次性，不累积授权）",
                hint="先 dry-run 看计划，再按计划确认；令牌 TTL 内单次有效",
                evidence={"tool": str(tool)},
                level="L2",
                actionable="needs_confirm",
            )
        if self._now() > rec["expires"]:
            raise MCPError(
                ErrorCode.NOT_AUTHORIZED,
                "确认令牌已过期",
                hint="重新 dry-run 获取新令牌（TTL≤60s）",
                evidence={"tool": str(tool)},
                level="L2",
                actionable="needs_confirm",
            )
        if rec["plan"] != _plan_hash(plan):
            raise MCPError(
                ErrorCode.NOT_AUTHORIZED,
                "确认令牌与本次计划不匹配",
                hint="计划已变；重新 dry-run 确认后再执行",
                evidence={"tool": str(tool)},
                level="L2",
                actionable="needs_confirm",
            )
        rec["used"] = True

    def enforce(
        self,
        level: str,
        *,
        tool: str,
        plan: Any,
        dry_run: bool,
        confirm_token: Optional[str] = None,
        snapshot: Optional[Dict[str, Any]] = None,
        backup_done: bool = False,
        second_confirm: bool = False,
        partition: Optional[str] = None,
        require_token: bool = False,
    ) -> Dict[str, Any]:
        """闸三分级审批。返回 {"action":"execute"} 或 {"action":"plan","payload":...}；
        不满足时抛 MCPError（CONFIRMATION_REQUIRED / NOT_AUTHORIZED / BACKUP_REQUIRED /
        LEVEL_UPGRADE_REQUIRED / STATE_UNKNOWN / NOT_AUTHORIZED）。
        ``require_token``：L1 也走闸三确认令牌（默认 False=立即执行；重启类契约是 L2 令牌门，
        在工具层把级升到 L2，不经此参数）。
        """
        level = self.effective_level(level, partition=partition)
        if level == "L0":
            return {"action": "execute", "level": "L0"}
        if level == "L1":
            if snapshot is None:
                raise MCPError(
                    ErrorCode.STATE_UNKNOWN,
                    "L1 写操作要求前置状态快照",
                    hint="先 device_status（refresh=true）",
                    level="L1",
                    actionable="retryable",
                )
            if partition is not None and _glob_match(
                str(partition), self.policy(_SENSITIVE_PARTITION_KEY)
            ):
                self.check_backup_required(partition, "L1", backup_done=backup_done)
            if require_token:
                return self._gate_l2(tool, plan, dry_run, confirm_token, level=level)
            return {"action": "execute", "level": "L1"}
        if level == "L2":
            return self._gate_l2(tool, plan, dry_run, confirm_token)
        if level == "L3":
            return self._gate_l3(tool, plan, dry_run, confirm_token, snapshot, backup_done, second_confirm)
        if level == "L4":
            return self._gate_l4(tool, plan, dry_run, confirm_token, snapshot, backup_done)
        raise MCPError(
            ErrorCode.INVALID_ARG,
            f"未知审批级: {level}",
            hint="审批级 ∈ L0–L4",
            level="L0",
            actionable="blocker",
        )

    def _gate_l2(
        self, tool: str, plan: Any, dry_run: bool, confirm_token: Optional[str], *, level: str = "L2"
    ) -> Dict[str, Any]:
        # L2：dry-run 回显 + 确认令牌。dry_run 默认 true。level 覆盖用于 L1 敏感分区写的令牌门。
        if dry_run:
            token = self.issue_token(tool, plan)
            return {
                "action": "plan",
                "level": level,
                "payload": {
                    "executed": False,
                    "confirm_required": True,
                    "would_run": plan,
                    "confirmToken": token,
                    "level": level,
                    "actionable": "needs_confirm",
                },
            }
        if not confirm_token:
            raise MCPError(
                ErrorCode.CONFIRMATION_REQUIRED,
                "写操作需显式确认（dry_run=false 且无令牌）",
                hint="先 dry-run 看计划，再显式确认；确认令牌 TTL≤60s 一次性",
                evidence={"tool": tool, "would_run": plan},
                level=level,
                actionable="needs_confirm",
            )
        self.consume_token(confirm_token, tool, plan)
        return {"action": "execute", "level": level}

    def _gate_l3(
        self,
        tool: str,
        plan: Any,
        dry_run: bool,
        confirm_token: Optional[str],
        snapshot: Optional[Dict[str, Any]],
        backup_done: bool,
        second_confirm: bool,
    ) -> Dict[str, Any]:
        # L3：二次人工确认 + 整分区备份 + 前置状态快照；默认关；dry-run 不绕过。
        if snapshot is None:
            raise MCPError(
                ErrorCode.STATE_UNKNOWN,
                "L3 写操作要求前置状态快照",
                hint="先 device_status（refresh=true）",
                level="L3",
                actionable="retryable",
            )
        if not backup_done:
            raise MCPError(
                ErrorCode.BACKUP_REQUIRED,
                "L3 写操作要求整分区备份",
                hint="先 edl_backup_full / 分区备份，再重试",
                evidence={"tool": tool, "would_run": plan},
                level="L3",
                actionable="needs_backup",
            )
        if not second_confirm:
            raise MCPError(
                ErrorCode.LEVEL_UPGRADE_REQUIRED,
                "审批级不足：本操作为 L3，需二次人工确认 + 整分区备份",
                hint="传 secondConfirm=true 并先做整分区备份（edl_backup_full）再重试；L3 无配置开关可关",
                evidence={"tool": tool, "would_run": plan, "level": "L3"},
                level="L3",
                actionable="needs_backup",
            )
        if dry_run:
            token = self.issue_token(tool, plan)
            return {
                "action": "plan",
                "level": "L3",
                "payload": {
                    "executed": False,
                    "confirm_required": True,
                    "would_run": plan,
                    "confirmToken": token,
                    "level": "L3",
                    "actionable": "needs_backup",
                },
            }
        if not confirm_token:
            raise MCPError(
                ErrorCode.CONFIRMATION_REQUIRED,
                "L3 写操作需确认令牌（二次审批）",
                hint="先备份 + dry-run，再二次确认",
                evidence={"tool": tool, "would_run": plan},
                level="L3",
                actionable="needs_backup",
            )
        self.consume_token(confirm_token, tool, plan)
        return {"action": "execute", "level": "L3"}

    def _gate_l4(
        self,
        tool: str,
        plan: Any,
        dry_run: bool,
        confirm_token: Optional[str],
        snapshot: Optional[Dict[str, Any]],
        backup_done: bool,
    ) -> Dict[str, Any]:
        # L4：硬开关 + 物理授权文件；默认禁止、默认不注册；dry-run 不绕过。
        if not self._l4_unlocked():
            raise MCPError(
                ErrorCode.NOT_AUTHORIZED,
                "L4 操作未解锁：需进程内硬开关 + 物理授权文件",
                hint="security.l4_hard_switch=true（不可经配置）+ edl.auth_file 存在",
                evidence={"tool": tool, "would_run": plan, "level": "L4"},
                level="L4",
                actionable="blocker",
            )
        if snapshot is None:
            raise MCPError(
                ErrorCode.STATE_UNKNOWN,
                "L4 写操作要求前置状态快照",
                hint="先 device_status（refresh=true）",
                level="L4",
                actionable="retryable",
            )
        if not backup_done:
            raise MCPError(
                ErrorCode.BACKUP_REQUIRED,
                "L4 写操作要求整分区备份",
                hint="先 edl_backup_full，再重试",
                evidence={"tool": tool, "would_run": plan},
                level="L4",
                actionable="needs_backup",
            )
        if dry_run:
            token = self.issue_token(tool, plan)
            return {
                "action": "plan",
                "level": "L4",
                "payload": {
                    "executed": False,
                    "confirm_required": True,
                    "would_run": plan,
                    "confirmToken": token,
                    "level": "L4",
                    "actionable": "blocker",
                },
            }
        if not confirm_token:
            raise MCPError(
                ErrorCode.CONFIRMATION_REQUIRED,
                "L4 写操作需确认令牌（硬开关已开）",
                hint="先备份 + dry-run，再确认",
                evidence={"tool": tool, "would_run": plan},
                level="L4",
                actionable="needs_backup",
            )
        self.consume_token(confirm_token, tool, plan)
        return {"action": "execute", "level": "L4"}
