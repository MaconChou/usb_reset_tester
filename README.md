# USB Reset 驗證工具 v1.0.0

跨平台（Windows 11 / Linux）USB 驗證 GUI：選擇裝置 → 自動 reset → 偵測是否重新枚舉並可溝通，
每次測試記錄時間與狀態，可設定次數或無限次，並可匯出 logs。僅使用 Python 標準庫（tkinter）。

## 專案內容
| 檔案 | 說明 |
|---|---|
| `usb_reset_tester.py` | 主程式 |
| `build_exe.bat` | Windows 一鍵打包 exe（PyInstaller） |
| `.github/workflows/build-exe.yml` | GitHub Actions 雲端打包 exe |
| `usb-reset-tester.skill` | 給 AI 使用的技能包（見下方說明） |
| `README.md` | 本說明 |

## 執行
```bash
# Linux（需 root；缺 tkinter 時: sudo apt install python3-tk）
sudo -E python3 usb_reset_tester.py

# Windows 11（以系統管理員身分執行）
python usb_reset_tester.py
```

## 打包 exe（Windows）
雙擊 `build_exe.bat`，產物在 `dist\USB_Reset_Tester.exe`（內含 UAC 系統管理員要求）。
也可使用 GitHub Actions：`.github/workflows/build-exe.yml`。

## 設定說明
| 項目 | 說明 |
|---|---|
| Reset 方式 | Windows: IOCTL_USB_HUB_CYCLE_PORT（預設）/ pnputil / Disable-Enable；Linux: USBDEVFS_RESET / authorized |
| 測試次數 / 無限次 | 一組測試的重複次數 |
| 偵測逾時(秒) | reset 指令返回後，等待裝置恢復的上限 |
| 每次間隔(秒) | 上一次結束到下一次 reset 的時間，0.1 秒步進，狀態列顯示倒數 |
| 失敗即停止 | 遇到第一個 FAIL 就停止 |
| 每次測試 reset 次數 / 間隔(ms) | 每個測試週期連續 reset N 次，中間會等裝置重新枚舉 |

## 判定與計時
- **偵測耗時**：reset 指令返回後，到確認裝置恢復為止；reset 指令耗時另列於說明欄。
- 確認恢復的時間點超過逾時，一律判 FAIL。
- 使用 CYCLE_PORT 時，須偵測到 `LastArrivalDate` 更新（真的重新枚舉）才判 PASS。

## Logs
- 測試中自動寫入 `usb_reset_logs/*.csv`（exe 模式下位於 exe 旁）。
- 「匯出 Logs」可另存 CSV 或 TXT。

## AI 技能包：usb-reset-tester.skill
給 Claude 等 AI 助理使用的 skill，安裝後只要對話中提到本專案（USB reset 測試、重新枚舉、
bus reset 寬度、sniffer 看不到 reset、CYCLE_PORT、exe 打包、修改或發佈此專案等），AI 就會自動套用，
不必每次重新說明專案背景。

**內容**
- `SKILL.md`：觸發條件、六條不可退步的規則（PASS 需有重新枚舉證據、計時定義、前置檢查時機、
  exe 路徑與 stdin 問題、批次檔須為 ASCII+CRLF、不承諾作業系統做不到的事）、常見任務、已知限制。
- `references/architecture.md`：程式架構、backend 介面、單次測試流程、v1.0.0 各檔案雜湊。
- `references/hardware-limits.md`：bus reset 寬度由誰決定、多次 reset 的限制、「sniffer 看不到 reset」排查步驟。
- `assets/v1.0.0/`：本版本程式與打包檔的快照。

**安裝**：下載 `usb-reset-tester.skill`，於 Claude 的 Skills 管理頁面上傳（實際選單名稱依版本與組織設定而異）。

**維護**：每次發佈新版本時，需同步更新 skill 內的 `assets/` 快照與 `references/architecture.md` 的雜湊表，
重新打包後再一起 commit，避免 skill 描述的版本與實際程式不一致。

## 已知限制
- 尚未在所有真實硬體組合上實測（Windows CYCLE_PORT、Linux ioctl）。
- 無法調整 bus reset 寬度（由 host / hub 硬體決定）。
- 多次 reset 之間一定會重新枚舉；連續脈衝且不枚舉需要外部可程式化的 USB host 硬體，本專案不含。
- 需要系統管理員 / root 權限；未簽章 exe 可能被 SmartScreen 或防毒軟體警告。
