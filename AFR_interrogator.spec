# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['GUI_interrogator.py'],
    pathex=[],
    binaries=[],
    datas=[('Params.txt', '.'), ('FBG_thermometry_settings.txt', '.'), ('app_icon.ico', '.')],
    hiddenimports=['pyqtgraph'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'PyQt6', 'PySide6', 'PySide2',
        'sklearn', 'jupyter', 'IPython', 'notebook', 'pandas',
        'scipy', 'numba', 'llvmlite', 'pygments', 'psutil',
        'win32', 'win32com', 'pywin32',
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='AFR_interrogator',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['app_icon.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='AFR_interrogator',
)
