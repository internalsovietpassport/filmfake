@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul && (start "" pythonw "%~dp0filmfake_gui.py" %* & exit /b)
python "%~dp0filmfake_gui.py" %*
if errorlevel 1 pause
