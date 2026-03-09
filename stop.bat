@echo off
chcp 65001 >nul

echo ========================================
echo  RAG Server 종료
echo ========================================

:: 포트 7860 점유 프로세스 종료
for /f "tokens=5" %%i in ('netstat -ano 2^>nul ^| findstr ":7860 " ^| findstr "LISTENING"') do (
    taskkill /pid %%i /f >nul 2>&1
)

echo  서버가 종료되었습니다.
