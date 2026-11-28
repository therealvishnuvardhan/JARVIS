@echo off
rem Double-click to start JARVIS in voice mode. For typing instead: .venv\Scripts\python -m jarvis
cd /d "%~dp0"
title J.A.R.V.I.S.
.venv\Scripts\python -m jarvis --voice %*
pause
