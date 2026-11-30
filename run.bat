@echo off
rem Double-click launcher for Windows; runs run.ps1 without changing the execution policy globally.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" %*
if errorlevel 1 pause
