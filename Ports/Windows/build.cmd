@echo off
rem Double-click friendly wrapper for build.ps1 (passes through any arguments).
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0build.ps1" %*
if errorlevel 1 pause
