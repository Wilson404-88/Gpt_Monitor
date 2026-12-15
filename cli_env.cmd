@echo off
rem Route CLIs started in this cmd window through AI Monitor. Usage: call <project dir>\cli_env.cmd
rem If you change listen_port in config.json, update the port here too.
set "AIMON_ROOT=%~dp0"
if not exist "%AIMON_ROOT%certs\ca-bundle-with-monitor.pem" "%AIMON_ROOT%.venv\Scripts\python.exe" "%AIMON_ROOT%run_monitor.py" env >nul
set "HTTP_PROXY=http://127.0.0.1:8899"
set "HTTPS_PROXY=http://127.0.0.1:8899"
set "NO_PROXY=localhost,127.0.0.1,::1"
set "NODE_USE_ENV_PROXY=1"
set "NODE_EXTRA_CA_CERTS=%AIMON_ROOT%certs\mitmproxy-ca-cert.pem"
set "SSL_CERT_FILE=%AIMON_ROOT%certs\ca-bundle-with-monitor.pem"
set "REQUESTS_CA_BUNDLE=%AIMON_ROOT%certs\ca-bundle-with-monitor.pem"
echo AI Monitor proxy set for this window: http://127.0.0.1:8899
