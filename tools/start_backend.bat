@echo off
REM Локальный бэкенд Freefield: ComfyUI :8188 -> comfy-api-proxy :8189 -> гейтвей :8001.
REM Нужен запущенным, чтобы newswire мог генерировать обложки (media.image.base_url).
chcp 65001 >nul
cd /d D:\AI\freefield
set PY=python
if exist ".venv\Scripts\python.exe" set PY=.venv\Scripts\python.exe
if not exist "E:\projects\ai-newswire\logs" mkdir "E:\projects\ai-newswire\logs"
"%PY%" tools\local_backend.py serve --port 8001 D:\AI\freefield-comfy -- --lowvram --preview-method auto >> "E:\projects\ai-newswire\logs\backend.log" 2>&1
