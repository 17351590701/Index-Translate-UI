@echo off
cd /d "%~dp0"
where python >nul 2>nul
if %errorlevel%==0 (
  python subtitle_gui.py %*
) else (
  py -3 subtitle_gui.py %*
)
pause
