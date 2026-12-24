# 构建发布包：dist\AIMonitor-<版本>-portable.zip 和 dist\AIMonitor-Setup-<版本>.exe
# 用法（项目根目录）：  powershell -ExecutionPolicy Bypass -File build.ps1 [-NoInstaller]
# 需要：.venv 里装好 requirements.txt 和 requirements-dev.txt；生成安装程序还需要 Inno Setup 6。
param([switch]$NoInstaller)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

$ver = (& $py -c "import sys; sys.path.insert(0, sys.argv[1]); import aimon; print(aimon.__version__)" $root).Trim()
Write-Host "AI Monitor $ver"

& $py -m PyInstaller --noconfirm --clean --distpath (Join-Path $root 'dist') --workpath (Join-Path $root 'build') (Join-Path $root 'packaging\aimon.spec')
if ($LASTEXITCODE) { throw "PyInstaller 失败（$LASTEXITCODE）" }

$zip = Join-Path $root "dist\AIMonitor-$ver-portable.zip"
Remove-Item $zip -ErrorAction SilentlyContinue
# 写全路径：从 Git Bash 里启动时 PATH 里的 tar 是 GNU tar，不支持 zip
& (Join-Path $env:SystemRoot 'System32\tar.exe') -a -c -f $zip -C (Join-Path $root 'dist') AIMonitor
if ($LASTEXITCODE) { throw "打包 zip 失败（$LASTEXITCODE）" }
Write-Host "已生成 $zip"

if ($NoInstaller) { return }
$iscc = @(
    (Get-Command iscc.exe -ErrorAction SilentlyContinue).Source,
    (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
    (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'),
    (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe')
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $iscc) { throw '找不到 Inno Setup 6 的 ISCC.exe（winget install JRSoftware.InnoSetup），或加 -NoInstaller 只生成 zip' }
& $iscc "/DMyAppVersion=$ver" (Join-Path $root 'packaging\installer.iss')
if ($LASTEXITCODE) { throw "Inno Setup 失败（$LASTEXITCODE）" }
Write-Host "已生成 $(Join-Path $root "dist\AIMonitor-Setup-$ver.exe")"
