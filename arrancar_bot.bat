@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHON=%~dp0venv\Scripts\python.exe"
if exist "%~dp0.venv\Scripts\python.exe" set "PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo [ERROR] Falta venv\Scripts\python.exe. Crea el entorno local de este equipo.
    exit /b 1
)
if /i "%~1"=="--check" goto check
if not "%~1"=="" exit /b 2
if not exist ".env" (
    echo [ERROR] Falta .env local para demo.
    exit /b 1
)
if not exist "trading_bot_session.session" (
    echo [ERROR] Falta la sesion local de Telegram para el arranque desatendido.
    exit /b 1
)
"%PYTHON%" -B main.py
exit /b %errorlevel%

:check
"%PYTHON%" -I -B -c "import sqlite3, dotenv, telethon, MetaTrader5 as mt5; print('SQLite', sqlite3.sqlite_version, 'Telethon', telethon.__version__, 'MT5', mt5.__version__)"
if errorlevel 1 exit /b 1
"%PYTHON%" -B -S -m unittest discover -s tests
if errorlevel 1 exit /b 1
if not exist ".env" (
    echo [ERROR] Falta .env local para demo.
    exit /b 1
)
if not exist "trading_bot_session.session" (
    echo [ERROR] Falta la sesion local de Telegram.
    exit /b 1
)
echo [OK] Comprobaciones locales. No se han validado credenciales, cuenta ni conexiones.
exit /b 0
