# AI Monitor：GPT 请求模型 / 回复模型一致性监控

本机起一个 HTTPS 代理（基于 mitmproxy，默认 `127.0.0.1:8899`），解密发往 OpenAI 及你指定的中转站的流量，逐条比对**请求里的 `model`** 和**回复里声明的模型**。两者不一致时，弹出 Windows 通知，并在控制台标红、写入日志。

```
浏览器 / ChatGPT 桌面端 ──(系统代理)──┐
CLI（codex、Python/Node 脚本）──(HTTPS_PROXY)──┤→ AI Monitor 127.0.0.1:8899 ──→ 上游代理（Clash 等，可选）──→ 目标站点
```

当前只检查 GPT 系列模型（`gpt-*`、`o1/o3/o4*`、`chatgpt-*`、`codex*` 等，见 `gpt_model_pattern`），其他模型的请求原样放行，不记录。仅支持 Windows 10 / 11。

## 安装

### 方式一：安装包（推荐）

从 [Releases](../../releases) 下载：

- `AIMonitor-Setup-<版本>.exe`：安装程序，按当前用户安装到 `%LOCALAPPDATA%\Programs\AI Monitor`，**不需要管理员权限**。可选创建桌面图标、开机自动启动。
- `AIMonitor-<版本>-portable.zip`：免安装版，解压后运行 `AIMonitor\AIMonitor.exe`。

首次启动会弹出根证书安装引导，按提示装好根证书即可使用（见[根证书安装说明](#根证书安装说明)）。安装版的配置、日志、证书都在 `%LOCALAPPDATA%\AIMonitor`。

卸载：在「设置 → 应用」里卸载 AI Monitor。卸载程序会恢复系统代理和环境变量、删除开机启动项，并删除本工具的根证书（Windows 会弹窗确认，点「是」）。`%LOCALAPPDATA%\AIMonitor` 里的日志和 `config.json` 会保留，不需要可以手动删除。

### 方式二：从源码运行

需要 Python 3.12 及以上版本（mitmproxy 12 的要求；开发用的是 3.13）。

```powershell
git clone <仓库地址>
cd AI_Monitor
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\pythonw.exe tray_app.py        # 启动托盘程序
```

源码运行时，配置、日志和证书都在项目目录下（`config.json`、`logs\`、`certs\`、`state\`，已在 `.gitignore` 中排除）。`config.json` 不存在时使用默认值，在设置窗口保存后自动生成；各项说明见 `config.example.json`。托盘「设置 → 通知与日志 → 在桌面创建快捷方式」可以生成启动快捷方式。

## 托盘程序

程序没有窗口，图标常驻在任务栏右下角的通知区域；如果没看到，点 `^` 展开隐藏的图标。

图标颜色：绿色表示正常监控中；**红色带 `!`** 表示有新的「不一致」，打开记录后恢复；橙色表示根证书未安装，或系统代理被其他程序抢走；灰色表示已暂停或正在启动。

**左键单击**打开记录窗口。**右键菜单**：

| 菜单项 | 作用 |
|---|---|
| 状态行 / 今日计数 | 当前检测范围、上游代理；今天一致、不一致的条数 |
| 检测浏览器 / 桌面应用（系统代理） | 开：把 Windows 系统代理指向本工具；关：恢复原系统代理 |
| 检测命令行工具（环境变量） | 开：把 `HTTPS_PROXY`、证书路径等写入**当前用户环境变量**，对之后新开的终端生效（已经打开的终端不受影响，需要重开）；关闭、暂停或退出时恢复原值 |
| 模型不一致时通知 | 系统通知开关（记录和红色图标不受影响） |
| 查看记录… | 最近 1000 条记录，可只看异常，双击查看详情 |
| 添加中转站域名… | 粘贴域名或接口地址，例如 `https://api.example.com/v1`，立即生效 |
| 设置… | 常规（开关、上游代理、端口、根证书、开机自启）/ 监控域名 / 判定规则 / 通知与日志 |
| 打开日志目录 | 打开日志目录（源码运行为项目下的 `logs\`，安装版为 `%LOCALAPPDATA%\AIMonitor\logs`） |
| ⚠ 安装根证书（必需）/ 根证书已安装 | 打开安装引导（一键安装 / 手动安装 / 命令行三种方法）。启动时检测到没装会自动弹出；装在当前用户名下，不需要管理员 |
| 开机自动启动 | 写入当前用户的启动项 |
| 暂停 / 开始监控 | 暂停时恢复系统代理和环境变量 |
| 退出 | 同上，并结束监控进程 |

设置保存后立即生效：判定规则和通知类设置会被插件自动重新加载；端口、上游代理、监控域名的改动会自动重启内部的监控进程，正在进行的请求会中断一次。注销或关机时，程序会先恢复系统代理和环境变量再退出。

托盘程序运行时，mitmdump 的输出和本工具的事件写入日志目录下的 `monitor.log`，程序自身的异常写入 `tray_error.log`。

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

可以在 `rules.aliases` 里放行特定的对应关系，例如 `{"gpt-5": ["gpt-5-thinking*"]}`。如果不接受日期快照，把 `allow_snapshot_suffix` 设为 `false`。

能识别的接口：

- `.../chat/completions`、`.../responses`、`.../completions`：OpenAI 官方和各类兼容中转站，流式和非流式都支持。流式回复的 content-type 写错时也能识别。
- `chatgpt.com/backend-api/codex/responses`：用 ChatGPT 账号登录的 Codex。
- Responses API 的 WebSocket 传输。
- `chatgpt.com/backend-api/(f/)conversation`：ChatGPT 网页版和桌面端，从回复中的 `model_slug` 取实际模型。

## 日志

- 日志目录下的 `YYYYMMDD.jsonl`：每次 GPT 请求记一行，字段包括 `status`、`host`、`request_model`、`response_models`、`client`（发起请求的进程，如 `chrome.exe(1234)`、`codex.exe(5678)`）、`streamed`、`notified`。
- `debug_dump: true` 时，判定为不一致或回复无模型的请求，其请求和回复原文会写入日志目录下的 `dumps\`。原文包含对话内容，排查完记得关掉。

## 已知局限

- 本工具只能检查回复**声明**的模型字段。中转站如果把真实模型名改写成你请求的名字，就检测不出来。
- ChatGPT 网页版 / 桌面端的回复格式没有公开文档。目前按 `model_slug` 字段解析，已用真实的 ChatGPT 网页流量验证过；网页改版后如果总是显示「回复无模型」，打开 `debug_dump` 抓一份样本来适配。
- 有些程序既不读系统代理，也不读 `HTTPS_PROXY`；还有的做了证书固定。这两类流量都不会经过本工具。
- 如果 Clash 开启了「系统代理守卫」之类会把系统代理反复改回的功能，本工具会在检测到三次相同的改回后停止抢占，并发通知提醒，此时浏览器流量不经过监控。请关掉守卫功能。
- 「检测命令行工具」写入的是用户级环境变量。程序被强制结束（没有正常退出）时，这些变量会残留并指向已经不存在的 8899 端口，新开的终端里 CLI 会连不上。重新启动托盘程序，或执行 `run_monitor.py restore-proxy` 即可恢复。`SSL_CERT_FILE` 指向的合并证书文件包含常用根证书，但不包含公司内网自签的根证书；如果某个 CLI 依赖这类证书，开启此项后它可能报证书错误，此时请关掉此项。
- Clash 用 TUN 模式时，本工具的出口流量会被 TUN 接管，正常可用；但没有指向本工具的程序会直接进 TUN，不会被监控。
- 上游代理只支持 HTTP 代理（Clash 的 mixed 端口、`port` 端口都可以）。只开了 SOCKS 端口时会退化为直连，并给出警告。
- 托盘程序被任务管理器强制结束时，系统代理会一直指向已经不存在的 8899，浏览器断网，直到重新打开 AI Monitor 或下次登录（`RunOnce` 恢复项）。立即恢复：重新打开 AI Monitor 再退出，或在「设置 → 网络 → 代理」里关掉「使用代理服务器」。
- 托盘程序禁用了输入法：搜狗等输入法会把自己的模块注入到有窗口的进程里，常驻多占 30 MB 以上。本程序的输入框只需要填写域名、端口、模型名，用英文输入即可。

## 资源占用

用 `tests\bench_memory.py` 测量（打包版，私有内存）：托盘进程空闲约 35 MB，打开窗口后约 40 MB；监控子进程空闲约 65 MB。经过监控的非 AI 流量（页面资源、上传下载）一律流式转发，不在内存里缓存；AI 回复边转发边解析，只缓存未收完的一个事件；长连接 WebSocket 不保留历史消息。因此下载几百 MB 的文件、长时间对话时，子进程内存基本不变（基准测试中峰值约 110 MB）。

## 测试

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"   # 单元测试
.venv\Scripts\python.exe tests\e2e_test.py             # 假 OpenAI 服务器 + 假上游代理 + 真实启动，不改系统设置
.venv\Scripts\python.exe tests\e2e_sysproxy_test.py    # 会真实修改系统代理约 1 分钟，结束后写回（先退出正在运行的 AI Monitor）
.venv\Scripts\python.exe tests\e2e_clash_test.py <clash 或 mihomo 内核 exe>   # 经真实 Clash 内核的链路测试，用临时配置，不改系统代理
.venv\Scripts\python.exe tests\e2e_tray_test.py        # 托盘程序进程内测试（系统设置用模拟），会短暂出现图标和窗口
.venv\Scripts\python.exe tests\e2e_frozen_test.py      # 测试打包好的 dist\AIMonitor\AIMonitor.exe（先运行 build.ps1）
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
| `aimon\ui.py`、`aimon\logtail.py` | 记录窗口、设置窗口；读取日志 |
| `aimon\userenv.py` | 读写当前用户环境变量 |
| `run_monitor.py` | 控制台版启动器及 install-cert / restore-proxy 等命令 |
| `monitor_addon.py`、`aimon\addon.py` | mitmproxy 插件：识别请求、边转发边缓存回复、判定、通知、日志 |
| `aimon\gpt_rules.py` | GPT 接口识别、模型字段提取、一致性规则（纯函数） |
| `aimon\sysproxy.py` | 读写 Windows 系统代理 |
| `aimon\procinfo.py` | 由连接端口查发起请求的进程 |
| `aimon\notifier.py` | Windows 通知 |
| `config.example.json` | 配置示例（源码运行时复制为 `config.json` 修改，或在设置窗口里改） |
| `requirements.txt`、`requirements-dev.txt` | 运行依赖；打包依赖 |
| `build.ps1`、`packaging\` | 构建脚本、PyInstaller 配置、Inno Setup 安装脚本 |
| `.github\workflows\release.yml` | 推送 `v*` 标签时自动构建并创建 Release |
