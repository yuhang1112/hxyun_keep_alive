# ============================================================
# 在 Windows 上本地打包 keep_alive.py 为单文件 exe
# 文件名自动带上 keep_alive.py 中的 __version__ 与构建时间戳
# 用法：在项目目录打开 PowerShell，执行  .\build.ps1
# ============================================================
$ErrorActionPreference = "Stop"

$ver = python -c "import keep_alive; print(keep_alive.__version__)"
$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$name = "keep_alive_v${ver}_${stamp}"

Write-Host "==> 版本：$ver  时间戳：$stamp"
Write-Host "==> 开始打包：$name.exe"

# -F: 单文件  -w: 隐藏控制台窗口（测试阶段想看日志可把 -w 改成 -c）
pyinstaller -F -w -n $name keep_alive.py

Write-Host "==> 打包完成：dist\$name.exe"
