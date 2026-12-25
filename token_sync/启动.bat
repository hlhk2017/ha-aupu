@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if exist "AupuTokenSync.exe" (
  start "" "AupuTokenSync.exe"
  goto :eof
)
set "PY=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if exist "%PY%" ( start "" "%PY%" "aupu_token_sync.py" & goto :eof )
set "PY=C:\Users\%USERNAME%\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\pythonw.exe"
if exist "%PY%" ( start "" "%PY%" "aupu_token_sync.py" & goto :eof )
where pythonw >nul 2>nul && ( start "" pythonw "aupu_token_sync.py" & goto :eof )
where python  >nul 2>nul && ( python "aupu_token_sync.py" & goto :eof )
echo 未找到可用的 Python，请安装 Python 3.10+ 或使用 AupuTokenSync.exe
pause
