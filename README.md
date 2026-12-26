# AI Monitor：GPT 请求模型 / 回复模型一致性监控

本机起一个 HTTPS 代理（基于 mitmproxy，默认 `127.0.0.1:8899`），解密发往 OpenAI 及你指定的中转站的流量，逐条比对**请求里的 `model`** 和**回复里声明的模型**。两者不一致时，弹出 Windows 通知，并在控制台标红、写入日志。

```
浏览器 / ChatGPT 桌面端 ──(系统代理)──┐
CLI、VS Code 的 Codex 扩展 ──(HTTPS_PROXY)──┤→ AI Monitor 127.0.0.1:8899 ──→ 上游代理（Clash 等，可选）──→ 目标站点
```

默认检查 GPT 系列模型（`gpt-*`、`o1/o3/o4*`、`chatgpt-*`、`codex*` 等，见 `gpt_model_pattern`），也可以在设置里打开对 [Claude 模型](#claude-模型)的检查；其他模型的请求原样放行，不记录。仅支持 Windows 10 / 11。

![概览](docs/overview_light.png)

<details>
<summary>更多截图（记录、连接自检、深色主题；均为示例数据）</summary>

![记录](docs/records_dark.png)

![连接自检](docs/health_light.png)

</details>

## 安装

### 方式一：安装包（推荐）

从 [Releases](../../releases) 下载：

- `AIMonitor-Setup-<版本>.exe`：安装程序，按当前用户安装到 `%LOCALAPPDATA%\Programs\AI Monitor`，**不需要管理员权限**。可选创建桌面图标、开机自动启动。
- `AIMonitor-<版本>-portable.zip`：免安装版，解压后运行 `AIMonitor\AIMonitor.exe`。

首次启动会弹出根证书安装引导，按提示装好根证书即可使用（见[根证书安装说明](#根证书安装说明)）。安装版的配置、日志、证书都在 `%LOCALAPPDATA%\AIMonitor`。

卸载：在「设置 → 应用」里卸载 AI Monitor。卸载程序会先让正在运行的 AI Monitor 正常退出，再恢复系统代理和环境变量、删除开机启动项，并删除本工具的根证书（Windows 会弹窗确认，点「是」）。`%LOCALAPPDATA%\AIMonitor` 里的日志和 `config.json` 会保留，不需要可以手动删除。

### 方式二：从源码运行

需要 Python 3.12 及以上版本（mitmproxy 12 的要求；开发用的是 3.13）。

```powershell
git clone <仓库地址>
cd AI_Monitor
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\pythonw.exe tray_app.py        # 启动托盘程序
```

源码运行时，配置、日志和证书都在项目目录下（`config.json`、`logs\`、`certs\`、`state\`，已在 `.gitignore` 中排除）。`config.json` 不存在时使用默认值，在设置窗口保存后自动生成；各项说明见 `config.example.json`。主窗口「设置 → 外观与关于 → 在桌面创建快捷方式」可以生成启动快捷方式。

## 托盘程序

程序在后台运行，启动时不弹窗口，图标常驻在任务栏右下角的通知区域；如果没看到，点 `^` 展开隐藏的图标。已经在运行时再次启动程序，会直接打开主窗口。

图标颜色：绿色表示正常监控中；**红色带 `!`** 表示有新的「不一致」，打开记录后恢复；橙色表示根证书未安装，或系统代理被其他程序抢走；灰色表示已暂停或正在启动。

**左键单击**图标打开主窗口；有新的「不一致」时直接转到记录页，点「不一致」的系统通知也一样。关闭主窗口后程序继续在后台监控。

### 主窗口

| 页面 | 内容 |
|---|---|
| 概览 | 运行状态、暂停 / 开始；检测范围和通知的开关；今天 / 7 天 / 30 天的检查次数、不一致次数、一致率和趋势图；不一致的对应关系、按站点汇总（双击一行转到对应的记录）。证书没装、上游代理连不上、系统代理被抢走时，顶部有提示和处理按钮 |
| 记录 | 最近 5000 条记录。可以搜索（空格分开的多个词要同时出现），按结果、站点、时间筛选，点表头排序；选中一条看详情。「导出 CSV」导出当前筛选出的记录；「以后视为一致」把选中的不一致加进允许的对应关系；「复制 JSON」复制整条记录 |
| 连接自检 | 逐项检查监控服务、根证书、系统代理、上游代理、命令行环境变量、日志目录，并经本工具实际访问一次 `api.openai.com`（不带密钥，不产生费用），给出结论和处理办法 |
| 设置 | 常规（开机自启、重新接管、上游代理、端口、根证书）/ 监控域名 / 判定规则 / 通知与日志 / 外观与关于（浅色、深色或跟随系统，检查更新） |

「一致率」= 一致 ÷（一致 + 不一致），未比对、失败和未完成的不计入。「检查更新」只在点按钮时访问 GitHub，不会自动下载或安装。

### 右键菜单

| 菜单项 | 作用 |
|---|---|
| 状态行 / 今日计数 | 当前检测范围、上游代理；今天一致、不一致的条数 |
| 检测浏览器 / 桌面应用（系统代理） | 开：把 Windows 系统代理指向本工具；关：恢复原系统代理 |
| 检测命令行工具（含 Codex、VS Code 扩展） | 开：把 `HTTPS_PROXY`、证书路径等写入**当前用户环境变量**和 Codex 的 `.env`，对之后新开的终端、重新加载后的 VS Code 窗口生效（已经打开的不受影响）；关闭、暂停或退出时恢复原值 |
| 模型不一致时通知 | 系统通知开关（记录和红色图标不受影响） |
| 打开主窗口 / 查看记录… / 连接自检… / 设置… | 打开主窗口的对应页面 |
| 添加中转站域名… | 粘贴域名或接口地址，例如 `https://api.example.com/v1`，立即生效 |
| 打开日志目录 | 打开日志目录（源码运行为项目下的 `logs\`，安装版为 `%LOCALAPPDATA%\AIMonitor\logs`） |
| ⚠ 安装根证书（必需）/ 根证书已安装 | 打开安装引导（一键安装 / 手动安装 / 命令行三种方法）。启动时检测到没装会自动弹出；装在当前用户名下，不需要管理员 |
| 开机自动启动 | 写入当前用户的启动项 |
| 暂停 / 开始监控 | 暂停时恢复系统代理和环境变量 |
| 退出 | 同上，并结束监控进程 |

设置保存后立即生效：判定规则和通知类设置会被插件自动重新加载；端口、上游代理、监控域名的改动会自动重启内部的监控进程，正在进行的请求会中断一次。注销或关机时，程序会先恢复系统代理和环境变量再退出。

托盘程序运行时，本工具的事件和判定写入日志目录下的 `monitor.log`，调试信息写入 `debug\`（见「日志」）。用 `AIMonitor.exe --quit`、`taskkill /PID <pid>`（不带 `/F`）或卸载程序关闭它时，和菜单「退出」一样先恢复系统代理和环境变量。退出时停止服务最多等 25 秒，超时就直接恢复系统代理和环境变量后退出，并把各线程的调用栈记进 `debug\service.log`。

## 根证书安装说明

证书装在「当前用户 → 受信任的根证书颁发机构」，**不需要管理员权限**。任选一种方法：

1. 托盘菜单「⚠ 安装根证书（必需）」→「一键安装」，在 Windows 安全警告里点「是」。
2. 双击证书目录（源码运行为项目下的 `certs\`，安装版为 `%LOCALAPPDATA%\AIMonitor\certs`）里的 `mitmproxy-ca-cert.cer` →「安装证书…」→ 存储位置选「当前用户」→「将所有的证书都放入下列存储」→ 浏览 →「受信任的根证书颁发机构」→ 完成 → 安全警告点「是」。
3. 普通 PowerShell 执行：`certutil -user -addstore Root "<证书目录>\mitmproxy-ca-cert.cer"`（安装引导窗口里有填好路径的命令，可直接复制）

装好后完全退出并重新打开浏览器。Firefox 如仍报证书错误，在 `about:config` 把 `security.enterprise_roots.enabled` 设为 `true`。

> 安全提示：根证书的私钥（`certs\mitmproxy-ca.pem`）由本机首次运行时生成，只保存在本机。不要把 `certs\` 目录分享给别人或上传到任何地方：拿到它的人可以伪造任何网站的证书来欺骗你的电脑。

## 控制台版

不需要托盘时可以用控制台版（仅源码运行），两者功能相同，二选一运行（都使用 8899 端口）。

```powershell
cd <项目目录>
.venv\Scripts\python.exe run_monitor.py install-cert   # 安装根证书，Windows 会弹窗确认，点「是」
```

证书和私钥在 `certs\`，只在本机使用。卸载证书：`run_monitor.py uninstall-cert`。

双击 `start_monitor.bat`，或执行：

```powershell
.venv\Scripts\python.exe run_monitor.py
```

启动时会做这几件事：

1. 读取当前系统代理。如果开着 Clash 之类的代理（例如 `127.0.0.1:7890`），就把它作为**上游代理**，监控代理的出口仍然走 Clash；没开时直连。
2. 把 Windows 系统代理改成指向本工具。原来的设置备份到 `state\proxy_backup.json`，同时把 `intercept_hosts` 里的域名从「不走代理的地址」中去掉，以免这些流量绕开监控。
3. 运行期间每 1.5 秒检查一次系统代理。你在 Clash 里打开或关闭系统代理时，Clash 会改写系统代理，本工具会跟着切换上游（打开 → 走 Clash，关闭 → 直连），然后重新接管。
4. 按 Ctrl+C、关闭窗口或注销时恢复成你最后一次的系统代理设置。如果程序被强制结束，没来得及恢复，可以重新启动程序（它会按备份识别原设置），或执行 `run_monitor.py restore-proxy`，系统代理和环境变量都会按 `state\` 里的备份恢复。

### 与 Clash 等本机代理一起使用

| 情况 | 本工具的处理 |
|---|---|
| Clash 开了系统代理（`127.0.0.1:7890` 或 `http=…;https=…` 分协议写法） | 把它作为上游；`localhost` 自动换成 `127.0.0.1`，避免每个连接先试 IPv6 多等 2 秒 |
| Clash Verge 等使用 PAC 模式 | 用 Windows 自带的 WinHTTP 执行 PAC 脚本，按 `api.openai.com` 求出应走的代理作为上游；PAC 说直连就直连 |
| 运行中打开 / 关闭 Clash 的系统代理、切换端口 | 1.5 秒内跟随新的上游并重新接管 |
| Clash 退出或崩溃，但系统代理没被改回（上游端口没人监听） | 约 10 秒内临时改为直连并通知，浏览器继续上网；Clash 重新启动后自动切回。设置里手动指定的上游只提醒、不改直连 |
| 退出本工具时，要恢复的 Clash 端口已经没人监听 | 不恢复到这个死端口：关闭「使用代理服务器」开关（地址保留），浏览器直接上网；下次在 Clash 里打开系统代理即可 |
| 别的程序只关掉了代理开关、地址仍是本工具 | 不把本工具的地址当成你的设置保存，退出后不会留下指向 8899 的死地址 |
| 断电、蓝屏、进程被强制结束 | 接管期间在当前用户的 `RunOnce` 里登记一条恢复命令，下次登录时如果系统代理仍指向本工具就按备份恢复；托盘程序在运行时不做任何事 |
| Clash TUN 模式 | 不需要处理：本工具的出口流量会被 TUN 接管 |
| Clash 当前节点连不上 OpenAI（例如部分香港节点），日志里是「请求失败 / 连接异常」 | 这不是本工具的问题：不开本工具时浏览器经这个节点同样打不开。日志原因里会提示经过了哪个上游代理，请在 Clash 里给 OpenAI 换一个能用的节点 |

常用参数：`--no-system-proxy`（不改系统代理，只给 CLI 用）、`--upstream http://127.0.0.1:7890`（指定上游）、`--upstream none`（强制直连）、`--port 8899`。

### CLI 和脚本

大多数 CLI 不读取系统代理。托盘菜单里的「检测命令行工具」会把环境变量写成用户级设置，之后新开的终端全部生效。如果只想让某一个终端走监控，可以在这个终端里执行：

```powershell
. <项目目录>\cli_env.ps1     # PowerShell（注意前面的点）
call <项目目录>\cli_env.cmd  # cmd
codex ...                    # 之后在这个窗口里运行的程序都会经过监控
```

这两个脚本用于源码运行。脚本会设置 `HTTP(S)_PROXY`、`NODE_EXTRA_CA_CERTS`、`NODE_USE_ENV_PROXY`，以及 `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE`。后两个指向「常用根证书 + 监控根证书」的合并文件，所以不影响访问其他网站。

### Codex、VS Code 扩展与 ChatGPT 桌面端

实测（Codex CLI 0.178、ChatGPT 桌面端 26.1212、VS Code 的 Codex 扩展 26.1218，2026-12）：

| 流量 | 走哪条路 | 默认（只开系统代理）能否检测 |
|---|---|---|
| ChatGPT 网页版（浏览器） | 系统代理 | 能 |
| ChatGPT 桌面端：界面本身、生成标题等 | 系统代理（Chromium 网络栈）；生成标题有时也由 `codex.exe` 发出 | 能（由 `codex.exe` 发出的不能） |
| ChatGPT 桌面端里的 Codex 对话、Codex CLI 的对话、VS Code 的 Codex 扩展 | 内置的 `codex.exe` 用 WebSocket 连 `chatgpt.com/backend-api/codex/responses`，**只认 `HTTPS_PROXY` 环境变量，不读系统代理** | 不能 |
| `codex.exe` 的其他请求（模型列表、用量等） | 读系统代理，但**不信任 Windows 证书库里的根证书**，只认 `CODEX_CA_CERTIFICATE` / `SSL_CERT_FILE` | — |

因此：

- 默认情况下，`codex.exe` 第一次连本工具时握手失败，本工具记住这个程序，之后它的连接**直接放行、不解密**，Codex 照常可用（日志里有一行「不信任本工具的根证书……直接放行」）。早期版本没有放行，Codex CLI 会一直 `Reconnecting...` 连不上。
- 要检测 Codex 的对话：托盘菜单打开「检测命令行工具」（写入 `HTTPS_PROXY` 和 `SSL_CERT_FILE`），然后**完全退出并重新打开** ChatGPT 桌面端（任务栏右下角的图标也要退出）和终端。环境变量只在程序启动时读取，之前已经开着的程序不受影响。
- **VS Code 的 Codex 扩展**（`openai.chatgpt`）：同样打开「检测命令行工具」，然后在 VS Code 里按 Ctrl+Shift+P，执行「开发人员: 重新加载窗口」（Developer: Reload Window），不用退出 VS Code。扩展已经在运行时，本工具会弹通知提醒；记录里的来源显示为 `VS Code 扩展 codex.exe(进程号)`。退出本工具后要再重新加载一次，否则扩展会一直 `Reconnecting`。
  - 原理：扩展自带的 `codex.exe` 继承 VS Code 启动时的环境变量，VS Code 先开着就拿不到新的值。所以本工具同时把这些变量写进 Codex 的 `.env`（`%USERPROFILE%\.codex\.env`，设置了 `CODEX_HOME` 时在该目录下），`codex.exe` 每次启动都会读它，且优先于环境变量。只增删「AI Monitor」标记之间的内容，你自己写的不受影响。
  - 在 WSL、SSH 远程或容器窗口里，扩展运行在另一个系统中，不会被检测。
- 关掉「检测命令行工具」或退出本工具后，期间打开的 ChatGPT 桌面端、终端仍指向本工具，会连不上网，本工具会弹通知列出它们，重新打开即可。
- 经较慢的代理节点时，开着「检测命令行工具」的 Codex 刚启动可能打印一次 `failed to refresh available models: request timed out`：它刷新模型列表只等 5 秒，经本工具和代理节点的第一批连接偶尔超过这个时间。Codex 会自动重试，不影响对话（实测经一个海外节点第一批约 5.5 秒，重试 1.6 秒）。
- 如果只开系统代理、聊天后只看到一条 `gpt-6-luna` 之类的记录：那是桌面端生成对话标题的请求，对话本身没有经过本工具，按上面打开「检测命令行工具」。

### 第三方中转站

用托盘菜单「添加中转站域名…」，或把中转站域名加进 `config.json` 的 `intercept_hosts`，例如 `"api.example.com"` 或带端口的 `"relay.example.com:3000"`。不在列表里的 HTTPS 流量只转发、不解密。如果改成 `"*"`，所有 HTTPS 流量都会被解密，做了证书固定（pinning）的应用会因此连不上，不推荐。

## 判定规则

| 结果 | 含义 |
|---|---|
| 一致 | 回复模型与请求相同；或者回复是请求加日期快照后缀，如 `gpt-4o` → `gpt-4o-2024-08-06`、`gpt-4` → `gpt-4-0613` |
| **不一致** | 回复里出现了与请求不同的模型，例如 `gpt-4o` → `gpt-4o-mini`。流式回复中只要有一个分片的模型不同，就判为不一致。会发通知 |
| 回复无模型 | 回复里找不到模型字段（默认不通知，可设 `notify.on_missing_response_model`） |
| 未比对 | 请求模型是 `auto`（ChatGPT 自动选择），或者请求里没有 `model` 字段；只记录实际模型 |
| 请求失败 | HTTP 状态码 ≥ 400，或服务端 / 网络在收到模型信息前断开 |
| 未完成 | 客户端在收到模型信息前主动断开（手动停止生成、关闭页面） |

客户端在收到回复之后主动关闭连接（ChatGPT 网页收完回复会取消这条流，日志里是 `stream reset by client (CANCEL)`），按已收到的内容正常判定，`reason` 里会注明「连接被客户端提前关闭」。

可以放行特定的对应关系：在记录页选中一条不一致，点「以后视为一致」；或在 `rules.aliases` 里填写，例如 `{"gpt-5": ["gpt-5-thinking*"]}`。如果不接受日期快照，把 `allow_snapshot_suffix` 设为 `false`。

能识别的接口：

- `.../chat/completions`、`.../responses`、`.../completions`：OpenAI 官方和各类兼容中转站，流式和非流式都支持。流式回复的 content-type 写错时也能识别。
- `chatgpt.com/backend-api/codex/responses`：用 ChatGPT 账号登录的 Codex。
- Responses API 的 WebSocket 传输。
- `chatgpt.com/backend-api/(f/)conversation`：ChatGPT 网页版和桌面端，从回复中的 `model_slug` 取实际模型。
- `.../v1/messages`：Anthropic Messages 接口，需要打开对 Claude 模型的检查。

### Claude 模型

在「设置 → 判定规则」打开「同时检查 Claude 模型」（`check_claude: true`）后，Messages 接口和 OpenAI 兼容接口里的 `claude-*` 也会检查，保存后立即生效。用官方接口时，还要把 `api.anthropic.com` 加进监控域名。

- 日期快照同样视为一致，例如 `claude-haiku-4-5` → `claude-haiku-4-5-20251001`。
- 使用 Claude 接口的「服务端回退」功能时，请求的模型拒答后会由另一个模型接着回答，回复里有一个 `fallback` 内容块写明换成了哪个模型。这种情况记为不一致，并在说明里注明是服务端回退。
- 已用 Claude Code 的真实流量验证过「一致」的判定；不一致和服务端回退按 Anthropic 的公开接口文档实现，只用模拟服务器测试过。

## 日志

- 日志目录下的 `YYYYMMDD.jsonl`：每次 GPT 请求记一行，字段包括 `status`、`host`、`request_model`、`response_models`、`client`（发起请求的进程，如 `chrome.exe(1234)`、`codex.exe(5678)`、`VS Code 扩展 codex.exe(9012)`）、`streamed`、`notified`。
- `monitor.log`：给人看的运行日志（启动、代理切换、判定结果、各种提示），每行带时间。托盘进程和监控子进程都写这个文件，用系统级的「只追加」方式写入，不会互相覆盖。
- `debug\` 下的调试日志，按用途分开，每个文件超过 2 MB 自动滚动（最多保留 3 份）。不含请求和回复正文；`debug_log: false` 可关闭：

  | 文件 | 写入者 | 内容 |
  |---|---|---|
  | `traffic.log` | 监控子进程 | 每个经过并被解密的请求：方法、路径（去掉查询串）、类型、长度、来源进程、识别结果、回复状态、提取到的模型、判定 |
  | `errors.log` | 监控子进程 | 插件内部异常（含堆栈）、TLS 握手失败、mitmproxy 未处理的异常 |
  | `service.log` | 托盘 / 控制台 | 系统代理的每次读写、上游代理的判断依据、子进程启动命令与退出码、上游健康检查 |
  | `mitmdump.log` | 监控子进程 | mitmproxy 自己的原始输出 |
  | `tray.log` | 托盘 | 界面的未处理异常；退出过程（收到哪种关闭请求、服务何时停止） |

- `debug_dump: true` 时，判定为不一致或回复无模型的请求，其请求和回复原文会写入日志目录下的 `dumps\`。原文包含对话内容，排查完记得关掉。
- 默认永久保留判定记录。在「设置 → 通知与日志」设了保留天数（`log_retention_days`）后，超期的 `YYYYMMDD.jsonl` 和 `dumps\` 里的原文会在启动时和每天自动删除，目录里的其他文件不受影响。
- **导出诊断包**：托盘菜单「导出诊断包」（控制台版：`run_monitor.py diag`）把版本、系统代理、上游判断、证书状态、配置（密码和网址里的账号已抹掉）、上述日志和最近的判定记录打成一个 zip 放到桌面，发给开发者即可。不包含对话内容和证书私钥。

## 聊天后没有任何记录

先用主窗口的「连接自检」，它会指出是证书、系统代理、上游代理还是节点的问题。各项都正常时再看 `monitor.log`（托盘菜单「打开日志目录」）。看不明白就用托盘菜单「导出诊断包」，把桌面上的 zip 发给开发者。

| 日志里看到的 | 说明 | 处理 |
|---|---|---|
| 只有「监听 … / 系统代理已指向本工具」，没有「已看到 chatgpt.com 的连接经过本工具」 | 浏览器的流量没有经过本工具 | 见下方「浏览器没有走系统代理」 |
| 「自检：启动后 2 分钟内没有任何程序的连接经过本工具」 | 同上 | 同上 |
| 有「已看到 chatgpt.com …」，但聊天后没有判定记录 | 流量经过了，但接口没被识别 | 看有没有「发现未识别的接口」一行；接口路径变了但请求内容能认出时会记「按请求内容识别出模型调用」并照常判定。都没有就导出诊断包 |
| 「xxx.exe 访问 chatgpt.com 时不信任本工具的根证书……直接放行」 | 根证书没装好，或该程序用自己的证书库（如 `codex.exe`）。之后它的连接放行、不检测，程序照常可用 | 浏览器：按「根证书安装说明」安装，然后完全退出浏览器再打开；Codex：见「Codex、VS Code 扩展与 ChatGPT 桌面端」 |
| 「看到 Codex（codex.exe）经系统代理的连接……」，桌面端 / Codex 聊天后没有记录 | Codex 的对话不走系统代理 | 见「Codex、VS Code 扩展与 ChatGPT 桌面端」 |
| 「连接 chatgpt.com 连续失败 3 次（TLS 握手 …）」或「请求失败 … 经上游代理 … 连接目标失败」 | 代理节点连不上 OpenAI（同一网站 2 分钟内连续失败 3 次、中间没成功过才提示；偶发一次只记 `errors.log`） | 在 Clash 里换节点 |
| 「插件内部出错 …」 | 本工具的缺陷 | 导出诊断包发给开发者（`errors.log` 里有堆栈） |

**浏览器没有走系统代理**的判断方法：在 chatgpt.com 页面点地址栏左侧的图标 →「连接安全」→ 证书。颁发者是 **mitmproxy** 说明经过了本工具；是 Google Trust Services、Let's Encrypt 等说明没有经过。常见原因：

- 装了 SwitchyOmega / ZeroOmega 等代理扩展，浏览器直接连 Clash：把扩展切到「系统代理」模式。可以在 `chrome://net-internals/#proxy`（Edge 为 `edge://net-internals/#proxy`）查看浏览器实际用的代理。
- Firefox 设置了自己的代理：设置 → 网络设置 → 选「使用系统代理设置」。
- 浏览器在 AI Monitor 启动前就开着：完全退出浏览器（包括后台）再打开。
- 电脑直接宽带拨号上网（PPPoE）：拨号连接有自己独立的代理设置，本工具目前只修改「局域网」的代理设置（未验证，可在 Windows 的拨号连接属性里查看）。

## 已知局限

- 本工具只能检查回复**声明**的模型字段。中转站如果把真实模型名改写成你请求的名字，就检测不出来。
- ChatGPT 网页版 / 桌面端的回复格式没有公开文档。目前按 `model_slug` 字段解析，已用真实的 ChatGPT 网页流量验证过；网页改版后如果总是显示「回复无模型」，打开 `debug_dump` 抓一份样本来适配。
- 有些程序既不读系统代理，也不读 `HTTPS_PROXY`；还有的做了证书固定或只认自带的证书库。前者不会经过本工具；后者第一次握手失败后会被放行、不检测（程序照常可用），见「Codex、VS Code 扩展与 ChatGPT 桌面端」。
- 如果 Clash 开启了「系统代理守卫」之类会把系统代理反复改回的功能，本工具会在检测到三次相同的改回后停止抢占，并发通知提醒，此时浏览器流量不经过监控。请关掉守卫功能。
- 「检测命令行工具」写入的是用户级环境变量和 Codex 的 `.env`。程序被强制结束（没有正常退出）时，它们会残留并指向已经不存在的 8899 端口，新开的终端里 CLI 会连不上。重新启动托盘程序，或执行 `run_monitor.py restore-proxy` 即可恢复。`SSL_CERT_FILE` 指向的合并证书文件包含常用根证书，但不包含公司内网自签的根证书；如果某个 CLI 依赖这类证书，开启此项后它可能报证书错误，此时请关掉此项。
- Clash 用 TUN 模式时，本工具的出口流量会被 TUN 接管，正常可用；但没有指向本工具的程序会直接进 TUN，不会被监控。
- 上游代理只支持 HTTP 代理（Clash 的 mixed 端口、`port` 端口都可以）。只开了 SOCKS 端口时会退化为直连，并给出警告。
- 托盘程序被任务管理器强制结束时，系统代理会一直指向已经不存在的 8899，浏览器断网，直到重新打开 AI Monitor 或下次登录（`RunOnce` 恢复项）。立即恢复：重新打开 AI Monitor 再退出，或在「设置 → 网络 → 代理」里关掉「使用代理服务器」。
- 托盘程序禁用了输入法：搜狗等输入法会把自己的模块注入到有窗口的进程里，常驻多占 30 MB 以上。本程序的输入框只需要填写域名、端口、模型名，用英文输入即可。

## 资源占用

用 `tests\bench_memory.py` 测量（打包版，私有内存）：托盘进程空闲约 36 MB，打开主窗口后约 45 MB；监控子进程空闲约 60 MB（子进程不加载托盘用的 tkinter / PIL）。安装后约 69 MB，安装包约 26 MB（不打包 mitmproxy 的网页版 / 终端版界面、PIL 的 AVIF / WebP 解码库和 Tcl 的时区 / 多语言资源）。经过监控的非 AI 流量（页面资源、上传下载）一律流式转发，不在内存里缓存；AI 回复边转发边解析，只缓存未收完的一个事件；长连接 WebSocket 不保留历史消息。因此下载几百 MB 的文件、长时间对话时，子进程内存基本不变（基准测试中峰值约 110 MB）。

## 测试

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"   # 单元测试
.venv\Scripts\python.exe tests\e2e_test.py             # 假 OpenAI 服务器 + 假上游代理 + 真实启动，不改系统设置
.venv\Scripts\python.exe tests\e2e_sysproxy_test.py    # 会真实修改系统代理约 1 分钟，结束后写回（先退出正在运行的 AI Monitor）
.venv\Scripts\python.exe tests\e2e_clash_test.py <clash 或 mihomo 内核 exe>   # 经真实 Clash 内核的链路测试，用临时配置，不改系统代理
.venv\Scripts\python.exe tests\e2e_tray_test.py        # 托盘程序进程内测试（系统设置用模拟），会短暂出现图标和窗口
.venv\Scripts\python.exe tests\e2e_frozen_test.py      # 测试打包好的 dist\AIMonitor\AIMonitor.exe（先运行 build.ps1）
.venv\Scripts\python.exe tests\demo_ui.py docs light     # 用假数据渲染各个页面并截图（检查界面、生成本文配图），不启动代理
.venv\Scripts\python.exe tests\bench_memory.py         # 内存基准：打包版托盘和子进程在固定负载下的内存（--source 测源码版）
```

## 构建与发布

本地构建（需要 `requirements-dev.txt` 和 [Inno Setup 6](https://jrsoftware.org/isinfo.php)，可用 `winget install JRSoftware.InnoSetup` 安装）：

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
powershell -ExecutionPolicy Bypass -File build.ps1     # 加 -NoInstaller 只生成 zip
```

产物在 `dist\`：`AIMonitor\`（PyInstaller 输出的程序目录）、`AIMonitor-<版本>-portable.zip`、`AIMonitor-Setup-<版本>.exe`。

发布新版本：修改 `aimon\__init__.py` 里的 `__version__`，提交后推送同名标签（例如 `v1.0.1`）。GitHub Actions（`.github/workflows/release.yml`）会跑单元测试、构建，然后创建一个**草稿** Release 并附上 zip 和安装程序；在 GitHub 上检查无误后点 Publish 发布。

## 许可证

[MIT](LICENSE)

## 文件

| 文件 | 作用 |
|---|---|
| `tray_app.py` | 托盘程序（也是打包后 `AIMonitor.exe` 的入口） |
| `aimon\service.py` | 监控服务：证书、mitmdump 子进程、系统代理接管 / 跟随 / 恢复、CLI 环境变量（托盘版和控制台版共用） |
| `aimon\ui\` | 主窗口（概览、记录、连接自检、设置）、证书安装引导、主题和控件 |
| `aimon\records.py`、`aimon\logtail.py` | 判定记录的读取、筛选、统计、导出 CSV、过期清理；托盘跟踪新记录 |
| `aimon\health.py`、`aimon\updater.py` | 连接自检；检查更新 |
| `aimon\userenv.py`、`aimon\codexenv.py` | 读写当前用户环境变量；读写 Codex 的 `.env` |
| `run_monitor.py` | 控制台版启动器及 install-cert / restore-proxy 等命令 |
| `monitor_addon.py`、`aimon\addon.py` | mitmproxy 插件：识别请求、边转发边缓存回复、判定、通知、日志 |
| `aimon\gpt_rules.py` | GPT / Claude 接口识别、模型字段提取、一致性规则（纯函数） |
| `aimon\sysproxy.py` | 读写 Windows 系统代理 |
| `aimon\procinfo.py` | 由连接端口查发起请求的进程 |
| `aimon\notifier.py` | Windows 通知 |
| `config.example.json` | 配置示例（源码运行时复制为 `config.json` 修改，或在设置窗口里改） |
| `requirements.txt`、`requirements-dev.txt` | 运行依赖；打包依赖 |
| `build.ps1`、`packaging\` | 构建脚本、PyInstaller 配置、Inno Setup 安装脚本 |
| `.github\workflows\release.yml` | 推送 `v*` 标签时自动构建并创建 Release |
