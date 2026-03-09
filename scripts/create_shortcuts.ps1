param([string]$InstallDir)

[Console]::OutputEncoding = [Text.Encoding]::UTF8

$desktop = [Environment]::GetFolderPath('Desktop')
if (-not $desktop -or -not (Test-Path $desktop)) {
    $desktop = Join-Path $env:USERPROFILE 'Desktop'
}

# Start shortcut (small .bat that launches the real _start.bat)
$startContent = "@echo off`r`ncall `"$InstallDir\_start.bat`""
$startPath = Join-Path $desktop 'RAG Platform.bat'
[IO.File]::WriteAllText($startPath, $startContent, [Text.Encoding]::GetEncoding(949))

# Uninstall shortcut
$uninstallContent = "@echo off`r`ncall `"$InstallDir\_uninstall.bat`""
$uninstallPath = Join-Path $desktop 'RAG Platform Uninstall.bat'
[IO.File]::WriteAllText($uninstallPath, $uninstallContent, [Text.Encoding]::GetEncoding(949))

Write-Host "  -> $startPath"
Write-Host "  -> $uninstallPath"
