"""tools 包：各工具族（§2.1–§2.10）。

每模块提供 `register(registry)`，由 server.build_context 统一注册。
- device / shell / files / logs / apps / net / power / fastboot：真实现。
- probe / recovery_screenshot：Phase 2 已落地真实现（DRM 探针读回通道，/tmp 落盘）。
- recovery：Phase 2 已落地真实现（recovery 域触摸注入 `recovery_input`，动态标定）。
- edl：Phase 2 已实现（独立 USB 传输 + sahara/firehose 协议；L0 只读探测 + L4 三重门）。
"""
