@echo off
setlocal
cd /d "%~dp0"
python "%~dp0server.py"
if errorlevel 1 pause
