# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = ['pyaudiowpatch', 'hrtf_localizer']
hiddenimports += collect_submodules('pyaudiowpatch')


a = Analysis(
    ['fps_audio_radar.py'],
    pathex=[],
    binaries=[],
    datas=[('data/hrtf/mit_kemar_large_pinna_48k.npz', 'data/hrtf'),
           ('data/hrtf/README.txt', 'data/hrtf')],
    hiddenimports=hiddenimports,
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
    name='FPS_Audio_Radar',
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
