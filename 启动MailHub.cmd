@echo off
powershell.exe -NoProfile -File "%~dp0local-host\scripts\start_product.ps1"
if errorlevel 1 pause
