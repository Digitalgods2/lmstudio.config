@echo off
rem Start lmstudio.config on Windows. Creates .venv on first run.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  py -3 -m venv .venv 2>nul || python -m venv .venv
)
".venv\Scripts\python.exe" -m lmconfig %*
