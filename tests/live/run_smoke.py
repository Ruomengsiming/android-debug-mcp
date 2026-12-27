#!/usr/bin/env python3
"""run_smoke.py —— 实机回归（live smoke）独立入口。

用法
====
    python tests/live/run_smoke.py                 # 全跑（L0+L1+L2）
    python tests/live/run_smoke.py --layer L0      # 只跑到 L0
    python tests/live/run_smoke.py --fastboot-wait 0   # 不等 fastboot 窗口
    python tests/live/run_smoke.py --fastboot-wait 40  # 等 30–40s 窗口（默认）
    python tests/live/run_smoke.py --strict        # 待修缺陷升级为硬失败

等价入口（无本脚本的汇总增强，但用例与 SKIP 语义一致）：
    python -m unittest discover -s tests/live

安全红线
========
本套件只做**只读探测 + 写工具 dry-run/令牌门断言**。harness 机械禁止：
真重启、真刷写、真 push 执行、真 sideload、EDL 写入、任何带确认令牌的写执行。
"""

from __future__ import annotations

import argparse
import os
import sys
import unittest
from pathlib import Path

_LIVE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _LIVE_DIR.parents[1]
for _p in (str(_REPO_ROOT / "src"), str(_LIVE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import live_harness  # noqa: E402  （导入即完成 src/ 路径注入）


class SmokeResult(unittest.TextTestResult):
    """把 PendingDefect 从 failure 里拆出来，归入「待修缺陷」桶。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.defects = []
        self.passed_count = 0

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed_count += 1

    def addFailure(self, test, err):
        if issubclass(err[0], live_harness.PendingDefect):
            self.defects.append((test, err))
            self._mirror(test, err)
            return
        super().addFailure(test, err)

    def addError(self, test, err):
        if issubclass(err[0], live_harness.PendingDefect):
            self.defects.append((test, err))
            self._mirror(test, err)
            return
        super().addError(test, err)

    def _mirror(self, test, err):
        """在 verbose/dots 输出里立刻可见（否则要等最后汇总）。"""
        if self.showAll:
            self.stream.writeln(f"待修缺陷 {test.id()}")
        elif self.dots:
            self.stream.write("D")
            self.stream.flush()

    def print_defect_list(self):
        if not self.defects:
            return
        self.stream.writeln()
        self.stream.writeln(self._separator1)
        self.stream.writeln("待修缺陷（任务约定：记入报告、不改 src）")
        self.stream.writeln(self._separator1)
        for test, err in self.defects:
            self.stream.writeln(f"  {test.id()}")
            self.stream.writeln(f"      {err[1]}")
            self.stream.writeln()


class SmokeRunner(unittest.TextTestRunner):
    resultclass = SmokeResult

    def run(self, test):
        result = super().run(test)
        return result


def _emit(stream, text="") -> None:
    """汇总与 unittest 输出走同一 stream，避免 stdout/stderr 交错。"""
    stream.write(text + "\n")
    stream.flush()


def _filter_layer(loader: unittest.TestLoader, suite: unittest.TestSuite, want: str) -> unittest.TestSuite:
    """按 ADM_SMOKE_LAYER 过滤（setUp 也会拦，这里只做收集期裁剪）。"""
    order = {"L0": 0, "L1": 1, "L2": 2, "ALL": 3}
    limit = order.get(want.upper(), 3)

    def keep(test):
        lay = getattr(getattr(test, test._testMethodName, None), "_smoke_layer",
                      getattr(test, "_smoke_layer", "L0"))
        return order.get(lay, 0) <= limit

    out = unittest.TestSuite()
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            out.addTests(_filter_layer(loader, item, want))
        elif keep(item):
            out.addTest(item)
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="android-debug-mcp 实机回归（live smoke）")
    parser.add_argument("--layer", default="ALL", choices=["L0", "L1", "L2", "ALL"],
                        help="跑到哪一层（默认 ALL = L0+L1+L2）")
    parser.add_argument("--fastboot-wait", type=int, default=None,
                        help="fastboot 域窗口秒数（默认 40；0=不等，超时即 SKIP）")
    parser.add_argument("--strict", action="store_true",
                        help="待修缺陷升级为硬失败（缺陷修好后收紧门槛）")
    parser.add_argument("-v", "--verbose", action="store_true", help="逐用例输出")
    parser.add_argument("-q", "--quiet", action="store_true", help="仅汇总")
    parser.add_argument("-k", "--pattern", default="test_*.py", help="文件匹配（默认 test_*.py）")
    args = parser.parse_args(argv)

    os.environ["ADM_SMOKE_LAYER"] = args.layer
    if args.fastboot_wait is not None:
        os.environ["ADM_SMOKE_FASTBOOT_WAIT_S"] = str(max(0, args.fastboot_wait))
    if args.strict:
        os.environ["ADM_SMOKE_STRICT"] = "1"

    # N2-reboot-gate-broken（已修复）：fastboot_reboot 曾不带 confirmToken 真执行重启
    #（policy.enforce 的 L1 分支忽略 dry_run 直接放行）。已改为工具层升 L2 走令牌门：
    # 无令牌只回计划、绝不下发。回归：tests/unit/test_reboot_wait.py::TestFastbootRebootGate
    # + opt-in 实机探针 TestFastbootRebootDryRunPlan（ADM_SMOKE_REBOOT_GATE_PROBE=1，
    # 需 fastboot 态设备；若闸门回退探针本身会真实重启设备——故仍默认关闭）。

    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(_LIVE_DIR), pattern=args.pattern, top_level_dir=str(_LIVE_DIR))
    suite = _filter_layer(loader, suite, args.layer)

    # 全部输出走 stderr（与 unittest.TextTestRunner 默认一致），保证顺序不交错。
    runner = SmokeRunner(verbosity=2 if args.verbose else (0 if args.quiet else 1),
                         resultclass=SmokeResult, stream=sys.stderr)
    result = runner.run(suite)

    # ---- 三桶汇总 ----
    total = result.testsRun
    passed = result.passed_count
    skipped = len(result.skipped)
    defects = len(live_harness.DEFECTS)   # 台账 = 用例内登记 + 本批次已确认项
    failed = len(result.failures)
    errored = len(result.errors)

    out = sys.stderr
    _emit(out)
    _emit(out, "=" * 64)
    _emit(out, "LIVE SMOKE 结果摘要")
    _emit(out, "=" * 64)
    _emit(out, f"  层过滤        : {args.layer}")
    _emit(out, f"  fastboot 窗口 : {os.environ.get('ADM_SMOKE_FASTBOOT_WAIT_S', '40')}s")
    _emit(out, f"  用例总数      : {total}")
    _emit(out, f"  通过          : {passed}")
    _emit(out, f"  SKIP          : {skipped}")
    _emit(out, f"  待修缺陷      : {defects}")
    _emit(out, f"  硬失败        : {failed + errored}")
    _emit(out, "=" * 64)
    if result.skipped:
        _emit(out, "SKIP 明细:")
        for test, reason in result.skipped:
            _emit(out, f"  - {test.id()}: {reason}")
    if live_harness.DEFECTS:
        _emit(out, "待修缺陷明细:")
        for line in live_harness.DEFECTS:
            _emit(out, f"  - {line}")
    if result.defects:
        _emit(out, "（其中由用例现场登记的：）")
        for test, err in result.defects:
            _emit(out, f"  - {test.id()}: {err[1]}")
    if result.failures or result.errors:
        _emit(out, "硬失败明细:")
        for test, err in result.failures + result.errors:
            # TextTestResult 里 err 已是格式化 traceback 字符串
            _emit(out, f"  - {test.id()}: {str(err).splitlines()[-1] if err else ''}")
    _emit(out)
    _emit(out, "安全红线自检：本套件全程只读探测 + dry-run/令牌门断言；未携带任何 confirmToken。")
    live_harness.DEFECTS.clear()

    if failed or errored:
        return 2
    if defects and args.strict:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
