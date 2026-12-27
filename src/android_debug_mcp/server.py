"""MCP 入口（§13 server.py）：stdio 传输、JSON-RPC 2.0 最小协议层、工具注册与参数校验。

零第三方运行时依赖（决策 1）：MCP stdio JSON-RPC 2.0 用标准库自实现，
支持 initialize / tools/list / tools/call（含 id/method/params/result/error，newline-delimited）。
"""

from __future__ import annotations

import json
import sys
from typing import Any, Dict, List, Optional

# 允许 `python src/android_debug_mcp/server.py` 直接启动（§13 入口），也允许作为包导入。
# 运行为脚本时 __package__ 为 None，先让 src 进入 sys.path 再用绝对导入。
if __name__ == "__main__" and __package__ is None:
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from android_debug_mcp import config as configmod
from android_debug_mcp import exec as execmod
from android_debug_mcp.errors import ErrorCode, MCPError
from android_debug_mcp.policy import PolicyEngine
from android_debug_mcp.registry import ToolContext, ToolRegistry
from android_debug_mcp.state import StateManager
from android_debug_mcp.tools import apps, device as device_tool, edl, fastboot, files, logs, net, power, probe, recovery, shell, stream
from android_debug_mcp.transport import Transport

SERVER_NAME = "android-debug-mcp"
SERVER_VERSION = "0.2.11"
PROTOCOL_VERSION = "2025-03-26"


class McpProtocolError(Exception):
    """JSON-RPC 协议层错误（-32700/-32600/-32601/-32602/-32603）。"""

    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class McpServer:
    def __init__(self, registry: ToolRegistry, ctx: ToolContext) -> None:
        self.registry = registry
        self.ctx = ctx

    def server_info(self) -> Dict[str, str]:
        return {"name": SERVER_NAME, "version": SERVER_VERSION}

    def _tool_json(self, tool: Any) -> Dict[str, Any]:
        return {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": tool.input_schema,
            "annotations": tool.annotations,
            "riskLevel": tool.risk_level,  # 审批级（§1.3.1）：客户端据此决定是否需确认令牌
        }

    def _dispatch(self, method: Optional[str], params: Any) -> Any:
        if method == "initialize":
            return {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": self.server_info(),
            }
        if method in ("initialized", "notifications/initialized", "ping"):
            return {}
        if method == "tools/list":
            return {"tools": [self._tool_json(t) for t in self.registry.all()]}
        if method == "tools/call":
            return self._call_tool(params)
        raise McpProtocolError(-32601, f"method not found: {method}")

    def _call_tool(self, params: Any) -> Dict[str, Any]:
        if not isinstance(params, dict):
            raise McpProtocolError(-32602, "tools/call params 必须为 object")
        name = params.get("name")
        args = params.get("arguments", {}) or {}
        tool = self.registry.get(name) if isinstance(name, str) else None
        if tool is None:
            raise McpProtocolError(-32602, f"unknown tool: {name}")
        if not isinstance(args, dict):
            raise McpProtocolError(-32602, "arguments 必须为 object")
        try:
            payload = tool.handler(args, self.ctx)
        except MCPError as exc:
            return {"content": [{"type": "text", "text": json.dumps(exc.to_payload())}], "isError": True}
        except Exception as exc:  # 防御：业务 bug 不得崩溃 stdio 循环
            err = MCPError(
                ErrorCode.BUSINESS_FAILURE,
                f"内部错误: {type(exc).__name__}: {exc}",
                hint="记录上下文上报；不要自动重试",
                evidence={"tool": tool.name},
                level=tool.risk_level,
                actionable="blocker",
            )
            return {"content": [{"type": "text", "text": json.dumps(err.to_payload())}], "isError": True}
        return {
            "content": [{"type": "text", "text": json.dumps({"ok": True, "result": payload})}],
            "isError": False,
        }

    def handle_line(self, line: str) -> Optional[str]:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            req_id = msg.get("id") if isinstance(msg, dict) else None
            return json.dumps({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "invalid request"}})
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params", {}) or {}
        is_notification = "id" not in msg
        try:
            result = self._dispatch(method, params)
        except McpProtocolError as exc:
            if is_notification:
                return None
            return json.dumps({"jsonrpc": "2.0", "id": req_id, "error": {"code": exc.code, "message": exc.message}})
        except MCPError as exc:  # 兜底：工具层未捕获的结构化异常
            if is_notification:
                return None
            return json.dumps({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": exc.message}})
        except Exception as exc:  # 防御：任何未预期异常不得崩溃循环
            if is_notification:
                return None
            return json.dumps({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"internal error: {exc}"}})
        if is_notification:
            return None
        return json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result})

    def serve_stdio(self, stdin: Any, stdout: Any) -> None:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            resp = self.handle_line(line)
            if resp is not None:
                stdout.write(resp + "\n")
                stdout.flush()


def build_context() -> tuple:
    configmod.load()
    cfg = configmod
    transport = Transport(cfg)
    # 单一入口（§9.1）：state=StateManager（状态判别），policy=PolicyEngine（闸二红线/闸三审批）。
    state = StateManager(cfg, transport, execmod)
    policy = PolicyEngine(cfg)
    ctx = ToolContext(config=cfg, transport=transport, exec=execmod, state=state, policy=policy)
    registry = ToolRegistry()
    for module in (device_tool, shell, files, logs, apps, net, power, fastboot, recovery, edl, probe, stream):
        module.register(registry)
    return registry, ctx


def main(argv: Optional[List[str]] = None) -> int:
    # 保证两端 UTF-8 且按 \n 分帧（Windows 文本模式默认 \r\n 转换会破坏 JSON-RPC 分帧）。
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", newline="\n")
        except (AttributeError, ValueError, OSError):
            pass
    registry, ctx = build_context()
    McpServer(registry, ctx).serve_stdio(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
