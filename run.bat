@echo off
chcp 65001 >nul
cd /d "%~dp0"
python qimao_gui.py
pause
