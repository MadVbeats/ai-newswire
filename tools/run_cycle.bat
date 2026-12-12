@echo off
REM Один цикл пайплайна: сбор -> фильтры -> Gemini -> очередь -> публикация по бюджету.
REM Логи в logs\cycle.log; состояние в state\state.json.
chcp 65001 >nul
cd /d E:\projects\ai-newswire
set PY=python
if exist ".venv\Scripts\python.exe" set PY=.venv\Scripts\python.exe
if not exist "logs" mkdir logs
echo ==== %date% %time% ==== >> "logs\cycle.log"
"%PY%" -m newswire run >> "logs\cycle.log" 2>&1
