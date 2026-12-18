# -*- mode: python ; coding: utf-8 -*-

import sys
from pathlib import Path

# Conda 环境把 Tk、Pillow、ctypes 等依赖 DLL 放在 Library/bin，
# PyInstaller 默认不会去那里找；这里显式带上，避免打包后启动时报 DLL 缺失。
_conda_bin = Path(sys.prefix) / "Library" / "bin"
_dll_names = (
    "tk86t.dll", "tcl86t.dll",
    "liblzma.dll", "libbz2.dll", "libexpat.dll",
    "ffi.dll", "ffi-8.dll",
    "jpeg8.dll", "libtiff.dll", "tiff.dll", "libpng16.dll",
    "openjp2.dll", "lcms2.dll", "zlib.dll",
    "libwebp.dll", "libwebpdemux.dll", "libwebpmux.dll",
    "avif.dll",
)
binaries = [
    (str(_conda_bin / name), ".")
    for name in _dll_names
    if (_conda_bin / name).is_file()
]

a = Analysis(
    ['imgtoolbox.py'],
    pathex=[],
    binaries=binaries,
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='ImgToolbox',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
