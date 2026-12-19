@echo off
setlocal
cd /d "%~dp0"
set "COMFY_PYTHON=%~dp0runtime\python.exe"
if not exist "%COMFY_PYTHON%" set "COMFY_PYTHON=%~dp0..\ComfyUI-Installs\ComfyUI\standalone-env\python.exe"
if not exist "%COMFY_PYTHON%" set "COMFY_PYTHON=%~d0\Comfy-Desktop\ComfyUI-Installs\ComfyUI\standalone-env\python.exe"
if exist "%COMFY_PYTHON%" (
    "%COMFY_PYTHON%" app.py %*
) else (
    py -3 app.py %*
)
if errorlevel 1 pause
