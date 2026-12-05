@echo off
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 goto NOPY

python ms_gguf_gui.py
if errorlevel 1 goto FAIL
exit /b 0

:NOPY
echo [ERROR] Python not found. Please install Python 3.8+ from https://www.python.org/downloads/
pause
exit /b 1

:FAIL
echo.
echo [ERROR] Program exited with an error. Please copy the message above.
pause
exit /b 1
