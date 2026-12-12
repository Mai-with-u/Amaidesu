@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0.."

where python >nul 2>&1
if %errorlevel%==0 (
  python "%~dp0serve_countdown_widget.py" %*
  goto :after_run
)

where py >nul 2>&1
if %errorlevel%==0 (
  py -3 "%~dp0serve_countdown_widget.py" %*
  goto :after_run
)

where uv >nul 2>&1
if %errorlevel%==0 (
  uv run python "%~dp0serve_countdown_widget.py" %*
  goto :after_run
)

echo Python 3 or uv not found in PATH.
pause
exit /b 1

:after_run
if not %errorlevel%==0 (
  echo.
  pause
)
endlocal
