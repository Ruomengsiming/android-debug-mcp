# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 单文件（--onefile）构建说明文件。跨平台可用（Windows / macOS / Linux）。

构建：  pyinstaller android-debug-mcp.spec
产物：  dist/android-debug-mcp(.exe)
数据：  src/android_debug_mcp/data 整体打包到 android_debug_mcp/data。
        包的运行时按 `Path(__file__).parent / "data" / ...` 定位 defaults.toml、
        resources/redlines.toml、resources/scripts/state_probe.sh、probes/*，
        故 datas 的 dest 必须是包内相对路径 android_debug_mcp/data。
"""

from pathlib import Path

HERE = Path(SPECPATH)
_DATA_SRC = HERE / "src" / "android_debug_mcp" / "data"

a = Analysis(
    [str(HERE / "src" / "android_debug_mcp" / "server.py")],
    pathex=[str(HERE / "src")],
    binaries=[],
    datas=[(str(_DATA_SRC), "android_debug_mcp/data")],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="android-debug-mcp",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)