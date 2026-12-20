"""策略配置（§4）：读包内 `data/defaults.toml`，提供 get_policy / set_policy。

默认配置解析顺序（高→低）：
  (a) 环境变量 `ADM_CONFIG_PATH`（部署/测试覆盖，缺省不用）；
  (b) 包内 `android_debug_mcp/data/defaults.toml`（wheel 自包含，随 package-data 分发，
      `pip install .` / 装 wheel 后仍可定位）；
  (c) 包内文件不存在时回退源码树 `<repo>/config/defaults.toml`（editable/开发树兼容）。

产品代码禁止把任何阈值/次数/路径写成字面量——一律经 get_policy 读取。
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any, Dict, Set

_PACKAGE_ROOT = Path(__file__).resolve().parents[2]
# 包内数据目录（wheel 自包含；pyproject 的 package-data 声明其随包分发）。
_DATA_DEFAULTS_PATH = Path(__file__).resolve().parent / "data" / "defaults.toml"
# 源码树回退路径（editable/开发树；包内数据缺失时兜底）。
_SRC_TREE_DEFAULTS_PATH = _PACKAGE_ROOT / "config" / "defaults.toml"

# §4 中「可改=否」的键。set_policy 拒绝修改这些键。
_NOT_MODIFIABLE = frozenset(
    {
        "transport.shell_hard_cap_ms",
        "transport.reconnect_state_reprobe",
        "state.probe.require_known",
        "state.probe.sideload",
        "write.default_dry_run",
        "security.deny_rm_rf_root",
        "security.l4_hard_switch",
        "edl.auth_file",
        "net.counter_is_evidence",
    }
)


class PolicyError(Exception):
    """set_policy 拒绝：键不存在或该键不可改（§4「可改」列）。"""


_defaults: Dict[str, Any] = {}
_overrides: Dict[str, Any] = {}
_loaded = False


def defaults_path() -> Path:
    # 默认配置解析顺序（高→低）：
    #   (a) ADM_CONFIG_PATH 环境变量（部署/测试覆盖）；
    #   (b) 包内 data/defaults.toml（wheel 自包含，pip install . / 装 wheel 后仍可用）；
    #   (c) 源码树 config/defaults.toml（editable/开发树回退）。
    env_path = os.environ.get("ADM_CONFIG_PATH")
    if env_path:
        return Path(env_path)
    if _DATA_DEFAULTS_PATH.exists():
        return _DATA_DEFAULTS_PATH
    return _SRC_TREE_DEFAULTS_PATH


def load(path: Any = None) -> Dict[str, Any]:
    """从 defaults.toml（或指定路径）载入默认策略。"""
    global _defaults, _loaded
    target = Path(str(path)) if path is not None else defaults_path()
    if not target.exists():
        raise FileNotFoundError(f"策略配置文件不存在: {target}")
    with open(target, "rb") as f:
        _defaults = tomllib.load(f)
    _loaded = True
    return _defaults


def reset() -> None:
    """测试用：丢弃 overrides 并重新载入默认策略。"""
    global _loaded
    _overrides.clear()
    _loaded = False
    load()


def _walk(table: Dict[str, Any], prefix: str = "") -> Set[str]:
    keys: Set[str] = set()
    for key, value in table.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            keys |= _walk(value, dotted)
        else:
            keys.add(dotted)
    return keys


def known_keys() -> Set[str]:
    if not _loaded:
        load()
    return _walk(_defaults)


def get_policy(key: str) -> Any:
    """按点号键读取策略值（先查运行时 overrides，再查 defaults）。"""
    if not _loaded:
        load()
    if key in _overrides:
        return _overrides[key]
    table: Any = _defaults
    for part in key.split(".")[:-1]:
        if not isinstance(table, dict) or part not in table:
            raise PolicyError(f"未知策略键: {key}")
        table = table[part]
    leaf = key.split(".")[-1]
    if not isinstance(table, dict) or leaf not in table:
        raise PolicyError(f"未知策略键: {key}")
    return table[leaf]


def set_policy(key: str, value: Any) -> None:
    """仅「可改」列的键可被修改（§4）。写死键拒绝修改。"""
    if not _loaded:
        load()
    if key not in known_keys():
        raise PolicyError(f"未知策略键: {key}")
    if key in _NOT_MODIFIABLE:
        raise PolicyError(f"策略键不可改: {key}")
    _overrides[key] = value


def is_modifiable(key: str) -> bool:
    return key not in _NOT_MODIFIABLE
