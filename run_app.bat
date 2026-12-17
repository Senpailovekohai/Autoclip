@echo off
rem Double-click to start autoclip (web dashboard + Telegram bot). Close this window to stop it.
rem To open the dashboard from your phone on the same Wi-Fi, add --lan below and create web_password.txt.
cd /d "%~dp0"
start "" http://localhost:8000
py -3 app.py
pause
