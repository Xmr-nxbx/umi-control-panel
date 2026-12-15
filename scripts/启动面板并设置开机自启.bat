@echo off
setlocal DisableDelayedExpansion
rem 一次做完两件事：装好「登录后静默自启」，再用正常用户权限拉起面板服务。
rem 托盘图标、会话解锁与睡眠唤醒广播都要「正常用户令牌」才能注册；
rem 从受限制的上下文（脚本沙箱、被限制的终端）启动会既写不了自启项、也挂不上托盘。
cd /d "%~dp0.." || exit /b 1
set "EXE=%CD%\runtime\UmiPanel.exe"
if not exist "%EXE%" set "EXE=%CD%\runtime\python.exe"
if not exist "%EXE%" (
  echo 缺少运行时。请先手动运行 scripts\准备运行时.bat，再重试。
  pause
  exit /b 1
)
echo [1/2] 安装登录自启（优先写本软件自己的 UmiControlPanel 注册表项；写不进去就退到「启动」文件夹脚本）...
"%EXE%" "%CD%\desktop.py" --autostart on
if errorlevel 1 (
  echo.
  echo 安装自启失败：注册表和「启动」文件夹都写不进去。
  echo 请到 Windows 资源管理器（真实的桌面/文件夹窗口）里双击本脚本再试，
  echo 不要在受限制的终端或沙箱里运行。
  pause
  exit /b 1
)
echo [2/2] 启动面板服务（守护模式；托盘图标与睡眠唤醒由它恢复）...
"%EXE%" "tools\restart_panel.py"
echo.
echo 提示：任务栏托盘图标要求「正常权限」启动。这次如果没看到图标，
echo       注销或重启后由登录自启拉起时会自动带上（功耗守护与自修复照常生效）。
pause
