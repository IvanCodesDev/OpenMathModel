@echo off
setlocal DisableDelayedExpansion
if not defined OMM_DEVICE_SCIENCE goto base
setlocal EnableDelayedExpansion
if "!OMM_DEVICE_SCIENCE!"=="0" goto base
if "!OMM_DEVICE_SCIENCE!"=="1" goto science
if "!OMM_DEVICE_SCIENCE!"=="cuda" goto cuda
echo OMM_DEVICE_SCIENCE must be 0, 1, or cuda 1>&2
exit /b 2

:cuda
setlocal DisableDelayedExpansion
set "UV_PROJECT_ENVIRONMENT=%~dp0.venv-cuda"
"%~dp0bin\uv.exe" run --project "%~dp0." --locked --extra science --extra cuda python -I "%~dp0device.pyz" %*
exit /b %errorlevel%

:science
setlocal DisableDelayedExpansion
set "UV_PROJECT_ENVIRONMENT=%~dp0.venv-science"
"%~dp0bin\uv.exe" run --project "%~dp0." --locked --extra science python -I "%~dp0device.pyz" %*
exit /b %errorlevel%

:base
setlocal DisableDelayedExpansion
set "UV_PROJECT_ENVIRONMENT=%~dp0.venv"
"%~dp0bin\uv.exe" run --project "%~dp0." --locked python -I "%~dp0device.pyz" %*
exit /b %errorlevel%
