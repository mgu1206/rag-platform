@echo off
chcp 65001 >nul
cd /d "%~dp0setup-app"

echo RAG Platform Setup 빌드 중...
echo.

:: Download Python installer if not already present
set PYTHON_VER=3.13.2
if not exist "bundle\python-installer\python-%PYTHON_VER%-amd64.exe" (
    echo [1/4] Python 설치 프로그램 다운로드 중...
    mkdir bundle\python-installer 2>nul
    curl -L -o bundle\python-installer\python-%PYTHON_VER%-amd64.exe ^
        https://www.python.org/ftp/python/%PYTHON_VER%/python-%PYTHON_VER%-amd64.exe
    if errorlevel 1 (
        echo [오류] Python 설치 프로그램 다운로드 실패
        pause
        exit /b 1
    )
) else (
    echo [1/4] Python 설치 프로그램 이미 존재 — 건너뜀
)

:: Download Node.js installer if not already present
set NODE_VER=22.14.0
if not exist "bundle\node-installer\node-v%NODE_VER%-x64.msi" (
    echo [2/4] Node.js 설치 프로그램 다운로드 중...
    mkdir bundle\node-installer 2>nul
    curl -L -o bundle\node-installer\node-v%NODE_VER%-x64.msi ^
        https://nodejs.org/dist/v%NODE_VER%/node-v%NODE_VER%-x64.msi
    if errorlevel 1 (
        echo [오류] Node.js 설치 프로그램 다운로드 실패
        pause
        exit /b 1
    )
) else (
    echo [2/4] Node.js 설치 프로그램 이미 존재 — 건너뜀
)

:: Install dependencies (electron + electron-builder)
echo [3/4] npm 의존성 설치 중...
call npm install
if errorlevel 1 (
    echo [오류] npm install 실패
    pause
    exit /b 1
)

:: Build portable exe
echo [4/4] 설치파일 빌드 중...
call npx electron-builder --win portable

echo.
if exist "dist\RAG-Platform-Setup.exe" (
    echo 빌드 완료: %cd%\dist\RAG-Platform-Setup.exe
) else (
    echo [오류] 빌드 실패 — dist\RAG-Platform-Setup.exe 를 찾을 수 없습니다.
)
pause
