@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion

set "INSTALL_DIR=%USERPROFILE%\rag-platform"

echo ============================================
echo   RAG Platform 제거
echo ============================================
echo.

:: 1. Stop running servers
echo [1/3] 실행 중인 서버 종료 중...

:: RAG 서버 종료
curl -s -X POST http://localhost:7860/api/admin/shutdown >nul 2>&1
if not errorlevel 1 (
    echo   RAG 서버 종료 요청 전송 완료
    timeout /t 2 /nobreak >nul
) else (
    echo   실행 중인 RAG 서버 없음
)

:: 포트 7860 점유 프로세스 종료
for /f "tokens=5" %%i in ('netstat -ano 2^>nul ^| findstr ":7860 " ^| findstr "LISTENING"') do (
    taskkill /pid %%i /f >nul 2>&1
)

:: OpenCode 서버 종료 (포트 4096)
for /f "tokens=5" %%i in ('netstat -ano 2^>nul ^| findstr ":4096" ^| findstr "LISTENING"') do (
    taskkill /pid %%i /f >nul 2>&1
)
echo   서버 종료 완료

:: 2. Remove desktop shortcuts
echo [2/3] 바탕화면 바로가기 제거 중...
powershell -NoProfile -Command "[Console]::OutputEncoding = [Text.Encoding]::UTF8; $d = [Environment]::GetFolderPath('Desktop'); if (-not $d) { $d = Join-Path $env:USERPROFILE 'Desktop' }; Remove-Item (Join-Path $d 'RAG Platform.bat') -ErrorAction SilentlyContinue; Remove-Item (Join-Path $d 'RAG Platform Uninstall.bat') -ErrorAction SilentlyContinue; Remove-Item (Join-Path $d 'RAG Platform.lnk') -ErrorAction SilentlyContinue; Remove-Item (Join-Path $d 'RAG Platform Uninstall.lnk') -ErrorAction SilentlyContinue"
echo   → 바로가기 제거 완료

:: 3. Remove install directory
echo [3/3] 설치 폴더 제거 중...
if exist "%INSTALL_DIR%" (
    cd /d "%TEMP%"
    rmdir /s /q "%INSTALL_DIR%"
    echo   → %INSTALL_DIR% 제거 완료
) else (
    echo   → 설치 폴더 없음
)

echo.
echo ============================================
echo   제거 완료!
echo.
echo   Python, Node.js, CUDA 등 시스템 의존성은
echo   유지됩니다.
echo ============================================
pause
