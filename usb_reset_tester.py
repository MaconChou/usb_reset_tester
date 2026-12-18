#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
USB Reset / Enumeration 驗證工具 (Windows 11 + Linux)

功能
  1. 選擇 USB 裝置 -> 自動對該裝置下 reset -> 偵測是否重新被系統辨識 (enumeration)
  2. 每次都記錄時間 / 狀態 / 耗時，可設定測試次數或無限次
  3. 可匯出 logs (CSV / TXT)，測試過程同時自動寫入 usb_reset_logs/ 資料夾

只使用 Python 標準庫 (tkinter)，不需額外安裝套件。
  - Linux  : 需要 root (sudo -E python3 usb_reset_tester.py)，或已設定 udev 權限
             Reset 方式: USBDEVFS_RESET ioctl / authorized 開關
  - Windows: 需要「以系統管理員身分執行」
             Reset 方式: pnputil /restart-device / Disable-PnpDevice + Enable-PnpDevice
"""

import csv
import json
import os
import platform
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

__version__ = "1.0.0"

IS_WIN = platform.system() == "Windows"
IS_LINUX = platform.system() == "Linux"
APP_TITLE = f"USB Reset 驗證工具 v{__version__}"
_BASE_DIR = (os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
             else os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(_BASE_DIR, "usb_reset_logs")


# ----------------------------------------------------------------------------
# 權限檢查
# ----------------------------------------------------------------------------
def is_admin():
    try:
        if IS_WIN:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        return os.geteuid() == 0
    except Exception:
        return False


# ----------------------------------------------------------------------------
# Backend: Linux
# ----------------------------------------------------------------------------
class LinuxBackend:
    SYSFS = "/sys/bus/usb/devices"
    USBDEVFS_RESET = 0x5514  # _IO('U', 20)
    METHODS = ["ioctl (USBDEVFS_RESET)", "authorized 開關 (模擬拔插)"]

    @staticmethod
    def _read(path, default=""):
        try:
            with open(path, "r", errors="ignore") as f:
                return f.read().strip()
        except Exception:
            return default

    def list_devices(self):
        devs = []
        if not os.path.isdir(self.SYSFS):
            return devs
        for name in sorted(os.listdir(self.SYSFS)):
            if ":" in name or name.startswith("usb"):   # 跳過 interface 與 root hub
                continue
            p = os.path.join(self.SYSFS, name)
            vid = self._read(os.path.join(p, "idVendor"))
            pid = self._read(os.path.join(p, "idProduct"))
            if not vid:
                continue
            prod = self._read(os.path.join(p, "product"), "(unknown)")
            manu = self._read(os.path.join(p, "manufacturer"))
            serial = self._read(os.path.join(p, "serial"))
            busnum = int(self._read(os.path.join(p, "busnum"), "0") or 0)
            devnum = int(self._read(os.path.join(p, "devnum"), "0") or 0)
            devs.append({
                "id": name, "vid": vid, "pid": pid, "name": prod,
                "manufacturer": manu, "serial": serial,
                "busnum": busnum, "devnum": devnum,
                "label": f"[{name}] {vid}:{pid}  {manu} {prod}".replace("  ", " ").strip(),
            })
        return devs

    def find(self, dev_id):
        for d in self.list_devices():
            if d["id"] == dev_id:
                return d
        return None

    def is_ready(self, dev, ref):
        """裝置存在、VID/PID(與序號)一致、已 configured、descriptor 可讀 => 能溝通"""
        cur = self.find(dev["id"])
        if not cur:
            return False, "裝置不存在"
        if cur["vid"] != ref["vid"] or cur["pid"] != ref["pid"]:
            return False, f"VID:PID 改變 {cur['vid']}:{cur['pid']}"
        if ref["serial"] and cur["serial"] != ref["serial"]:
            return False, "序號不一致"
        p = os.path.join(self.SYSFS, dev["id"])
        if not self._read(os.path.join(p, "bConfigurationValue")):
            return False, "尚未 configured"
        try:
            with open(os.path.join(p, "descriptors"), "rb") as f:
                if len(f.read(18)) < 18:
                    return False, "descriptor 讀取不完整"
        except Exception as e:
            return False, f"descriptor 讀取失敗: {e}"
        return True, f"devnum={cur['devnum']}"

    def reset(self, dev, method_idx):
        cur = self.find(dev["id"])
        if not cur:
            return False, "reset 前找不到裝置"
        try:
            if method_idx == 0:
                import fcntl
                path = f"/dev/bus/usb/{cur['busnum']:03d}/{cur['devnum']:03d}"
                fd = os.open(path, os.O_WRONLY)
                try:
                    fcntl.ioctl(fd, self.USBDEVFS_RESET, 0)
                finally:
                    os.close(fd)
            else:
                auth = os.path.join(self.SYSFS, dev["id"], "authorized")
                with open(auth, "w") as f:
                    f.write("0")
                time.sleep(0.5)
                with open(auth, "w") as f:
                    f.write("1")
            return True, "reset 指令已送出"
        except PermissionError:
            return False, "權限不足 (請用 sudo 執行)"
        except Exception as e:
            return False, f"reset 失敗: {e}"


# ----------------------------------------------------------------------------
# Backend: Windows (PowerShell + pnputil)
# ----------------------------------------------------------------------------
class WindowsBackend:
    METHODS = ["IOCTL_USB_HUB_CYCLE_PORT (port cycle, 會重新枚舉並產生 bus reset)",
               "pnputil /restart-device (僅重啟 driver)",
               "Disable/Enable-PnpDevice (僅重啟 driver)"]
    CREATE_NO_WINDOW = 0x08000000
    IOCTL_USB_HUB_CYCLE_PORT = 0x220444   # CTL_CODE(FILE_DEVICE_USB, 273, BUFFERED, ANY)

    last_arrival = None

    def snapshot(self, dev_id):
        """一次 PowerShell 呼叫取得 Status / ErrorCode / LastArrivalDate"""
        esc = dev_id.replace("'", "''")
        script = (
            f"$d=Get-PnpDevice -InstanceId '{esc}' -ErrorAction SilentlyContinue | "
            "Select-Object -First 1;"
            "if($d -and $d.Present){"
            f"$a=(Get-PnpDeviceProperty -InstanceId '{esc}' "
            "-KeyName 'DEVPKEY_Device_LastArrivalDate' -ErrorAction SilentlyContinue).Data;"
            "[pscustomobject]@{Status=$d.Status;Err=$d.ConfigManagerErrorCode;"
            "Arrival=$(if($a){$a.ToString('o')}else{''})} | ConvertTo-Json -Compress}")
        try:
            rc, out, _ = self._ps(script)
            return json.loads(out) if out else None
        except Exception:
            return None

    def evidence_required(self, method_idx):
        return method_idx == 0      # CYCLE_PORT 必須造成重新枚舉才算成功

    def _cycle_port(self, iid):
        """對裝置所在的 hub port 下 IOCTL_USB_HUB_CYCLE_PORT (Win8+，需系統管理員)"""
        import ctypes
        from ctypes import wintypes as wt
        cfg = ctypes.WinDLL("cfgmgr32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class GUID(ctypes.Structure):
            _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16),
                        ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]

        class CYCLE(ctypes.Structure):
            _fields_ = [("ConnectionIndex", ctypes.c_uint32),
                        ("StatusReturned", ctypes.c_uint32)]

        hub_guid = GUID(0xF18A0E88, 0xC30C, 0x11D0,
                        (ctypes.c_ubyte * 8)(0x88, 0x15, 0x00, 0xA0, 0xC9, 0x06, 0xBE, 0xD8))

        devinst = wt.DWORD()
        if cfg.CM_Locate_DevNodeW(ctypes.byref(devinst), iid, 0) != 0:
            return False, "CM_Locate_DevNode 失敗"
        # 取 port 編號: LocationInformation 形如 "Port_#0004.Hub_#0014"
        buf = ctypes.create_unicode_buffer(256)
        ln = wt.ULONG(ctypes.sizeof(buf))
        if cfg.CM_Get_DevNode_Registry_PropertyW(devinst, 0x0E, None, buf,
                                                 ctypes.byref(ln), 0) != 0:
            return False, "讀取 Location 失敗"
        m = re.match(r"Port_#(\d+)", buf.value)
        if not m:
            return False, f"無法解析 port: {buf.value}"
        port = int(m.group(1))
        # 上層 hub
        parent = wt.DWORD()
        if cfg.CM_Get_Parent(ctypes.byref(parent), devinst, 0) != 0:
            return False, "找不到上層 hub"
        pid = ctypes.create_unicode_buffer(512)
        cfg.CM_Get_Device_IDW(parent, pid, 512, 0)
        size = wt.ULONG()
        if cfg.CM_Get_Device_Interface_List_SizeW(ctypes.byref(size), ctypes.byref(hub_guid),
                                                  pid, 0) != 0 or size.value <= 1:
            return False, "找不到 hub device interface"
        lst = ctypes.create_unicode_buffer(size.value)
        cfg.CM_Get_Device_Interface_ListW(ctypes.byref(hub_guid), pid, lst, size, 0)
        hub_path = lst.value

        k32.CreateFileW.restype = ctypes.c_void_p
        k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                                    wt.DWORD, wt.DWORD, ctypes.c_void_p]
        k32.DeviceIoControl.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                        ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
                                        ctypes.c_void_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.CreateFileW(hub_path, 0x40000000, 2, None, 3, 0, None)
        if h is None or h == ctypes.c_void_p(-1).value:
            return False, f"開啟 hub 失敗 (err={ctypes.get_last_error()}，請用系統管理員執行)"
        try:
            params = CYCLE(port, 0)
            ret = wt.DWORD()
            ok = k32.DeviceIoControl(h, self.IOCTL_USB_HUB_CYCLE_PORT,
                                     ctypes.byref(params), ctypes.sizeof(params),
                                     ctypes.byref(params), ctypes.sizeof(params),
                                     ctypes.byref(ret), None)
            if not ok:
                return False, f"CYCLE_PORT 失敗 (err={ctypes.get_last_error()})"
        finally:
            k32.CloseHandle(h)
        return True, f"已對 hub port #{port} 下 CYCLE_PORT"

    def _ps(self, script, timeout=60):
        full = "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-Command", full],
            capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
            creationflags=self.CREATE_NO_WINDOW)
        out = r.stdout.decode("utf-8", errors="ignore").strip()
        err = r.stderr.decode("utf-8", errors="ignore").strip()
        return r.returncode, out, err

    def list_devices(self):
        script = (
            "Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\\VID_*' "
            "-and $_.InstanceId -notlike '*&MI_*' } | "
            "Select-Object InstanceId,FriendlyName,Class,Status,ConfigManagerErrorCode | "
            "ConvertTo-Json -Compress"
        )
        try:
            rc, out, _ = self._ps(script)
        except Exception:
            return []
        if not out:
            return []
        try:
            data = json.loads(out)
        except Exception:
            return []
        if isinstance(data, dict):
            data = [data]
        devs = []
        for it in data:
            iid = it.get("InstanceId", "")
            m = re.search(r"VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})", iid)
            vid, pid = (m.group(1).lower(), m.group(2).lower()) if m else ("????", "????")
            name = it.get("FriendlyName") or it.get("Class") or "(unknown)"
            devs.append({
                "id": iid, "vid": vid, "pid": pid, "name": name,
                "status": it.get("Status"), "err": it.get("ConfigManagerErrorCode"),
                "label": f"{vid}:{pid}  {name}  <{iid}>",
            })
        return devs

    def find(self, dev_id):
        return {"id": dev_id} if self.snapshot(dev_id) else None

    def is_ready(self, dev, ref):
        sn = self.snapshot(dev["id"])
        if not sn:
            return False, "裝置不存在"
        self.last_arrival = sn.get("Arrival") or None
        if sn.get("Status") != "OK" or sn.get("Err") not in (0, None):
            return False, f"狀態異常 Status={sn.get('Status')} ErrorCode={sn.get('Err')}"
        return True, "Status=OK, ErrorCode=0"

    def reset(self, dev, method_idx):
        iid = dev["id"]
        try:
            if method_idx == 0:
                return self._cycle_port(iid)
            if method_idx == 1:
                r = subprocess.run(["pnputil", "/restart-device", iid],
                                   capture_output=True, timeout=60, stdin=subprocess.DEVNULL,
                                   creationflags=self.CREATE_NO_WINDOW)
                out = (r.stdout + r.stderr).decode("utf-8", errors="ignore").strip()
                if r.returncode not in (0, 3010):   # 3010 = 需重開機但裝置已重啟
                    if "denied" in out.lower() or "拒絕" in out:
                        return False, "權限不足 (請以系統管理員執行)"
                    return False, f"pnputil 失敗(rc={r.returncode}): {out[:120]}"
            else:
                esc = iid.replace("'", "''")
                rc, out, err = self._ps(
                    f"Disable-PnpDevice -InstanceId '{esc}' -Confirm:$false -ErrorAction Stop;"
                    f"Start-Sleep -Milliseconds 500;"
                    f"Enable-PnpDevice -InstanceId '{esc}' -Confirm:$false -ErrorAction Stop")
                if rc != 0:
                    return False, f"PnP 失敗: {(err or out)[:120]}"
            return True, "reset 指令已送出"
        except Exception as e:
            return False, f"reset 失敗: {e}"


def make_backend():
    if IS_WIN:
        return WindowsBackend()
    if IS_LINUX:
        return LinuxBackend()
    raise RuntimeError("僅支援 Windows / Linux")


# ----------------------------------------------------------------------------
# 單次測試流程
# ----------------------------------------------------------------------------
def prepare_cycle(be, dev):
    """reset 之前的檢查 (耗時的部分)。在『間隔等待期間』先做完，間隔一到就能立刻 reset。
    回傳 (ref, ev0, err)"""
    ref = be.find(dev["id"])
    if not ref:
        return None, None, "測試前裝置不存在"
    ok, why = be.is_ready(dev, ref)
    if not ok:
        return None, None, f"測試前裝置狀態異常: {why}"
    ev0 = getattr(be, "last_arrival", None)
    return ref, ev0, None


def _wait_ready(be, dev, ref, timeout_s, stop_evt, changed_from, t_start):
    """等裝置恢復。changed_from 不為 None 時，另需 LastArrivalDate 與其不同(確定真的重新枚舉)"""
    why = "逾時"
    while time.time() - t_start < timeout_s:
        if stop_evt.is_set():
            return False, "使用者中止"
        ready, why = be.is_ready(dev, ref)
        if time.time() - t_start > timeout_s:
            return False, f"確認恢復時已超過逾時 {timeout_s}s"
        if ready:
            ev = getattr(be, "last_arrival", None)
            if changed_from is None or (ev is not None and ev != changed_from):
                return True, why
            why += " (尚未偵測到重新arrival)"
        time.sleep(0.2)
    return False, f"逾時 {timeout_s}s 未恢復: {why}"


def run_one_cycle(be, dev, method_idx, timeout_s, stop_evt, prep, reset_n=1, gap_ms=0.0):
    """回傳 (ok, detail, elapsed_sec)。

    一次測試 = 連續下 reset_n 次 reset (每次之間等裝置恢復 + gap_ms)。
    計時定義:
      reset 指令耗時 = 所有 reset 指令本身所花時間的總和 (寫在說明欄)
      偵測耗時       = 『最後一次』reset 指令返回後，到確認裝置恢復為止 (耗時欄位)
      逾時只計算偵測耗時；確認恢復的時間點若超過逾時，一律視為逾時(FAIL)
    """
    ref, ev0, err = prep
    if err:
        return False, err, 0.0

    need_ev = ev0 is not None and getattr(be, "evidence_required", lambda i: False)(method_idx)
    tag = f" | reset x{reset_n}" if reset_n > 1 else ""
    reset_total = 0.0
    base_ev = ev0                       # 目前這一次 reset 之前的 arrival 時間
    t1 = time.time()

    for k in range(1, reset_n + 1):
        tr = time.time()
        ok, msg = be.reset(dev, method_idx)
        t1 = time.time()
        reset_total += t1 - tr
        if not ok:
            return False, f"第 {k}/{reset_n} 次 reset 失敗: {msg}", t1 - tr
        time.sleep(0.2)
        if k < reset_n:                  # 中間的 reset: 等裝置恢復並重新枚舉，再下一次
            good, why = _wait_ready(be, dev, ref, timeout_s, stop_evt,
                                    base_ev if need_ev else None, t1)
            if not good:
                return False, f"第 {k}/{reset_n} 次 reset 後: {why}", time.time() - t1
            base_ev = getattr(be, "last_arrival", None)
            if gap_ms > 0 and stop_evt.wait(gap_ms / 1000.0):
                return False, "使用者中止", 0.0

    gone = False
    late = False
    last_why = ""
    while time.time() - t1 < timeout_s:
        if stop_evt.is_set():
            return False, "使用者中止", time.time() - t1
        ready, last_why = be.is_ready(dev, ref)
        detect_s = time.time() - t1
        if ready:
            if detect_s > timeout_s:          # 查詢本身跑超過逾時 -> 不算
                late = True
                break
            ev1 = getattr(be, "last_arrival", None)
            rearrived = base_ev is not None and ev1 is not None and ev1 != base_ev
            if need_ev and not rearrived:
                last_why += " (尚未偵測到重新arrival)"
                time.sleep(0.2)
                continue
            note = "觀察到裝置消失後重新出現" if gone else "裝置重新枚舉完成"
            extra = ""
            if base_ev is not None:
                extra = (" | 已確認重新arrival(LastArrivalDate已更新)" if rearrived
                         else " | 未偵測到重新arrival(bus上可能沒有reset)")
            return True, (f"{note} ({last_why}) | reset指令耗時 {reset_total:.2f}s"
                          f"{tag}{extra}"), detect_s
        gone = gone or ("不存在" in last_why)
        time.sleep(0.2)

    detect_s = time.time() - t1
    if late:
        return False, (f"逾時 {timeout_s}s: 裝置在 {detect_s:.1f}s 才確認恢復 "
                       f"| reset指令耗時 {reset_total:.2f}s{tag}"), detect_s
    if need_ev and "尚未偵測到重新arrival" in last_why:
        return False, (f"reset 指令成功但裝置未重新枚舉 (LastArrivalDate 未變) "
                       f"| reset指令耗時 {reset_total:.2f}s{tag}"), detect_s
    return False, (f"逾時 {timeout_s}s 未恢復: {last_why} "
                   f"| reset指令耗時 {reset_total:.2f}s{tag}"), detect_s


# ----------------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1000x640")
        self.minsize(820, 520)

        self.be = make_backend()
        self.devices = []
        self.rows = []                  # 所有 log 紀錄
        self.q = queue.Queue()
        self.stop_evt = threading.Event()
        self.worker = None
        self.pass_n = self.fail_n = 0
        self.log_fp = None

        self._build_ui()
        self.refresh_devices()
        self.after(100, self._poll_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        if not is_admin():
            self._status("⚠ 未以系統管理員/root 執行，reset 可能會因權限不足而失敗")

    # ---- UI ----
    def _build_ui(self):
        pad = {"padx": 6, "pady": 4}

        f1 = ttk.LabelFrame(self, text="1. 選擇 USB 裝置")
        f1.pack(fill="x", **pad)
        self.cmb = ttk.Combobox(f1, state="readonly", width=100)
        self.cmb.pack(side="left", fill="x", expand=True, **pad)
        ttk.Button(f1, text="重新整理", command=self.refresh_devices).pack(side="left", **pad)

        f2 = ttk.LabelFrame(self, text="2. 測試設定")
        f2.pack(fill="x", **pad)

        ttk.Label(f2, text="Reset 方式:").grid(row=0, column=0, sticky="e", **pad)
        self.cmb_method = ttk.Combobox(f2, state="readonly", values=self.be.METHODS, width=30)
        self.cmb_method.current(0)
        self.cmb_method.grid(row=0, column=1, sticky="w", **pad)

        ttk.Label(f2, text="測試次數:").grid(row=0, column=2, sticky="e", **pad)
        self.var_count = tk.StringVar(value="10")
        self.spn_count = ttk.Spinbox(f2, from_=1, to=1000000, textvariable=self.var_count, width=8)
        self.spn_count.grid(row=0, column=3, sticky="w", **pad)

        self.var_inf = tk.BooleanVar(value=False)
        ttk.Checkbutton(f2, text="無限次", variable=self.var_inf,
                        command=self._toggle_inf).grid(row=0, column=4, sticky="w", **pad)

        ttk.Label(f2, text="偵測逾時(秒):").grid(row=1, column=0, sticky="e", **pad)
        self.var_timeout = tk.StringVar(value="15")
        ttk.Spinbox(f2, from_=1, to=300, textvariable=self.var_timeout, width=8)\
            .grid(row=1, column=1, sticky="w", **pad)

        ttk.Label(f2, text="每次間隔(秒):").grid(row=1, column=2, sticky="e", **pad)
        self.var_interval = tk.StringVar(value="2")
        ttk.Spinbox(f2, from_=0, to=3600, increment=0.1, format="%.1f",
                    textvariable=self.var_interval, width=8)\
            .grid(row=1, column=3, sticky="w", **pad)

        self.var_stop_fail = tk.BooleanVar(value=False)
        ttk.Checkbutton(f2, text="失敗即停止", variable=self.var_stop_fail)\
            .grid(row=1, column=4, sticky="w", **pad)

        ttk.Label(f2, text="每次測試 reset 次數:").grid(row=2, column=0, sticky="e", **pad)
        self.var_rn = tk.StringVar(value="1")
        ttk.Spinbox(f2, from_=1, to=100, textvariable=self.var_rn, width=8)\
            .grid(row=2, column=1, sticky="w", **pad)

        ttk.Label(f2, text="reset 之間間隔(ms):").grid(row=2, column=2, sticky="e", **pad)
        self.var_gap = tk.StringVar(value="0")
        ttk.Spinbox(f2, from_=0, to=60000, increment=10, textvariable=self.var_gap, width=8)\
            .grid(row=2, column=3, sticky="w", **pad)

        f3 = ttk.Frame(self)
        f3.pack(fill="x", **pad)
        self.btn_start = ttk.Button(f3, text="▶ 開始測試", command=self.start)
        self.btn_start.pack(side="left", **pad)
        self.btn_stop = ttk.Button(f3, text="■ 停止", command=self.stop, state="disabled")
        self.btn_stop.pack(side="left", **pad)
        ttk.Button(f3, text="匯出 Logs", command=self.export_logs).pack(side="left", **pad)
        ttk.Button(f3, text="清除畫面", command=self.clear_view).pack(side="left", **pad)
        ttk.Button(f3, text="開啟 Log 資料夾", command=self.open_log_dir).pack(side="left", **pad)

        self.lbl_stat = ttk.Label(f3, text="Total: 0   PASS: 0   FAIL: 0", font=("", 11, "bold"))
        self.lbl_stat.pack(side="right", **pad)

        f4 = ttk.LabelFrame(self, text="3. 測試記錄")
        f4.pack(fill="both", expand=True, **pad)
        cols = ("idx", "time", "result", "elapsed", "detail")
        self.tree = ttk.Treeview(f4, columns=cols, show="headings")
        for c, t, w in (("idx", "#", 60), ("time", "時間", 170), ("result", "狀態", 80),
                        ("elapsed", "偵測耗時(s)", 90), ("detail", "說明", 560)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w" if c == "detail" else "center")
        sb = ttk.Scrollbar(f4, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("PASS", foreground="#0a7d2c")
        self.tree.tag_configure("FAIL", foreground="#c0392b")
        self.tree.tag_configure("INFO", foreground="#555555")

        self.status = ttk.Label(self, text="就緒", relief="sunken", anchor="w")
        self.status.pack(fill="x", side="bottom")

    def _toggle_inf(self):
        self.spn_count.configure(state="disabled" if self.var_inf.get() else "normal")

    def _status(self, text):
        self.status.configure(text=text)

    # ---- 裝置 ----
    def refresh_devices(self):
        self._status("掃描 USB 裝置中...")
        self.update_idletasks()
        self.devices = self.be.list_devices()
        self.cmb["values"] = [d["label"] for d in self.devices]
        if self.devices:
            self.cmb.current(0)
        else:
            self.cmb.set("")
        self._status(f"找到 {len(self.devices)} 個 USB 裝置")

    # ---- 控制 ----
    def start(self):
        idx = self.cmb.current()
        if idx < 0:
            messagebox.showwarning(APP_TITLE, "請先選擇 USB 裝置")
            return
        try:
            count = None if self.var_inf.get() else int(self.var_count.get())
            timeout = float(self.var_timeout.get())
            interval = float(self.var_interval.get())
            reset_n = int(self.var_rn.get())
            gap_ms = float(self.var_gap.get())
            if ((count is not None and count < 1) or timeout <= 0 or interval < 0
                    or reset_n < 1 or gap_ms < 0):
                raise ValueError
        except ValueError:
            messagebox.showwarning(APP_TITLE, "請檢查測試次數 / 逾時 / 間隔 的數值")
            return

        dev = self.devices[idx]
        method_idx = self.cmb_method.current()
        self.stop_evt.clear()
        self.pass_n = self.fail_n = 0
        self._update_stat()
        self._open_log_file(dev)
        self._add_row("INFO", "-", f"[v{__version__}] 開始測試: {dev['label']} | 方式={self.cmb_method.get()} | "
                                   f"次數={'無限' if count is None else count} | "
                                   f"每次reset x{reset_n}, 間隔 {gap_ms:g}ms", 0.0)

        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.worker = threading.Thread(
            target=self._worker, daemon=True,
            args=(dev, method_idx, count, timeout, interval, self.var_stop_fail.get(),
                  reset_n, gap_ms))
        self.worker.start()

    def stop(self):
        self.stop_evt.set()
        self._status("停止中...")

    def _worker(self, dev, method_idx, count, timeout, interval, stop_on_fail,
                reset_n=1, gap_ms=0.0):
        n = 0
        self.q.put(("status", "準備中..."))
        prep = prepare_cycle(self.be, dev)
        while not self.stop_evt.is_set():
            n += 1
            if count is not None and n > count:
                break
            self.q.put(("status", f"第 {n} 次測試中..."))
            ok, detail, elapsed = run_one_cycle(self.be, dev, method_idx, timeout,
                                                self.stop_evt, prep, reset_n, gap_ms)
            if self.stop_evt.is_set() and detail == "使用者中止":
                n -= 1
                break
            self.q.put(("row", n, "PASS" if ok else "FAIL", detail, elapsed))
            if (not ok and stop_on_fail) or (count is not None and n >= count):
                break

            # 間隔從「本次結束」起算；下一次的前置檢查在等待期間先做完，
            # 時間一到立刻 reset (不會再額外多等 PowerShell 的時間)
            deadline = time.time() + interval
            prep = prepare_cycle(self.be, dev)
            stopped = False
            while True:
                remain = deadline - time.time()
                if remain <= 0:
                    break
                self.q.put(("status", f"下一次測試倒數 {remain:.1f} 秒 (已完成 {n} 次)"))
                if self.stop_evt.wait(min(0.1, remain)):
                    stopped = True
                    break
            if stopped:
                break
        self.q.put(("done",))

    def _poll_queue(self):
        try:
            while True:
                m = self.q.get_nowait()
                if m[0] == "row":
                    _, n, res, detail, el = m
                    self._add_row(res, n, detail, el)
                    if res == "PASS":
                        self.pass_n += 1
                    else:
                        self.fail_n += 1
                    self._update_stat()
                elif m[0] == "status":
                    self._status(m[1])
                elif m[0] == "done":
                    self._add_row("INFO", "-",
                                  f"測試結束  PASS={self.pass_n}  FAIL={self.fail_n}", 0.0)
                    self.btn_start.configure(state="normal")
                    self.btn_stop.configure(state="disabled")
                    self._status("測試結束")
                    self._close_log_file()
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    # ---- Log ----
    def _add_row(self, result, idx, detail, elapsed):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        row = {"index": idx, "time": ts, "result": result,
               "elapsed_s": f"{elapsed:.2f}", "detail": detail}
        self.rows.append(row)
        iid = self.tree.insert("", "end", values=(idx, ts, result, row["elapsed_s"], detail),
                               tags=(result,))
        self.tree.see(iid)
        if self.log_fp:
            try:
                csv.writer(self.log_fp).writerow(
                    [row["index"], row["time"], row["result"], row["elapsed_s"], row["detail"]])
                self.log_fp.flush()
            except Exception:
                pass

    def _update_stat(self):
        total = self.pass_n + self.fail_n
        self.lbl_stat.configure(text=f"Total: {total}   PASS: {self.pass_n}   FAIL: {self.fail_n}")

    def _open_log_file(self, dev):
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            name = f"usb_{dev['vid']}_{dev['pid']}_{datetime.now():%Y%m%d_%H%M%S}.csv"
            self.log_fp = open(os.path.join(LOG_DIR, name), "w", newline="", encoding="utf-8-sig")
            csv.writer(self.log_fp).writerow(["index", "time", "result", "elapsed_s", "detail"])
        except Exception as e:
            self.log_fp = None
            self._status(f"無法建立 log 檔: {e}")

    def _close_log_file(self):
        if self.log_fp:
            try:
                self.log_fp.close()
            except Exception:
                pass
            self.log_fp = None

    def export_logs(self):
        if not self.rows:
            messagebox.showinfo(APP_TITLE, "目前沒有可匯出的記錄")
            return
        path = filedialog.asksaveasfilename(
            title="匯出 Logs", defaultextension=".csv",
            initialfile=f"usb_reset_log_{datetime.now():%Y%m%d_%H%M%S}.csv",
            filetypes=[("CSV", "*.csv"), ("Text", "*.txt")])
        if not path:
            return
        try:
            if path.lower().endswith(".txt"):
                with open(path, "w", encoding="utf-8") as f:
                    for r in self.rows:
                        f.write(f"[{r['time']}] #{r['index']} {r['result']} "
                                f"({r['elapsed_s']}s) {r['detail']}\n")
            else:
                with open(path, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.DictWriter(f, fieldnames=["index", "time", "result",
                                                      "elapsed_s", "detail"])
                    w.writeheader()
                    w.writerows(self.rows)
            messagebox.showinfo(APP_TITLE, f"已匯出:\n{path}")
        except Exception as e:
            messagebox.showerror(APP_TITLE, f"匯出失敗: {e}")

    def clear_view(self):
        if self.worker and self.worker.is_alive():
            messagebox.showinfo(APP_TITLE, "測試進行中，無法清除")
            return
        self.rows.clear()
        self.tree.delete(*self.tree.get_children())
        self.pass_n = self.fail_n = 0
        self._update_stat()

    def open_log_dir(self):
        os.makedirs(LOG_DIR, exist_ok=True)
        try:
            if IS_WIN:
                os.startfile(LOG_DIR)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", LOG_DIR])
        except Exception as e:
            messagebox.showinfo(APP_TITLE, f"Log 資料夾:\n{LOG_DIR}\n\n({e})")

    def _on_close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(APP_TITLE, "測試仍在進行，確定要離開嗎？"):
                return
            self.stop_evt.set()
        self._close_log_file()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
