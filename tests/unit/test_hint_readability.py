"""test_hint_readability.py —— C1 守卫：hint 不得夹带 § 或内部编号（G/F/U/A 编号）。

hint 是**回传给调用模型**的建议，模型当场读、手边没有项目文档。C1 规则要求 hint 给出
一个具体下一步（工具名、参数改法、或模式切换）；禁止 `§` 规范指针、内部缺陷/红线编号裸用
（``G\\d{2}`` / ``F\\d{2}`` / ``U\\d`` / ``A\\d+`` 独立编号）、指向项目文档、无对象空话。

本测试遍历 ``src/android_debug_mcp/**/*.py``，正则提取 ``hint=`` / ``hint_extra=`` 的
字符串字面量（含 f-string 的静态文本），断言不含 ``§``、``\\b[GF]\\d{2}\\b``、``\\bU\\d\\b``、
``\\bA\\d+\\b``。命中即报告违规文件与行号（测试名可定位到文件）。

不纳入扫描：``data/resources/redlines.toml``（红线表自带 hint，是另一处资源，由主会话决定
是否调整）、测试文件自身。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "android_debug_mcp"

# 禁止模式：§ 规范指针、两位数字的 G/F 编号、单数字 U 编号、A+数字编号。
_BANNED = re.compile(r"\u00a7|\b[GF]\d{2}\b|\bU\d\b|\bA\d+\b")

# hint= / hint_extra= 赋值（等号前可有空格；键名不能带字母前缀）。
_HINT_ASSIGN = re.compile(r"(?<![\w])hint(_extra)?\s*=")


def _read_string(code: str, i: int):
    """读取从下标 ``i``（引号）开始的字符串字面量，返回 ``(literal, next_index)``。

    处理反斜杠转义；f-string 内 ``{}`` 表达式含的引号按外层引号配对处理
    （对内层引号不作特殊转义，足够用于子串检测）。
    """
    quote = code[i]
    j = i + 1
    n = len(code)
    while j < n:
        c = code[j]
        if c == "\\":
            j += 2
            continue
        if c == quote:
            j += 1
            break
        j += 1
    return code[i:j], j


def _iter_hint_literals(code: str):
    """迭代所有属于 ``hint=`` / ``hint_extra=`` 赋值的字符串字面量。

    处理跨行拼接（括号/续行 ``+``/``,``），覆盖
    ``hint="..."`` 与 ``hint=( "..." + "..." )`` 两类常见形态。
    """
    n = len(code)
    for m in _HINT_ASSIGN.finditer(code):
        j = m.end()
        depth = 0
        while j < n:
            ch = code[j]
            if ch in "\"'":
                lit, j = _read_string(code, j)
                yield lit
                continue
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif ch == "\n" and depth == 0:
                k = j + 1
                while k < n and code[k] in " \t":
                    k += 1
                if k < n and code[k] in ",+":
                    j = k
                    continue
                break
            j += 1


def _hint_violations() -> list:
    """返回 ``(相对路径, 行号, 命中子串, 字面量)`` 列表；空 = 全部合规。"""
    out = []
    for py in sorted(SRC.rglob("*.py")):
        text = py.read_text(encoding="utf-8")
        lines = text.splitlines()
        # 行号定位：把每个字面量的字符偏移映射回行号。
        offsets = []
        acc = 0
        for line in lines:
            offsets.append(acc)
            acc += len(line) + 1
        for lit in _iter_hint_literals(text):
            m = _BANNED.search(lit)
            if m:
                pos = text.find(lit)
                line_no = 1 + sum(1 for off in offsets if pos >= off)
                out.append((str(py.relative_to(SRC)), line_no, m.group(0), lit))
    return out


class TestHintReadability(unittest.TestCase):
    """C1 守卫：hint / hint_extra 不得夹带 § 或 G/F/U/A 内部编号。"""

    def test_hints_have_no_section_or_internal_codes(self):
        violations = _hint_violations()
        self.assertEqual(
            violations,
            [],
            "hint 含 § 或内部编号（G/F/U/A）："
            + "; ".join(f"{f}:{ln} [{bad}] in {lit!r}" for f, ln, bad, lit in violations),
        )


if __name__ == "__main__":
    unittest.main()
