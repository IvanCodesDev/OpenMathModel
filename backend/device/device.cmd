@echo off
setlocal DisableDelayedExpansion
set "UV_PROJECT_ENVIRONMENT=%~dp0.venv"
"%~dp0bin\uv.exe" run --project "%~dp0." --locked python -I "%~dp0device.pyz" %*
exit /b %errorlevel%
