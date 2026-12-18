# USB Reset 驗證工具 v1.0.0

跨平台（Windows 11 / Linux）USB 驗證 GUI：選擇裝置 → 自動 reset → 偵測是否重新枚舉並可溝通，
每次測試記錄時間與狀態，可設定次數或無限次，並可匯出 logs。僅使用 Python 標準庫（tkinter）。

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

## 已知限制
- 尚未在所有真實硬體組合上實測（Windows CYCLE_PORT、Linux ioctl、Pico 韌體）。
- 無法調整 bus reset 寬度（由 host / hub 硬體決定）。
- 多次 reset 之間一定會重新枚舉；若要連續脈衝且不枚舉，請用 `pico_reset_pulser/`。
- 需要系統管理員 / root 權限；未簽章 exe 可能被 SmartScreen 或防毒軟體警告。

## pico_reset_pulser（選配）
Raspberry Pi Pico 產生 SE0 脈衝（N 次、寬度與間隔可調，不枚舉）。接線與用法見 `pico_reset_pulser/main.py` 檔頭，
PC 端：`python pc_pulse.py 3 10 1`（需 `pip install pyserial`）。
