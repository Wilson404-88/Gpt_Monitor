# 让当前 PowerShell 窗口里启动的 CLI（codex、python openai SDK、node 程序等）经过 AI Monitor。
# 用法（注意前面的点和空格）：  . <项目目录>\cli_env.ps1
# 只影响当前窗口；关掉窗口即失效。
$root = $PSScriptRoot
$cfgFile = Join-Path $root 'config.json'
$cfg = if (Test-Path $cfgFile) { Get-Content $cfgFile -Raw -Encoding UTF8 | ConvertFrom-Json } else { $null }
$h = if ($cfg.listen_host) { $cfg.listen_host } else { '127.0.0.1' }
$p = if ($cfg.listen_port) { $cfg.listen_port } else { 8899 }
$proxy = "http://${h}:$p"
$ca = Join-Path $root 'certs\mitmproxy-ca-cert.pem'
$bundle = Join-Path $root 'certs\ca-bundle-with-monitor.pem'
if (-not (Test-Path $bundle)) {
    & (Join-Path $root '.venv\Scripts\python.exe') (Join-Path $root 'run_monitor.py') env > $null
}
$env:HTTP_PROXY = $proxy
$env:HTTPS_PROXY = $proxy
$env:NO_PROXY = 'localhost,127.0.0.1,::1'
$env:NODE_USE_ENV_PROXY = '1'          # Node 22.21+/24.5+ 的内置 fetch 需要它才读取代理环境变量
$env:NODE_EXTRA_CA_CERTS = $ca
$env:SSL_CERT_FILE = $bundle           # Python httpx / Rust 等读取的证书文件（已合并常用根证书）
$env:REQUESTS_CA_BUNDLE = $bundle
Write-Host "当前窗口已指向 AI Monitor：$proxy"
