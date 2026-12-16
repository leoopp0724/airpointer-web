#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d ".venv" ]; then
  echo "正在建立 Python 虛擬環境並安裝套件..."
  python3 -m venv .venv
  .venv/bin/pip install -r requirements.txt
fi

echo "正在啟動 AirPointer（自動建立外網 QR Code 並開啟控制台）..."
.venv/bin/python launcher.py "$@"
