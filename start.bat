@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion

:: RAG 서버 시작
:: .venv가 현재 디렉토리에 있다고 가정
if not exist ".venv\Scripts\python.exe" (
    echo [오류] .venv가 없습니다. 먼저 설치를 진행하세요.
    exit /b 1
)

echo RAG 서버 시작 중...
powershell -Command "Start-Process -FilePath '.venv\Scripts\python.exe' -ArgumentList 'run_web.py' -WorkingDirectory '%CD%' -WindowStyle Hidden" >nul 2>&1

:: 헬스체크 대기 (최대 120초)
set "IDX=0"
:wait
curl -s -o nul -w "%%{http_code}" http://localhost:7860/api/health 2>nul | findstr "200" >nul 2>&1
if not errorlevel 1 (
    echo RAG Server started: http://localhost:7860
    exit /b 0
)
set /a IDX+=1
if !IDX! geq 120 (
    echo [오류] 서버 시작 시간 초과
    exit /b 1
)
timeout /t 1 /nobreak >nul
goto :wait
