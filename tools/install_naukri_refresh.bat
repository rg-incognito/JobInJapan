@echo off
:: Creates a Windows Task Scheduler task that runs naukri_refresh.py every 3 hours.
:: Run this file once as Administrator to install the scheduled task.

set TASK_NAME=JobInJapan_NaukriRefresh
set SCRIPT_DIR=%~dp0
set PYTHON=python
set SCRIPT=%SCRIPT_DIR%naukri_refresh.py

echo Installing scheduled task "%TASK_NAME%"...

:: Delete old task if it exists
schtasks /delete /tn "%TASK_NAME%" /f 2>nul

:: Create task: every 3 hours, starting at next hour, run indefinitely
schtasks /create ^
  /tn "%TASK_NAME%" ^
  /tr "cmd /c cd /d \"%SCRIPT_DIR%..\" && %PYTHON% tools\naukri_refresh.py >> data\logs\naukri_refresh_schtask.log 2>&1" ^
  /sc hourly ^
  /mo 3 ^
  /st 09:00 ^
  /du 9999:59 ^
  /ri 180 ^
  /rl HIGHEST ^
  /f

if %errorlevel% == 0 (
    echo.
    echo [OK] Task "%TASK_NAME%" installed - runs every 3 hours.
    echo      First run: 09:00 today, then every 3 hours.
    echo.
    echo To run immediately:   schtasks /run /tn "%TASK_NAME%"
    echo To stop/remove:       schtasks /delete /tn "%TASK_NAME%" /f
) else (
    echo.
    echo [ERROR] Failed to create task. Try running as Administrator.
)
pause
