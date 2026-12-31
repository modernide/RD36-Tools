@echo off
title RD36 Tools v1.4.3
cd /d "%~dp0"
python -B "%~dp0rd36_tools.py" %*
if errorlevel 1 pause
