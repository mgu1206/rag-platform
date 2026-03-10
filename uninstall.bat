@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist "node_modules\electron\dist\electron.exe" (
    echo [오류] Electron이 설치되어 있지 않습니다.
    pause
    exit /b 1
)
start "" "node_modules\electron\dist\electron.exe" "scripts\electron" --uninstall
exit /b 0
