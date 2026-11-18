@echo off
REM Starts the Daedalus multi-agent system: three separate processes in three windows.
REM Usage: run_daedalus.cmd [minutes]     (default 60). Set GROQ_API_KEY in this window first,
REM or keep it in the git-ignored .env file.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Create the venv first: py -3.11 -m venv .venv ^&^& .venv\Scripts\activate ^&^& python -m pip install -r requirements.txt
  exit /b 1
)
set MINUTES=%1
if "%MINUTES%"=="" set MINUTES=60
start "Daedalus MINER (A2A :9101)"  cmd /k ".venv\Scripts\activate && python -m daedalus.agents.miner --port 9101"
start "Daedalus TRADER (A2A :9102)" cmd /k ".venv\Scripts\activate && python -m daedalus.agents.trader --port 9102"
timeout /t 6 /nobreak > nul
start "Daedalus COORDINATOR" cmd /k ".venv\Scripts\activate && python -m daedalus.agents.coordinator --max-minutes %MINUTES%"
start "Daedalus LOG" cmd /k ".venv\Scripts\activate && python -m daedalus.show_log --follow --only a2a,mcp.action,decision,recovery,coordinator"
