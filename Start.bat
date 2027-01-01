@echo off
setlocal
cd /d "%~dp0"
set "APP_PYTHON=%~dp0runtime\python.exe"
if not exist "%APP_PYTHON%" set "APP_PYTHON=%~dp0..\ComfyUI-Installs\ComfyUI\standalone-env\python.exe"
if not exist "%APP_PYTHON%" set "APP_PYTHON=%~d0\Comfy-Desktop\ComfyUI-Installs\ComfyUI\standalone-env\python.exe"
if exist "%APP_PYTHON%" (
    "%APP_PYTHON%" -X utf8 app.py %*
) else (
    py -3 -X utf8 app.py %*
)
if errorlevel 1 pause
