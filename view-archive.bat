@echo off
rem Opens the local archive viewer at http://127.0.0.1:8765/
rem The B2 bucket stays private; clicks are redirected to short-lived signed URLs.
setlocal
cd /d "%~dp0"
where python >nul 2>nul || (echo Python was not found on PATH. & pause & exit /b 1)
start "" /min cmd /c "timeout /t 3 /nobreak >nul & start "" http://127.0.0.1:8765/"
python scripts\view_media.py
pause
