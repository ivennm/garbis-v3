@echo off
rem Started at boot by the "Garbis hearing" scheduled task (SYSTEM). Garbis on mc-server uses this (GARBIS_STT_URL).
set HF_HUB_OFFLINE=1
set STT_PORT=8771
set STT_COMPUTE=int8
cd /d D:\stt
"D:\stt\venv\Scripts\python.exe" stt_server.py >> D:\stt\server.log 2>&1
