@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title CrashFever 专项翻译 · 统一管理台

rem ==================================================================
rem  编码约定：本文件必须是 UTF-8(无 BOM)。中文直接写在这里即可。
rem  严禁在本文件中加入 chcp 命令：cmd 会把批处理文件按读取时刻的
rem  代码页解析，中途切换代码页会让解析位置错位，从而出现
rem  "'et' 不是内部或外部命令" 之类的乱码报错。
rem ==================================================================

echo ============================================================
echo   CrashFever 专项翻译 · 统一管理台
echo ============================================================
echo.

set "VENV=%~dp0.venv"
set "PY=%VENV%\Scripts\python.exe"
set "GUARD=%~dp0scripts\serve_ui.ps1"
set "HOST=127.0.0.1"
set "PORT=8765"

if exist "%PY%" goto pick_shell

echo [INFO] 未找到 .venv\Scripts\python.exe，先执行 uv sync 安装依赖...
where uv >nul 2>nul
if errorlevel 1 (
    echo [ERROR] 未找到 uv 命令，请先安装 uv，或在 .venv 里执行 pip install -e ".[dev]"
    echo [HINT]  安装 uv：https://docs.astral.sh/uv/getting-started/installation/
    pause
    exit /b 1
)

uv sync --extra dev
if errorlevel 1 (
    echo [ERROR] uv sync 失败，请检查网络或依赖。
    pause
    exit /b 1
)

if not exist "%PY%" (
    echo [ERROR] uv sync 之后仍然没有 .venv\Scripts\python.exe，请检查虚拟环境。
    pause
    exit /b 1
)

:pick_shell
rem 优先用 PowerShell 7；没有就退回系统自带的 Windows PowerShell。
set "PS=pwsh.exe"
where pwsh.exe >nul 2>nul
if errorlevel 1 set "PS=powershell.exe"

if not exist "%GUARD%" (
    echo [ERROR] 缺少守护脚本：%GUARD%
    pause
    exit /b 1
)

echo [INFO] 启动服务：绑定 %HOST%，端口 %PORT%。
echo [INFO] 关闭本窗口或按 Ctrl+C，服务进程会被一并结束，不会残留。
echo.

rem 注意：-WorkDir 必须写成 "%~dp0."（末尾加点），不能写 "%~dp0"。
rem %~dp0 展开后以反斜杠结尾，拼进引号就变成 "F:\path\"——结尾的 \" 会被
rem Windows 命令行解析器当成转义引号，导致后续 -BindHost/-Port 参数被整个
rem 吞进 WorkDir 字符串里，守护脚本于是静默使用默认端口。
"%PS%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%GUARD%" -Python "%PY%" -WorkDir "%~dp0." -BindHost %HOST% -Port %PORT%
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" (
    echo [ERROR] 服务未能正常运行（退出码 %RC%），请结合上面的提示排查。
    echo.
    pause
    exit /b %RC%
)

echo 服务已正常退出。
echo.
exit /b 0