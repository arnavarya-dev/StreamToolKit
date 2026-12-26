@echo off
chcp 65001 >nul
setlocal
set "SCRIPT_DIR=%~dp0"
set "VENV_PY=%SCRIPT_DIR%.venv\Scripts\python.exe"
set "PYTHONUTF8=1"

if not exist "%VENV_PY%" (
    echo [ERROR] Local virtual environment not found at:
    echo   "%VENV_PY%"
    echo Create it and install dependencies from requirements.txt first.
    echo.
    pause
    exit /b 1
)

"%VENV_PY%" "%SCRIPT_DIR%create_broadcast.py" %*
set "EXIT_CODE=%ERRORLEVEL%"
echo.
if not "%EXIT_CODE%"=="0" (
    echo [Exited with code %EXIT_CODE%]
)
pause
exit /b %EXIT_CODE%
