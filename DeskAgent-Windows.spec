# -*- mode: python ; coding: utf-8 -*-

import re
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_data_files,
    copy_metadata,
    collect_submodules,
)
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

_init_text = Path('src/desk_controller/__init__.py').read_text(encoding='utf-8')
_ver_match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', _init_text)
_app_version = _ver_match.group(1) if _ver_match else '0.0.0'
_ver_nums = [int(p) for p in re.findall(r'\d+', _app_version)][:4]
while len(_ver_nums) < 4:
    _ver_nums.append(0)
_ver_tuple = tuple(_ver_nums)

_win_version = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=_ver_tuple,
        prodvers=_ver_tuple,
        mask=0x3F,
        flags=0x0,
        OS=0x40004,
        fileType=0x1,
        subtype=0x0,
        date=(0, 0),
    ),
    kids=[
        StringFileInfo(
            [
                StringTable(
                    '040904B0',
                    [
                        StringStruct('CompanyName', 'Scott Meyer'),
                        StringStruct('FileDescription', 'Desk Agent'),
                        StringStruct('FileVersion', _app_version),
                        StringStruct('InternalName', 'DeskAgent-Windows'),
                        StringStruct('OriginalFilename', 'DeskAgent-Windows.exe'),
                        StringStruct('ProductName', 'Desk Controller Agent'),
                        StringStruct('ProductVersion', _app_version),
                    ],
                )
            ]
        ),
        VarFileInfo([VarStruct('Translation', [1033, 1200])]),
    ],
)


a = Analysis(
    ['src\\desk_controller\\desktop_agent\\main_tray.py'],
    pathex=['src'],
    binaries=[],
    datas=(
        copy_metadata('desk-controller')
        + collect_data_files('desk_controller.desktop_agent')
        + [('build\\THIRD_PARTY_LICENSES.txt', '.')]
    ),
    hiddenimports=[
        'pystray._win32',
        'tkinter',
        'tkinter.messagebox',
        'tkinter.ttk',
    ] + collect_submodules('pycaw') + collect_submodules('comtypes'),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['brainstem'],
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
    name='DeskAgent-Windows',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=_win_version,
)
