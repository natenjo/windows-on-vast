@echo off
python "%~dp0gaming.py" ssh
if errorlevel 1 pause
