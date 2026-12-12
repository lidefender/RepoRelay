@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "VENV=%USERPROFILE%\.venvs\reporelay"
if not exist "%VENV%\Scripts\python.exe" (
    py -3 -m venv "%VENV%" || goto :fail
)
"%VENV%\Scripts\python.exe" -c "from PySide6 import QtWidgets" 2>nul
if errorlevel 1 (
    "%VENV%\Scripts\python.exe" -m pip install -r requirements.txt || goto :fail
)
"%VENV%\Scripts\python.exe" app.py %*
if errorlevel 1 goto :fail
popd
exit /b 0
:fail
pause
popd
exit /b 1
