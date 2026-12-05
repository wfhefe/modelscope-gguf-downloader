# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller 打包配置。

用 spec 文件代替命令行参数，避免不同 shell（PowerShell / bash / cmd）
对 --add-data 分隔符（; 还是 :）和路径解析的差异。

用法：  python -m PyInstaller --noconfirm --clean ModelScopeGGUF.spec
"""
import os
import sys

# PyInstaller 执行 spec 时会注入 SPECPATH（spec 所在目录）
ROOT = os.path.abspath(globals().get('SPECPATH') or os.getcwd())

# 资源文件：图标要打进程序，运行时用 resource_path() 取
datas = []
for name in ('icon.ico', 'icon.png'):
    p = os.path.join(ROOT, name)
    if os.path.exists(p):
        datas.append((p, '.'))

icon_path = os.path.join(ROOT, 'icon.ico')
if not os.path.exists(icon_path):
    icon_path = None

a = Analysis(
    [os.path.join(ROOT, 'ms_gguf_gui.py')],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'tkinter.test', 'test', 'unittest', 'pydoc_data', 'sqlite3',
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='ModelScopeGGUF',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,          # 不弹黑框
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_path,
)
