# Windows x64, one downloadable file; only the application icon is bundled as data.
a = Analysis(["analyzer.py"], datas=[("assets/wastewatcher.ico", "assets")], excludes=["unittest"])
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name="WasteWatcher",
    console=False,
    upx=False,
    icon="assets/wastewatcher.ico",
    manifest="assets/windows.manifest",
)
