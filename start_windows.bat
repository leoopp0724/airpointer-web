@echo off
chcp 65001 > nul
cd /d "%~dp0"
if not exist ".venv" (
    echo 正在建立 Python 虛擬環境並安裝必要套件...
    python -m venv .venv
    .venv\Scripts\pip install -r requirements.txt
)
echo 正在啟動 AirPointer（自動建立外網 QR Code 並開啟控制台）...
.venv\Scripts\python launcher.py %*
pause
