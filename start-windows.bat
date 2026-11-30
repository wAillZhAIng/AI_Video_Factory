@echo off
chcp 65001 >nul
setlocal
set "STUDIO_ROOT=%~dp0"
set "STUDIO_PYTHON=%STUDIO_ROOT%factory\backend\.venv\Scripts\python.exe"
set "WORKBENCH_URL=http://127.0.0.1:3100/cutout"

if not exist "%STUDIO_PYTHON%" (
    echo [错误] 未找到虚拟环境 Python：%STUDIO_PYTHON%
    echo 请先右键使用 PowerShell 运行 setup-local.ps1 完成依赖安装。
    pause
    exit /b 1
)

"%STUDIO_PYTHON%" -B "%STUDIO_ROOT%studio.py" check
if errorlevel 1 (
    echo [错误] 依赖或配置检查未通过，请按 README.md 完成配置。
    pause
    exit /b 1
)

echo 正在启动 AI Video Factory 工作台（真实执行模式）...
echo 就绪后访问：%WORKBENCH_URL%
echo 请保留此窗口，按 Ctrl+C 停止工作台。

start "" /b powershell -NoProfile -Command "for($i=0;$i -lt 90;$i++){ try{ $r=Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 '%WORKBENCH_URL%'; if($r.StatusCode -eq 200){ Start-Process '%WORKBENCH_URL%'; break } }catch{}; Start-Sleep -Seconds 1 }"

"%STUDIO_PYTHON%" -B "%STUDIO_ROOT%studio.py" start
if errorlevel 1 (
    echo 工作台已退出，请检查上方日志。
    pause
    exit /b 1
)
