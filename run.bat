@echo off
cd /d "%~dp0"
python noise_pauser.py
if errorlevel 1 pause
