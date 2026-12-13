@echo off
chcp 65001 >nul
cd /d "%~dp0"
title MSWB 存档工具

if exist "MSWB存档工具.exe" (
    start "" "MSWB存档工具.exe"
    exit /b
)

where pyw >nul 2>nul
if %errorlevel%==0 (
    start "" pyw "mswb_gui.py"
    exit /b
)
where py >nul 2>nul
if %errorlevel%==0 (
    start "" py "mswb_gui.py"
    exit /b
)
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "mswb_gui.py"
    exit /b
)
where python >nul 2>nul
if %errorlevel%==0 (
    start "" python "mswb_gui.py"
    exit /b
)

echo.
echo   没找到 MSWB存档工具.exe，也没找到 Python。
echo.
echo   正常情况：双击目录里的 MSWB存档工具.exe 即可，不需要 Python。
echo   如果你只拿到了源码，就装一个 Python 3.8 以上版本，安装时勾选 "Add python.exe to PATH"。
echo   下载：https://www.python.org/downloads/windows/
echo.
pause
