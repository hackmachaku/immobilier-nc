@echo off
title Pipeline Data, Import Multi-Sources, Quality Gate & Export Atomique - Sentinel ImmoNC
echo ============================================================
echo   1/2 SYNCHRONISATION MULTI-PORTAILS + CONTROLE QUALITE AUTO
echo ============================================================
echo.
.venv\Scripts\python.exe main.py --sync-live --audit
if errorlevel 1 (
    echo.
    echo [BLOQUE] La synchronisation ou le Quality Gate a echoue. Export annule (snapshots N-1 conserves).
    pause
    exit /b 2
)
echo.
echo ============================================================
echo   2/2 EXPORT ATOMIQUE STATIQUE (FAIL-CLOSED PUBLISH GUARD)
echo ============================================================
echo.
.venv\Scripts\python.exe export_static_data.py --standalone
if errorlevel 1 (
    echo.
    echo [BLOQUE] Publication bloquee par Publish Guard. Snapshots N-1 conserves.
    pause
    exit /b 2
)
echo.
echo ============================================================
echo   PIPELINE COMPLET VALIDE (Rapport: logs\quality_gate_last.json)
echo ============================================================
pause
