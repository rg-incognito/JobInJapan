@echo off
title JobFill Server
cd /d "C:\Users\rohit\Desktop\JobInJapan"

:: Kill any existing server on port 8765 before starting
for /f "tokens=5" %%a in ('netstat -ano 2^>nul ^| findstr ":8765 "') do (
    taskkill /F /PID %%a >nul 2>&1
)
timeout /t 1 /nobreak >nul

echo ============================================
echo  JobFill autofill server
echo  http://127.0.0.1:8765
echo  Press Ctrl+C to stop
echo ============================================
echo.
python src\autofill_server.py
echo.
echo Server stopped. Press any key to close.
pause > nul
