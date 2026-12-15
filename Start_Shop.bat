@echo off
cd /d "%~dp0"
where py >nul 2>nul && (py server.py & goto :end)
where python >nul 2>nul && (python server.py & goto :end)
echo Python was not found. Install it from python.org and tick "Add Python to PATH".
:end
pause
