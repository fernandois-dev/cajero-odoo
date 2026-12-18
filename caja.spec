# Receta de PyInstaller para la app de caja (modo carpeta, sin consola).
# Se usa desde build_caja.bat:  uv run pyinstaller --noconfirm caja.spec
# -*- mode: python ; coding: utf-8 -*-

a = Analysis(
    ["caja_app.py"],
    pathex=[],
    datas=[("assets/caja.ico", "assets")],
    # keyring elige su backend en tiempo de ejecución: se incluye el de Windows explícitamente.
    hiddenimports=["keyring.backends.Windows", "win32ctypes.core"],
    excludes=["tkinter", "matplotlib", "numpy", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Caja",
    icon="assets/caja.ico",
    console=False,
    upx=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Caja",
)
