@echo off
rem Opens the web version at http://localhost:8765 (Bluetooth needs localhost or https).
cd /d "%~dp0"
start "" http://localhost:8765/
"%~dp0..\.venv\Scripts\python.exe" -m http.server 8765 --bind 127.0.0.1
