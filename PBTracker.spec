# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['server.py'],
    pathex=[],
    binaries=[],
    datas=[('index.html', '.'), ('reference_splits.json', '.'), ('world_records.json', '.'), ('default_wr_splits.json', '.'), ('default_wr_level_breakdown.json', '.'), ('preview_bg.webp', '.'), ('frog.ico', '.'), ('combo_tally.html', '.'), ('combo_teleporter.png', '.'), ('combo_compass.png', '.'), ('combo_jetpack.png', '.'), ('combo_mattock.png', '.'), ('moss_milestone.html', '.'), ('brb_screen.html', '.'), ('sounds', 'sounds')],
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
    name='PBTracker',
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
    icon=['frog.ico'],
)
