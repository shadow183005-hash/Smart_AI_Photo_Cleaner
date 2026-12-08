@echo off
REM Start Smart AI Photo Cleaner (dashboard + phone sync server + scheduler)
cd /d "%~dp0"
if exist venv\Scripts\activate.bat call venv\Scripts\activate.bat
python app.py
pause
