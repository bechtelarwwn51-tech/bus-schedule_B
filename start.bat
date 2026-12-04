@echo off
chcp 65001 > nul
cd /d "%~dp0"
title 週期排班推薦系統

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 第一次執行：建立虛擬環境 .venv ...
    python -m venv .venv
    if errorlevel 1 goto nopython
)

echo [2/3] 檢查並安裝套件 ...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto piperror

echo [3/3] 啟動伺服器：http://localhost:8000
echo       要關閉系統時，在這個視窗按 Ctrl+C，或直接關掉視窗。
echo.
start "" /b cmd /c "timeout /t 3 /nobreak > nul && start http://localhost:8000"
".venv\Scripts\python.exe" -m uvicorn backend.main:app --reload
pause
exit /b

:nopython
echo.
echo 找不到 Python。請先安裝 Python，安裝時勾選「Add python.exe to PATH」。
pause
exit /b 1

:piperror
echo.
echo 套件安裝失敗。請把上面的錯誤訊息貼給 Claude。
pause
exit /b 1
