$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
$previousCache = $env:PYINSTALLER_CONFIG_DIR
try {
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $PSScriptRoot 'build\pyinstaller-cache'
    & '.\.venv\Scripts\python.exe' -m PyInstaller --noconfirm WasteWatcher.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller exited with $LASTEXITCODE" }
} finally {
    $env:PYINSTALLER_CONFIG_DIR = $previousCache
    Pop-Location
}
