# -*- mode: python ; coding: utf-8 -*-
#
# 生成目录版：dist/ImgToolboxOnedir/
#   启动比 onefile 快，也不会每次解压到临时目录；分发时压缩整个文件夹。

import sys
from pathlib import Path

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
    [],
    exclude_binaries=True,
    name='ImgToolboxOnedir',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    name='ImgToolboxOnedir',
)
