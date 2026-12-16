# AirPointer — 多機雷射筆圈重點與螢幕觸控網站

讓多支手機透過**內建相機掃描 QR Code** 打開網頁（免裝任何 App），即可同時：
1. **🔴 雷射筆 / 🖍️ 圈重點模式**：所有人的雷射光點與手繪圈選直接浮現在你的電腦螢幕上方（透明點擊穿透層，不影響原本電腦操作），多人同時畫也不互搶滑鼠。
2. **👆 觸控電腦模式**：可切換「**🔒 鎖定特定視窗**（安全限制只能看與操作指定檔案或網頁）」或「**🖥️ 整個螢幕畫面**」，並提供防止搶游標的拖曳鎖定與主持人權限管理。

---

## 快速啟動（在你的 Windows / Mac / Linux 電腦上執行）

### 方式一：一鍵啟動腳本
* **Windows**：雙擊 `start_windows.bat`（會自動安裝套件並打開電腦控制台）
* **macOS / Linux**：
  ```bash
  chmod +x start_mac_linux.sh
  ./start_mac_linux.sh
  ```

### 方式二：手動指令
```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows 用 .venv\Scripts\activate
pip install -r requirements.txt
python server.py
```

啟動後，用電腦瀏覽器打開控制台：`http://127.0.0.1:8765/host`

---

## QR Code 要用什麼掃？

**直接用手機內建的「相機」App 掃描即可！**
* iPhone / Android 手機連上跟電腦**同一個 Wi-Fi**，打開手機「相機」對準電腦控制台顯示的 QR Code，點一下跳出的網址就會用手機瀏覽器打開網站，完全不用裝 App（也可用 LINE 內建掃碼）。
* 如果需要讓**不同地點（外網）**的手機也能掃碼連進來：在電腦跑 `cloudflared tunnel --url http://127.0.0.1:8765`，把產生的 `https://...trycloudflare.com` 貼到控制台的「外網穿透網址」欄位並設定 PIN 碼，QR Code 會自動更新！

---

## 各系統權限注意事項
* **macOS**：首次執行若畫面全黑或無法點擊，請至「系統設定 → 隱私權與安全性」開啟終端機（或 Python）的 **「螢幕錄製」** 與 **「輔助使用」** 權限。
* **Windows**：若防火牆詢問是否允許 Python 存取私人/公用網路，請勾選允許，同 Wi-Fi 的手機才連得進來。
