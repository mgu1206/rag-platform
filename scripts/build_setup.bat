@echo off
chcp 65001 >nul
cd /d "%~dp0setup-app"

echo RAG Platform Setup 빌드 중...
echo.

:: Install dependencies (electron + electron-builder)
call npm install
if errorlevel 1 (
    echo [오류] npm install 실패
    pause
    exit /b 1
)

:: Build portable exe
call npx electron-builder --win portable

echo.
if exist "dist\RAG-Platform-Setup.exe" (
    echo 빌드 완료: %cd%\dist\RAG-Platform-Setup.exe
) else (
    echo [오류] 빌드 실패 — dist\RAG-Platform-Setup.exe 를 찾을 수 없습니다.
)
pause
