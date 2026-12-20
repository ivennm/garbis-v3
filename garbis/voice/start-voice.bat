@echo off
rem Started at boot by the "Garbis voice" scheduled task (SYSTEM). Garbis on mc-server uses this (locked-in voice).
rem Offline on purpose: the model is in D:\voice\models, so the voice never changes on its own.
set HF_HUB_OFFLINE=1
set HF_HOME=D:\voice\hf
set VOICE_PORT=8770
set VOICE_STEPS=16
set VOICE_HALF=1
cd /d D:\voice
"D:\voice\venv\Scripts\python.exe" voice_server.py >> D:\voice\server.log 2>&1
