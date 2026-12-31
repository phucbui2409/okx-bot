@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=python"

"%PY%" --version >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Chua cai Python. Tai tai https://www.python.org/downloads/ ^(tich Add Python to PATH^).
    pause
    exit /b 1
)

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo [!] Da tao file .env tu .env.example.
    echo     Hay dien OKX_API_KEY, OKX_SECRET_KEY, OKX_PASSPHRASE vao .env roi chay lai run.bat.
    notepad ".env"
    pause
    exit /b 0
)

"%PY%" -c "import httpx" >nul 2>nul
if errorlevel 1 (
    echo [*] Dang cai dat httpx...
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Cai dat thu vien that bai.
        pause
        exit /b 1
    )
)

set "PYW=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if not exist "%PYW%" set "PYW=pythonw"

start "" "%PYW%" gui.py
exit /b 0
