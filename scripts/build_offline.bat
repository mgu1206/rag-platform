@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion

echo ============================================
echo  RAG Platform 오프라인 설치파일 빌드
echo ============================================
echo.

cd /d "%~dp0setup-app"

:: Clean previous bundle
if exist bundle (
    echo [1/7] 이전 번들 정리 중...
    rmdir /s /q bundle
)

mkdir bundle\wheels
mkdir bundle\python-installer
mkdir bundle\node-installer

:: Step 1a: Download Python installer
echo.
echo [2/8] Python 설치 프로그램 다운로드 중... (약 30MB)
set PYTHON_VER=3.13.2
curl -L -o bundle\python-installer\python-%PYTHON_VER%-amd64.exe ^
    https://www.python.org/ftp/python/%PYTHON_VER%/python-%PYTHON_VER%-amd64.exe
if errorlevel 1 (
    echo [오류] Python 설치 프로그램 다운로드 실패
    exit /b 1
)

:: Step 1b: Download Node.js installer
echo.
echo [2b/8] Node.js 설치 프로그램 다운로드 중... (약 30MB)
set NODE_VER=22.14.0
curl -L -o bundle\node-installer\node-v%NODE_VER%-x64.msi ^
    https://nodejs.org/dist/v%NODE_VER%/node-v%NODE_VER%-x64.msi
if errorlevel 1 (
    echo [오류] Node.js 설치 프로그램 다운로드 실패
    exit /b 1
)

:: Step 3: Download PyTorch CUDA wheels
echo.
echo [3/7] PyTorch CUDA wheels 다운로드 중... (약 2.5GB)
pip download torch --extra-index-url https://download.pytorch.org/whl/cu128 ^
    --only-binary=:all: -d bundle\wheels
if errorlevel 1 (
    echo [경고] --only-binary 실패, 재시도...
    pip download torch --extra-index-url https://download.pytorch.org/whl/cu128 -d bundle\wheels
)

:: Step 2: Download torch-directml for AMD GPU
echo.
echo [3b/7] torch-directml wheel 다운로드 중...
pip download torch-directml --only-binary=:all: -d bundle\wheels 2>nul
if errorlevel 1 (
    echo [정보] torch-directml 다운로드 건너뜀 (AMD GPU 미지원 환경)
)

:: Step 3: Download all requirements wheels
echo.
echo [4/7] Python 의존성 wheels 다운로드 중...
pip download -r ..\..\requirements.txt --only-binary=:all: -d bundle\wheels
if errorlevel 1 (
    echo [경고] --only-binary 실패, 재시도...
    pip download -r ..\..\requirements.txt -d bundle\wheels
)

:: Step 4: Prepare node_modules
echo.
echo [5/7] node_modules 준비 중... (약 700MB)
mkdir bundle\node_modules_tmp
copy /y ..\..\package.json bundle\node_modules_tmp\package.json >nul
pushd bundle\node_modules_tmp
call npm install --omit=dev
if errorlevel 1 (
    echo [오류] npm install 실패
    exit /b 1
)
popd
move bundle\node_modules_tmp\node_modules bundle\node_modules >nul
rmdir /s /q bundle\node_modules_tmp 2>nul

:: Step 5: Build lightweight Electron EXE (without bundle)
echo.
echo [6/7] 설치파일(EXE) 빌드 중...
call npm install
call npx electron-builder --win portable
if errorlevel 1 (
    echo [오류] electron-builder 실패
    exit /b 1
)

:: Step 6: Create final distribution folder
echo.
echo [7/7] 배포 폴더 생성 중...
if exist dist\offline rmdir /s /q dist\offline
mkdir dist\offline

:: Copy EXE
copy /y dist\RAG-Platform-Setup.exe dist\offline\RAG-Platform-Setup.exe >nul

:: Copy bundle folder next to EXE
echo bundle 폴더 복사 중... (약 3.5GB)
robocopy bundle dist\offline\bundle /E /MT:8 /NFL /NDL /NJH /NJS >nul

echo.
echo ============================================
echo  빌드 완료!
echo.
echo  배포 폴더: scripts\setup-app\dist\offline\
echo    - RAG-Platform-Setup.exe  (설치 프로그램)
echo    - bundle\                 (오프라인 패키지)
echo.
echo  배포 방법:
echo    dist\offline 폴더 전체를 ZIP으로 압축하여 배포
echo    또는 USB/공유폴더로 offline\ 폴더 전체 복사
echo ============================================

dir dist\offline\RAG-Platform-Setup.exe
echo.
echo bundle 크기:
dir /s dist\offline\bundle | findstr "File(s)"

endlocal
