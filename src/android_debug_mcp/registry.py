"""工具注册表与调用上下文（§13 tools/ 只负责组合）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional


@dataclass
class Tool:
    name: str
    description: str
    input_schema: Dict[str, Any]
    annotations: Dict[str, bool]
    risk_level: str
    handler: Callable[[Dict[str, Any], "ToolContext"], Any]


@dataclass
class ToolContext:
    config: Any
    transport: Any
    exec: Any
    # 可选注入（§9/§8 核心能力）：state=StateManager（状态判别），policy=PolicyEngine（闸二/闸三）。
    # 默认 None：仅读工具与 NOT_IMPLEMENTED 工具可用；写工具会在此显式拒 STATE_UNKNOWN。
    state: Optional[Any] = None
    policy: Optional[Any] = None


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: Dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def names(self) -> List[str]:
        return sorted(self._tools)

    def all(self) -> List[Tool]:
        return [self._tools[n] for n in self.names()]
