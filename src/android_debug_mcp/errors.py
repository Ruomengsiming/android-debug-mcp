"""错误码表（§3 全局枚举）与结构化异常（§1.4 / §7.1）。

所有工具返回统一结构（§1.4）。错误码大写 snake、含义稳定，调用方按码处理。
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Optional


class ErrorCode(str, Enum):
    """§3 错误码全集（27 项，全局枚举）。"""

    INVALID_ARG = "INVALID_ARG"
    STATE_UNKNOWN = "STATE_UNKNOWN"
    STATE_CHANGED = "STATE_CHANGED"
    WRONG_MODE = "WRONG_MODE"
    NO_ROOT = "NO_ROOT"
    DATA_NOT_MOUNTED = "DATA_NOT_MOUNTED"
    DATA_NOT_WRITABLE = "DATA_NOT_WRITABLE"
    REDLINE = "REDLINE"
    PATH_DENIED = "PATH_DENIED"
    NOT_AUTHORIZED = "NOT_AUTHORIZED"
    CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
    TRANSPORT_RETRY_EXCEEDED = "TRANSPORT_RETRY_EXCEEDED"
    ADB_OFFLINE = "ADB_OFFLINE"
    DEVICE_GONE = "DEVICE_GONE"
    MULTIPLE_DEVICES = "MULTIPLE_DEVICES"
    PORT_DRIFT = "PORT_DRIFT"
    SHELL_TIMEOUT = "SHELL_TIMEOUT"
    TOOL_MISSING = "TOOL_MISSING"
    CRASH_COUNT_CHANGED = "CRASH_COUNT_CHANGED"
    SCRIPT_SYNTAX = "SCRIPT_SYNTAX"
    BOOT_IMAGE_INVALID = "BOOT_IMAGE_INVALID"
    BUSINESS_FAILURE = "BUSINESS_FAILURE"
    NOT_IMPLEMENTED = "NOT_IMPLEMENTED"
    LEVEL_UPGRADE_REQUIRED = "LEVEL_UPGRADE_REQUIRED"
    BACKUP_REQUIRED = "BACKUP_REQUIRED"
    EDL_UNAVAILABLE = "EDL_UNAVAILABLE"
    UNSUPPORTED = "UNSUPPORTED"


# 传输层错误（有界重连，§6）——调用方据此分流；其余为业务层（不自动重试，§7）。
TRANSPORT_LAYER_CODES = frozenset(
    {
        ErrorCode.TRANSPORT_RETRY_EXCEEDED,
        ErrorCode.ADB_OFFLINE,
        ErrorCode.DEVICE_GONE,
        ErrorCode.SHELL_TIMEOUT,
    }
)


def all_codes() -> List[ErrorCode]:
    """§3 错误码全集（按枚举声明顺序），供清单/审计遍历。"""
    return list(ErrorCode)

RISK_LEVELS = ("L0", "L1", "L2", "L3", "L4")
ACTIONABLE_VALUES = ("retryable", "needs_confirm", "needs_backup", "blocker")


class MCPError(Exception):
    """统一结构化异常（§1.4）。

    字段：code / message / hint / evidence / level / actionable。
    传输层超限异常在 evidence 里额外带 attempts / elapsed_ms / last_error / history（§7.1）。
    """

    def __init__(
        self,
        code: Any,
        message: str,
        *,
        hint: str = "",
        evidence: Optional[Dict[str, Any]] = None,
        level: str = "L0",
        actionable: str = "retryable",
    ) -> None:
        self.code: ErrorCode = ErrorCode(code) if not isinstance(code, ErrorCode) else code
        self.message: str = message
        self.hint: str = hint
        self.evidence: Dict[str, Any] = dict(evidence) if evidence else {}
        self.level: str = level
        self.actionable: str = actionable
        super().__init__(message)

    def to_error(self) -> Dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "hint": self.hint,
            "evidence": self.evidence,
            "level": self.level,
            "actionable": self.actionable,
        }

    def to_payload(self) -> Dict[str, Any]:
        """工具失败时的统一返回体（§1.4）。"""
        return {"ok": False, "error": self.to_error()}


def ok_payload(result: Any) -> Dict[str, Any]:
    """工具成功时的统一返回体（§1.4）。"""
    return {"ok": True, "result": result}


def evidence_history(history: List[Dict[str, Any]]) -> Dict[str, Any]:
    """§7.1 evidence.history 原样透传。"""
    return {"history": list(history)}
