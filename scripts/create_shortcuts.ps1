param([string]$InstallDir)

[Console]::OutputEncoding = [Text.Encoding]::UTF8

$desktop = [Environment]::GetFolderPath('Desktop')
if (-not $desktop -or -not (Test-Path $desktop)) {
    $desktop = Join-Path $env:USERPROFILE 'Desktop'
}

# Clean up old desktop start shortcut from previous installs
$oldStartPath = Join-Path $desktop 'RAG Platform.bat'
if (Test-Path $oldStartPath) {
    Remove-Item $oldStartPath -Force
    Write-Host "  -> Removed old shortcut: $oldStartPath"
}

# Uninstall shortcut (keep on desktop)
$uninstallContent = "@echo off`r`ncall `"$InstallDir\_uninstall.bat`""
$uninstallPath = Join-Path $desktop 'RAG Platform Uninstall.bat'
[IO.File]::WriteAllText($uninstallPath, $uninstallContent, [Text.Encoding]::GetEncoding(949))
Write-Host "  -> $uninstallPath"

# Startup folder shortcut for tray app (auto-start on Windows login)
$startupFolder = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup'
$trayContent = "@echo off`r`nstart `"`" `"$InstallDir\node_modules\electron\dist\electron.exe`" `"$InstallDir\scripts\electron`" --tray --autostart"
$trayPath = Join-Path $startupFolder 'RAG Platform.bat'
[IO.File]::WriteAllText($trayPath, $trayContent, [Text.Encoding]::GetEncoding(949))
Write-Host "  -> $trayPath (Startup)"
