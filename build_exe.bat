@echo off
cd /d "%~dp0"

set PY=python
where python >nul 2>nul || set PY=py
%PY% --version >nul 2>nul || goto :nopy

echo [1/2] Installing PyInstaller...
%PY% -m pip install --upgrade pyinstaller || goto :err

echo [2/2] Building exe...
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed --uac-admin --name USB_Reset_Tester usb_reset_tester.py || goto :err

echo.
echo DONE: %~dp0dist\USB_Reset_Tester.exe
pause
exit /b 0

:nopy
echo Python not found. Please install Python 3.8+ and tick "Add to PATH".
pause
exit /b 1

:err
echo Build failed. See messages above.
pause
exit /b 1
