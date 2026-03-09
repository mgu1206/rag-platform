@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"

set "INSTALL_DIR=%USERPROFILE%\rag-platform"

echo ============================================
echo   RAG Platform 설치
echo ============================================
echo.
echo   설치 경로: %INSTALL_DIR%
echo.

:: 1. Check Python
python --version >nul 2>&1
if errorlevel 1 (
    echo [오류] Python이 설치되어 있지 않습니다.
    echo Python 3.11 이상을 설치하세요:
    echo   https://www.python.org/downloads/
    pause
    exit /b 1
)

:: 2. Check Node.js (OpenCode 서버용)
node --version >nul 2>&1
if errorlevel 1 (
    echo [오류] Node.js가 설치되어 있지 않습니다.
    echo Node.js 20 이상을 설치하세요:
    echo   https://nodejs.org/
    pause
    exit /b 1
)

:: 3. Copy project files to install directory
echo [1/7] 파일 복사 중...
if not exist "%INSTALL_DIR%" mkdir "%INSTALL_DIR%"

:: Copy source directories
for %%D in (src web scripts config) do (
    if exist "%%D" (
        xcopy /E /I /Y /Q "%%D" "%INSTALL_DIR%\%%D" >nul 2>&1
    )
)

:: Copy individual files
for %%F in (requirements.txt package.json run_web.py .gitignore .ragignore CLAUDE.md README.md uninstall.bat) do (
    if exist "%%F" copy /Y "%%F" "%INSTALL_DIR%\%%F" >nul 2>&1
)

:: Copy config files if they exist
if exist ".env" copy /Y ".env" "%INSTALL_DIR%\.env" >nul 2>&1
if exist ".gitattributes" copy /Y ".gitattributes" "%INSTALL_DIR%\.gitattributes" >nul 2>&1

echo   → %INSTALL_DIR%

:: Switch to install directory
cd /d "%INSTALL_DIR%"

:: 4. Create venv
if not exist ".venv" (
    echo [2/7] 가상환경 생성 중...
    python -m venv .venv
    if errorlevel 1 (
        echo [오류] 가상환경 생성에 실패했습니다.
        pause
        exit /b 1
    )
) else (
    echo [2/7] 가상환경이 이미 존재합니다. 건너뜁니다.
)

:: 5. Detect GPU and install PyTorch
echo [3/7] GPU 감지 중...

set "GPU_TYPE=cpu"

:: Check NVIDIA
nvidia-smi >nul 2>&1
if not errorlevel 1 (
    set "GPU_TYPE=cuda"
    echo   NVIDIA GPU 감지:
    nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits 2>nul
)

:: Check AMD Radeon (Windows — DirectML)
if "!GPU_TYPE!"=="cpu" (
    wmic path win32_videocontroller get name 2>nul | findstr /i "Radeon" >nul 2>&1
    if not errorlevel 1 (
        set "GPU_TYPE=directml"
        echo   AMD Radeon GPU 감지
    )
)

echo.
if "!GPU_TYPE!"=="cuda" (
    echo   PyTorch + CUDA 설치 중 (시간이 걸릴 수 있습니다^)...
    .venv\Scripts\pip install torch --extra-index-url https://download.pytorch.org/whl/cu128
) else if "!GPU_TYPE!"=="directml" (
    echo   PyTorch + DirectML 설치 중...
    .venv\Scripts\pip install torch torch-directml
) else (
    echo   [경고] GPU를 감지하지 못했습니다. CPU 모드로 설치합니다.
    echo   임베딩 속도가 매우 느릴 수 있습니다.
    echo.
    .venv\Scripts\pip install torch
)

if errorlevel 1 (
    echo [오류] PyTorch 설치에 실패했습니다.
    pause
    exit /b 1
)

:: 6. Install other dependencies
echo [4/7] Python 의존성 설치 중...
.venv\Scripts\pip install -r requirements.txt
if errorlevel 1 (
    echo [오류] 의존성 설치에 실패했습니다.
    pause
    exit /b 1
)

:: 7. Install OpenCode (npm)
echo [5/7] OpenCode LLM 서버 설치 중...
if exist "node_modules\.package-lock.json" (
    echo   OpenCode 이미 설치됨 - 건너뜀
) else (
    npm install --omit=dev --silent 2>nul
    if errorlevel 1 (
        echo [경고] OpenCode 설치 실패. npm install을 수동으로 실행하세요.
    ) else (
        echo   OpenCode 설치 완료
    )
)

:: 8. OpenCode 인증
echo [6/7] OpenCode 인증 확인 중...

:: 인증 상태 확인 (auth.json 존재 여부)
set "OPENCODE_AUTH_DIR=%LOCALAPPDATA%\opencode"
if not exist "%OPENCODE_AUTH_DIR%" set "OPENCODE_AUTH_DIR=%APPDATA%\opencode"

set "NEED_AUTH=1"
if exist "%OPENCODE_AUTH_DIR%\auth.json" (
    :: auth.json 파일이 비어있지 않은지 확인
    for %%A in ("%OPENCODE_AUTH_DIR%\auth.json") do (
        if %%~zA gtr 2 set "NEED_AUTH=0"
    )
)

if "!NEED_AUTH!"=="1" (
    echo.
    echo  ----------------------------------------
    echo   OpenCode 최초 인증이 필요합니다.
    echo   브라우저에서 표시되는 URL로 로그인하세요.
    echo  ----------------------------------------
    echo.
    call npx opencode auth login
    if errorlevel 1 (
        echo [경고] 인증이 완료되지 않았습니다.
        echo   나중에 다음 명령으로 인증하세요:
        echo   cd "%INSTALL_DIR%" ^&^& npx opencode auth login
    ) else (
        echo   인증 완료
    )
) else (
    echo   이미 인증됨 - 건너뜀
)

:: 9. Create desktop shortcut
echo [7/7] 바탕화면 바로가기 생성 중...

:: Copy uninstall script as _uninstall.bat
if exist "%INSTALL_DIR%\uninstall.bat" (
    move /Y "%INSTALL_DIR%\uninstall.bat" "%INSTALL_DIR%\_uninstall.bat" >nul 2>&1
)

:: Create hidden launcher script (starts OpenCode + RAG server)
(
    echo @echo off
    echo chcp 65001 ^>nul
    echo cd /d "%INSTALL_DIR%"
    echo echo RAG Platform 시작 중...
    echo.
    echo :: OpenCode 서버 시작 (포트 4096^)
    echo echo   OpenCode 서버 시작 중...
    echo start "" /B cmd /c "npx opencode serve ^>nul 2^>^&1"
    echo.
    echo :: OpenCode 준비 대기 (최대 30초^)
    echo set OC_IDX=0
    echo :oc_wait
    echo curl -s -o nul http://localhost:4096/global/health 2^>nul
    echo if not errorlevel 1 goto :oc_ready
    echo set /a OC_IDX+=1
    echo if %%OC_IDX%% geq 30 ^(
    echo     echo   [경고] OpenCode 시작 시간 초과. 계속 진행합니다.
    echo     goto :oc_ready
    echo ^)
    echo timeout /t 1 /nobreak ^>nul
    echo goto :oc_wait
    echo :oc_ready
    echo echo   OpenCode 준비 완료
    echo.
    echo :: RAG Platform 서버 시작 (포트 7860^)
    echo start "" /B .venv\Scripts\python.exe run_web.py
    echo.
    echo :: RAG 서버 준비 대기 (최대 120초^)
    echo set IDX=0
    echo :wait
    echo curl -s -o nul -w "%%%%{http_code}" http://localhost:7860/api/setup/status 2^>nul ^| findstr "200" ^>nul 2^>^&1
    echo if not errorlevel 1 ^(
    echo     start http://localhost:7860
    echo     exit /b 0
    echo ^)
    echo set /a IDX+=1
    echo if %%IDX%% geq 120 ^(
    echo     echo [오류] 서버 시작 시간 초과
    echo     pause
    echo     exit /b 1
    echo ^)
    echo timeout /t 1 /nobreak ^>nul
    echo goto :wait
) > "%INSTALL_DIR%\_start.bat"

:: Create stop script
(
    echo @echo off
    echo chcp 65001 ^>nul
    echo echo RAG Platform 종료 중...
    echo.
    echo :: RAG 서버 종료
    echo curl -s -X POST http://localhost:7860/api/admin/shutdown ^>nul 2^>^&1
    echo timeout /t 2 /nobreak ^>nul
    echo.
    echo :: 포트 7860 점유 프로세스 종료
    echo for /f "tokens=5" %%%%i in ^('netstat -ano 2^^^>nul ^^^| findstr ":7860 " ^^^| findstr "LISTENING"'^) do ^(
    echo     taskkill /pid %%%%i /f ^>nul 2^>^&1
    echo ^)
    echo.
    echo :: OpenCode 서버 종료 (포트 4096^)
    echo for /f "tokens=5" %%%%i in ^('netstat -ano 2^^^>nul ^^^| findstr ":4096 " ^^^| findstr "LISTENING"'^) do ^(
    echo     taskkill /pid %%%%i /f ^>nul 2^>^&1
    echo ^)
    echo.
    echo echo 서버가 종료되었습니다.
) > "%INSTALL_DIR%\_stop.bat"

:: Create .lnk shortcuts on desktop (handles OneDrive Desktop path)
powershell -NoProfile -ExecutionPolicy Bypass -File "%INSTALL_DIR%\scripts\create_shortcuts.ps1" "%INSTALL_DIR%"

echo.
echo ============================================
echo   설치 완료!
echo.
echo   설치 경로: %INSTALL_DIR%
echo   바탕화면에 'RAG Platform' 바로가기가 생성되었습니다.
echo.
echo   서버 시작: 바탕화면 'RAG Platform' 아이콘 더블클릭
echo   서버 종료: 웹 관리 패널 (⚙) → 서버 종료
echo.
echo   OpenCode (포트 4096) + RAG 서버 (포트 7860)
echo   함께 시작/종료됩니다.
echo ============================================
echo.

:: Ask if user wants to start now
set /p START_NOW="지금 서버를 시작하시겠습니까? (Y/n): "
if /i "!START_NOW!"=="n" (
    echo.
    echo 나중에 바탕화면 바로가기로 시작하세요.
    pause
    exit /b 0
)

:: Start OpenCode first
echo.
echo OpenCode 서버 시작 중...
start "" /B cmd /c "npx opencode serve >nul 2>&1"

:: Wait for OpenCode
set OC_IDX=0
:oc_wait_main
curl -s -o nul http://localhost:4096/global/health 2>nul
if not errorlevel 1 goto :oc_ready_main
set /a OC_IDX+=1
if !OC_IDX! geq 30 (
    echo [경고] OpenCode 시작 시간 초과. 계속 진행합니다.
    goto :oc_ready_main
)
timeout /t 1 /nobreak >nul
goto :oc_wait_main
:oc_ready_main
echo OpenCode 준비 완료

:: Start RAG server
echo RAG Platform 서버 시작 중...
start "" /B .venv\Scripts\python.exe run_web.py

set IDX=0
:wait
curl -s -o nul -w "%%{http_code}" http://localhost:7860/api/setup/status 2>nul | findstr "200" >nul 2>&1
if not errorlevel 1 (
    echo 서버 시작 완료!
    start http://localhost:7860
    exit /b 0
)
set /a IDX+=1
if !IDX! geq 120 (
    echo [오류] 서버 시작 시간 초과
    pause
    exit /b 1
)
timeout /t 1 /nobreak >nul
goto :wait
