<div align="center">

# muse-cli

在终端里与你的 muse.ai 个人 AI 智能体对话。

[English](README.md)

[![PyPI](https://img.shields.io/pypi/v/muse-cli?style=for-the-badge)](https://pypi.org/project/muse-cli/)
[![Python](https://img.shields.io/pypi/pyversions/muse-cli?style=for-the-badge)](https://pypi.org/project/muse-cli/)
[![Downloads](https://img.shields.io/pepy/dt/muse-cli?style=for-the-badge)](https://pepy.tech/project/muse-cli)
[![License: MIT](https://img.shields.io/github/license/nikships/muse-cli?style=for-the-badge)](https://github.com/nikships/muse-cli/blob/main/LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/nikships/muse-cli?style=for-the-badge)](https://github.com/nikships/muse-cli/stargazers)
[![Website](https://img.shields.io/badge/website-live-3fb950?style=for-the-badge)](https://muse-cli-web.web.app)

</div>

[![muse-cli 网站：Muse 吉祥物 Jolly 站在 muse-cli 标题和安装命令前](https://raw.githubusercontent.com/nikships/muse-cli/main/assets/website.webp)](https://muse-cli-web.web.app)

## 快速开始

一条命令装好所有依赖并打开 Muse，无需事先安装 Python 或其他工具。

**macOS、Linux、WSL：**

```bash
curl -fsSL https://raw.githubusercontent.com/nikships/muse-cli/main/install.sh | bash
```

**Windows（PowerShell）：**

```powershell
irm https://raw.githubusercontent.com/nikships/muse-cli/main/install.ps1 | iex
```

在 `cmd.exe` 中运行
`powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/nikships/muse-cli/main/install.ps1 | iex"`。
在 Git Bash 中也可以使用上面的 `curl` 命令，它会转交给 PowerShell 安装脚本。

![demo 模式下的 muse-cli 全屏应用](https://raw.githubusercontent.com/nikships/muse-cli/main/assets/tui.png)

安装脚本会逐项检查，只安装缺少的部分，并打印检查结果：

- [uv](https://docs.astral.sh/uv/)，系统没有 Python 3.10+ 时它会自动下载一个
- `muse-cli` 命令（来自 PyPI），在平台支持时包含语音通话组件
- 智能体技能，位于 `~/.agents/skills/muse-cli`
- 全屏应用所需的 [Bun](https://bun.sh) 1.3.14 或更高版本（在 Linux 上，Bun 安装脚本需要 `unzip`）

然后它会在同一个终端打开 Muse。首次使用时，请按提示登录。随时重新运行即可修复或升级安装。

仅安装、不打开应用：把 `| bash` 换成 `| MUSE_CLI_NO_LAUNCH=1 bash`，或在 PowerShell 中先运行 `$env:MUSE_CLI_NO_LAUNCH = '1'`。CI 和没有终端的安装会自动跳过启动。用同样的方式设置 `MUSE_CLI_NO_BUN=1` 可跳过 Bun，此时直接运行 `muse-cli` 会打开普通聊天。

已经在用 Python 工具？可以直接安装软件包：

```bash
uv tool install muse-cli      # 或：pipx install muse-cli   /   pip install muse-cli
```

命令是 `muse-cli`。`muse` 这个名字在许多机器上属于 Muse Code。

运行 `muse-cli update` 可升级 CLI，并同步更新已安装的技能。技能随软件包发布，与 CLI 版本保持一致。用 `pip` 或 `pipx` 安装后，可以用 `muse-cli update --skill` 单独安装或更新技能，不升级软件包。在终端里使用时，muse-cli 每天检查一次 PyPI；有新版本时会在全屏应用和标准错误流（stderr）中提示，但不会自动升级。设置 `MUSE_NO_UPDATE_CHECK=1` 可关闭提示。输出重定向到管道或设置了 `CI` 时，不会显示提示。用 uv 安装的 CLI 可用 `uv tool uninstall muse-cli` 卸载。

如果你用 uv、pipx 或 pip 安装，请在运行与 Muse 通信的命令前先看[登录一次](#登录一次)。

## 这是什么？

这是 muse.ai 个人 AI 智能体的命令行客户端。无需打开浏览器，即可在终端里聊天、编写自动化脚本，以及管理侧边聊天、动态（Feed）、目标、想法和会话。客户端直接使用应用的网关协议：先通过 HTTPS 认证，再通过加密的 Noise-XX WebSocket 连接你的个人虚拟机（VM）。

- **全屏应用：** `muse-cli` 打开基于 [OpenTUI](https://github.com/anomalyco/opentui) 的聊天应用，可用快捷键查看聊天、动态、目标、想法、任务、邮件和文件。
- **在 shell 里聊天：** 发送消息，以 JSON 格式获取智能体的回复。
- **便于编写脚本：** 非交互命令输出 JSON，可搭配 `jq`、cron 和其他 AI 智能体使用。
- **完整覆盖：** 常用操作有专用命令，也可以用 `raw` 直接调用全部 457 个网关方法。
- **支持智能体：** 附带智能体技能（skill），让编程智能体代你操作 muse.ai。

## 用编程智能体操作 Muse

向编程智能体提出请求，它可以使用 muse-cli 技能代你运行只读命令。下面的演示中，Droid 的一个工作智能体运行 `muse-cli status` 和 `muse-cli goals`，然后汇报结果。

![Droid agent 使用 muse-cli 检查状态和目标](https://raw.githubusercontent.com/nikships/muse-cli/main/assets/demo-agent.png)

## 登录一次

muse-cli 使用你在浏览器中已有的登录状态，将相关 cookie 保存到 `~/.config/muse-cli/cookies.txt`（权限为 `600`，仅文件所有者可读写），之后直接与 muse.ai 通信。访问令牌可复用至多 15 分钟（保存在权限为 `600` 的 `tokens.json` 中），从而加快命令启动。之后若有命令提示 cookie 已过期，请按本节步骤重新导出。

如果全屏应用无法连接，按 **R** 重试，或按 **L** 重新读取浏览器的登录状态。遇到网关返回 502、503 或 504 时，应用会自动重试；这些错误并不表示登录已失效。

### 最简单，适用于任何系统：Firefox

1. 在 Firefox 中登录 https://muse.ai/。
2. 运行：

```bash
muse-cli auth export
muse-cli status
```

Firefox 以明文保存 cookie，因此无需 Node.js、调试端口或钥匙串授权，也不用关闭 Firefox。成功时会看到类似 `saved 10 muse.ai cookies to ... (from firefox (abc123.default-release))` 的提示。命令会检查所有 Firefox 用户配置，选用最新的登录记录；容器标签页和隐私窗口不在读取范围内。可用 `--browser firefox` 指定只从 Firefox 导出。

### 在 Mac 上（Chrome、Brave、Arc、Edge 或 Chromium）

1. 在浏览器中登录 https://muse.ai/。
2. 运行：

```bash
muse-cli auth export
muse-cli status
```

macOS 会询问一次是否允许 `security` 使用浏览器的 **Safe Storage** 密钥（该密钥用于解密浏览器的 cookie 文件）。点击 **Allow**，或点击 **Always Allow** 以跳过下次提示。不需要 Node.js，也不需要调试端口，浏览器可以关闭。

成功时类似这样（数量会变化）：

```
saved 9 muse.ai cookies to /Users/you/.config/muse-cli/cookies.txt (from chrome (Default))
```

它会读取每个受支持浏览器的每个配置，并使用已登录 muse.ai 的那个。用 `--browser chrome|brave|arc|edge|chromium` 指定。如果另一个配置有可用登录，无法读取的配置会被跳过。只导出对 `muse.ai` 有效的 cookie，不导出仅子域有效的 cookie。过期 cookie 会被忽略，空的或过期的 `hatch_sess` 绝不会替换你已保存的登录。如果读取期间 cookie 数据库不断变化，请关闭浏览器后重试。如果没有任何登录，命令会说明，并保持磁盘上的 cookie 文件不变。随后 `muse-cli status` 会打印 JSON，包含你的 VM id、聊天数量、未读数和身份信息。这说明安装和登录都成功了。

### Linux 或 Windows 上的 Chrome，或 Safari：agent-browser 或手动

只支持在 macOS 上直接读取 Chromium 浏览器的 cookie（Windows 版 Chrome 使用应用绑定加密），不支持直接读取 Safari。找不到受支持的浏览器登录记录，或显式运行 `muse-cli auth export --browser agent-browser` 时，导出工具会尝试通过 [agent-browser](https://github.com/vercel-labs/agent-browser) 从正在运行的 Google Chrome 读取登录状态。如果只在 Safari 中登录，请用 Safari 的网页检查器找到 muse.ai 的 cookie，按[手动复制 cookie](#手动复制-cookie)一节的方法保存。通过 Chrome 导出时，请按以下步骤操作。

#### 1. 安装 cookie 读取工具

该包来自 npm，因此需要先安装 Node.js。

```bash
node --version    # 如果失败，请从 https://nodejs.org 安装 Node.js LTS
                  # 然后打开新终端
npm i -g agent-browser
agent-browser --version
```

`npm i -g` 需要写入 npm 全局 bin 目录的权限。如果报 `EACCES`，选择一种方式并长期使用：配置一个[你拥有的 npm prefix](https://docs.npmjs.com/resolving-eacces-permissions-errors-when-installing-packages-globally)，或用你运行其他全局 npm 工具时的相同权限来安装。然后确认 `command -v agent-browser` 能输出路径。

#### 2. 让 Chrome 共享 cookie

打开 **Google Chrome**，使用你登录 muse.ai 的同一配置。在地址栏粘贴：

```
chrome://inspect/#remote-debugging
```

开启远程调试。复选框的文字是 **Allow remote debugging for this browser instance**。保持 Chrome 打开。

请在 Chrome 已打开且已加载 muse.ai 时开启此选项。只有开关打开后，导出才能看到该窗口。该页面存在于 Chrome 144 及更新版本。

留在这个窗口。用 `--remote-debugging-port` 启动第二个 Chrome 会打开另一个配置，而那个配置没有你的 muse.ai 登录。

#### 3. 在 muse.ai 标签页中保持登录

在同一个 Chrome 窗口中打开 https://muse.ai/ 并登录。保持标签页打开。导出器读取的是当前活动标签页，因此运行下一条命令时，muse.ai 标签页必须在前台。

#### 4. 保存登录

```bash
muse-cli auth export --browser agent-browser
```

Chrome 可能询问是否允许调试连接。点击 **Allow**。如果命令已经失败，点击 Allow 后再次运行。然后运行 `muse-cli status` 检查连接。

命令会在失败时直接打印修复方法。它能识别以下情况：

| 提示 | 处理 |
| --- | --- |
| No running Chrome / remote debugging | 第 2 步的开关未打开。在已打开的 Chrome 中打开它，然后重试。 |
| No muse.ai tab | 第 3 步。在同一窗口中打开 https://muse.ai/ 并保持标签页打开。 |
| No `hatch_sess` | 标签页已打开但你已登出。登录后再次导出。磁盘上已有的 cookie 文件保持不变。 |
| `agent-browser` is not installed | 第 1 步。`node --version`，然后 `npm i -g agent-browser`，然后打开新终端。 |
| Daemon already running | 上一次尝试卡住了。`agent-browser close`，然后 `muse-cli auth export --browser agent-browser`。 |

### 手动复制 cookie

在没有 Node，或不想开启远程调试时使用。

1. 在 Chrome 中打开 https://muse.ai/ 并登录。
2. 打开 DevTools（F12，或 Ctrl+Shift+I）→ **Application** → **Cookies** → `https://muse.ai`。
3. 把 cookie 复制到一行。必须包含 `hatch_sess`。cookie 之间用 `; `（分号加空格）分隔。Netscape cookie jar（curl 写出的格式）和形如 `{"hatch_sess": "..."}` 的 JSON 对象也可以。从 cookie jar 中，muse-cli 只读取 `muse.ai` 的行。

```bash
mkdir -p ~/.config/muse-cli
printf '%s\n' 'hatch_sess=the-value-from-devtools; other_cookie=other_value' > ~/.config/muse-cli/cookies.txt
chmod 600 ~/.config/muse-cli/cookies.txt
muse-cli status
```

## 用法

```bash
muse-cli                                          # 有 Bun 的终端中打开全屏应用，否则进入纯文本聊天
muse-cli tui                                      # 全屏应用（`--demo`：假数据，不接触账号）
muse-cli chat                                     # 纯文本逐行聊天
muse-cli acp                                      # ACP v1 stdio 服务器（`--demo`：假数据，不接触账号；`MUSE_ACP_SETTLE` 设置收尾等待秒数，默认 3）
muse-cli auth export --browser auto               # 导入浏览器登录（任意系统 Firefox，macOS 上 Chromium）
muse-cli threads                                  # 主聊天 + 侧边聊天
muse-cli history --limit 5                        # 最近的消息
muse-cli history --thread <session-id> --limit 5  # 某个侧边聊天
muse-cli send "summarize my unread" --wait 120    # 发送并等待回复
muse-cli send "compare these" --attach chart.png --attach data.csv
muse-cli watch --timeout 60                       # 跟踪智能体实时事件
muse-cli files --limit 20                         # 最近消息中的图片/视频
muse-cli download <seq|message-id|sandbox://...> -o ./out   # 保存智能体生成的文件
muse-cli history --limit 3 --download ./out       # 保存这些消息中的文件
muse-cli send "make a cat video" --wait 300 --download ./out   # 等待聊天安静（15 秒），最多 --wait
muse-cli watch --thread <session-id>              # 跟踪一个侧边聊天

muse-cli search "flight" --limit 10               # 跨聊天搜索消息（--thread 搜索单个聊天）
muse-cli delete-turn <message-id>                 # 删除一轮对话（--thread 指定侧边聊天）
muse-cli delete-message <message-id>              # 删除单条消息（VM 上启用时）
muse-cli unread                                   # 未读数量
muse-cli activity --limit 20                      # 最近的智能体活动
muse-cli feed --limit 5
muse-cli feed-status                              # 还有：feed-prompt
muse-cli feed-react <unit-id> love                # 或 like、dislike
muse-cli goals                                    # 单个目标：muse-cli goal <id>；操作：goal-actions <id>
muse-cli ideas                                    # 单个想法：muse-cli idea <id>
muse-cli idea-exec <idea-id>                      # 让智能体执行这个想法

muse-cli tasks                                    # 计划任务（提醒、周期任务）
muse-cli task-runs --job <task-id> --limit 5      # 最近的运行；不带 --job 则显示所有任务
muse-cli task-run <task-id>                       # 立即运行一个计划任务
muse-cli task-pause <task-id>                     # 暂停周期任务；用 task-resume <id> 恢复
muse-cli task-delete <task-id>                    # 删除一个计划任务

muse-cli connectors --connected                   # 集成（--search Q，或单个：connector <id>）
muse-cli connector-webhooks <id>                  # webhook 来源（--account <account-id>）
muse-cli connector-reconnect <id>                 # 重连 URL（--account <account-id>）

muse-cli spaces                                   # 列出你的 Muse Spaces
muse-cli space-rename <slug> "new name"           # 重命名一个 Space
muse-cli space-side-chat <slug-or-id>             # 获取/设置关联的侧边聊天（--set <id> | --clear）
muse-cli space-share <slug>                       # 分享状态（--settings、--review）
muse-cli space-export <slug> -o ./out/            # 把 Space 下载为独立 HTML（末尾 / 会创建目录）
muse-cli space-template publish <slug>            # 还有：withdraw <slug>、tables <slug>、card <link>

muse-cli voices --gender F --accent British       # 声音目录；还有 --search、--tone
muse-cli voice                                    # 智能体当前的声音
muse-cli email                                    # Muse Mail：邮箱 + 会话线程（--cursor 获取更多）
muse-cli email-thread <thread-id>                 # 一个会话线程中的消息；还有 email-message <id>
muse-cli email-attachment <message-id> 0 -o ./out # 保存第 0 个附件
muse-cli peers                                    # Trusted Network 状态和已连接的智能体
muse-cli peers-suggestions --search "name"        # 还有：peers-inbox、peers-accept、peers-connect、peers-confirm、peers-invite-link
muse-cli nodes                                    # 已配对的设备；用 node-rename <id> "name" 重命名
muse-cli travelers                                # 已保存的 traveler 配置
muse-cli avatar                                   # 头像资源（--videos 获取头像视频）
muse-cli export-data -o ./out                     # 把智能体的所有数据下载为 ZIP

muse-cli session-start --title "trip planning"    # 新建侧边聊天
muse-cli session-rename <id> "new title"
muse-cli session-archive <id>                     # 还有：pin、unpin、unarchive、delete
muse-cli seen <thread-id>
muse-cli wake
muse-cli raw <method> --body '{}'                 # 直接调用任意一个网关方法（共 457 个；--param、--query、-o）
```

`send --attach FILE` 会随消息上传本地文件。重复使用该选项可按顺序发送多个文件。
请选择非空的普通文件，编码前总大小须小于 10 MiB。智能体会收到文件名和内容，
本地目录路径不会上传。消息正文中的路径仅作为文本发送。可与 `--thread`、
`--wait` 和 `--download` 一起使用。

### 全屏应用

在终端中，`muse-cli` 会打开基于 [OpenTUI](https://github.com/anomalyco/opentui) 的全屏应用。它需要 [Bun](https://bun.sh) 1.3.14 或更新版本；缺少 Bun 时，`muse-cli tui` 会提示安装。每个版本首次运行时，应用会复制到 `~/.cache/muse-cli/tui` 并安装依赖，只需几秒。

- 回复会随生成进度实时显示，支持 Markdown、代码块和附件。点击回复中的 **Download**，或在 **Files** 标签页选中文件并按 `Enter`，即可保存到 `~/Downloads/muse`。
- `Tab` 聚焦聊天列表。列表未停靠时，它会覆盖在当前视图上，而不重排内容。`Ctrl+B` 固定或隐藏列表；`Ctrl+N` 新建侧边聊天。
- `Ctrl+K` 跳转到任意聊天、Space 或操作。`Alt+1` 到 `Alt+7` 分别打开 Chat、Feed、Goals、Ideas、Tasks、Mail 和 Files。输入 `/` 查看命令，按 `F1` 查看所有快捷键。
- `Ctrl+C` 清空消息框，消息框为空时退出。
- 按 `Ctrl+R`，或在命令面板中选择 **Quote a message…**，可打开引用消息选择器。如果已选中同一条消息中的文字，按 `Ctrl+R` 会直接引用整条消息。消息框上方会显示引用预览（按 `Esc` 取消），发送后引用内容会显示在回复气泡上方。
- 拖选消息中的文字，松开鼠标即复制到剪贴板。终端转发 `Cmd+C` 或 `Ctrl+Shift+C` 时，这两个键也会复制选中内容；`Ctrl+Shift+Insert` 同样可以。没有选中文字时，这些快捷键会打开消息选择器，也可以按 `Ctrl+K` 后选择 **Copy a message…**。在本机运行时直接写入系统剪贴板；通过 SSH 使用时，需要外层终端支持并允许通过 OSC 52 写入剪贴板。在 tmux 中，还需在 `~/.tmux.conf` 中启用 `set -g allow-passthrough on`。
- 按 `Ctrl+T`（或点击状态栏中的 **Call Muse**）可发起或挂断与 Muse 的语音通话，媒体经 ICE-TCP 传输。发起通话需要聊天视图处于打开状态且没有浮层；挂断在任何位置都可以。命令面板中也有这两项。运行 `MUSE_CLI_VOICE_COSMOS=0 muse-cli tui` 可用本地 WebRTC 回环检查音频链路。WebRTC 组件需要 Python 3.11+，一键安装脚本已包含；其他安装方式会在首次通话时自动安装（状态栏显示 **Installing voice…**），装好后自动连接。也可手动安装：`pip install 'muse-cli[voice]'`、`uv tool install --upgrade 'muse-cli[voice]'` 或 `pipx install --force 'muse-cli[voice]'`。macOS 上直接使用默认输入设备和扬声器，内置回声消除，因此笔记本外放也能用；请为终端授予输入设备权限。Windows 走同一条路径，但未测试。Linux 上装有 `arecord` 和 `aplay` 时，Cosmos 会为每次通话创建临时 PulseAudio 回声消除设备，失败时退回普通设备；缺少这两个工具则需要 PortAudio（`libportaudio2`）。设备初始化错误会写入 `~/.config/muse-cli/tui.log`。
- 有待审批的请求时，应用会自动打开审批面板，并在消息框上方显示操作摘要。按 `PgUp` / `PgDn` 滚动查看详情，按 `←` / `→` 选择选项，再按 `Enter` 提交。按 `Esc` 关闭面板，按 `F2` 重新打开。如果请求内容有变，请重新查看并选择。即使离线，过期请求也会清除。只有所有选项都能完整显示在屏幕上时，才能提交决定。
- 按 `Ctrl+G`（或点击消息框中的 🎙）开始听写，再按一次或再点一次停止。麦克风正在启动或正在等待最终文本时，同样的操作可取消。命令面板中也有这两项。输入的音频会发送到 Voyager 转写。实时文本显示在消息框上方，最终文本写入消息框，供你编辑后再发送。
- 听写与通话使用同样的方式打开麦克风：macOS 和 Windows 通过 PortAudio 使用默认输入设备，依赖同一个 `voice` 组件（缺失时首次使用会自动安装）。请在系统设置 → 隐私与安全性 → 麦克风 中为终端授予权限；没有权限时 macOS 只会录到静音，应用会提示。Linux 上有 `arecord`（alsa-utils）时使用它，否则使用 PortAudio。

`muse-cli tui --demo` 使用模拟数据，不会连接 muse.ai。设置 `MUSE_CLI_UI=plain` 后，不带参数运行 `muse-cli` 会打开纯文本聊天，而不是全屏应用。如果没有 Bun，或标准输入或标准输出未连接终端，`muse-cli` 也会打开纯文本聊天。问题会记录在 `~/.config/muse-cli/tui.log`。

### 纯文本聊天

`muse-cli chat` 输出纯文本，每条消息一行，因此很适合屏幕阅读器。它会恢复你上次使用的对话；在其中输入 `/help` 可查看 `/chats`、`/open N`、`/main`、`/new`、`/history` 和 `/login`。上面的任何命令也可以加前导斜杠运行（`/status`、`/goals`、`/files` 等），并支持 `<TAB>` 自动补全。

其他所有命令都输出 JSON。你的 VM 会从会话中自动发现，首次运行时会生成随机设备 id。

有些功能按账号逐步开放。如果你的账号尚未开通相应功能，命令会退出并报告具体的网关错误，例如 Muse Mail 的 `email_not_enabled`。`peers` 会报告 Trusted Network 已关闭，而不会因此失败。`export-data` 会将 ZIP 文件流式写入磁盘（文件名由服务器决定），无需把整个文件载入内存。

把它接入其他工具：

```bash
muse-cli send "what's on my calendar today?" | jq -r .reply.text
```

## 工作原理

![muse-cli 如何连接](https://raw.githubusercontent.com/nikships/muse-cli/main/assets/how-it-works.webp)

![muse-cli 连接流程](https://raw.githubusercontent.com/nikships/muse-cli/main/assets/flow.webp)

完整的协议说明见 [docs/PROTOCOL.md](docs/PROTOCOL.md)，其中包括方法表和逆向分析时发现的服务器特殊行为。

## 文档

| 资源 | 说明 |
|------|-------------|
| [skills/muse-cli/SKILL.md](skills/muse-cli/SKILL.md) | 智能体技能：安装检查、认证设置和命令参考 |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | 网关协议参考：认证流程、Noise 传输、分帧和方法的特殊行为 |
| [routes.json](src/muse_cli/routes.json) | 全部 457 个网关方法及其路径和服务 |
| `muse-cli raw --help` | 查看如何直接调用任意网关方法 |

## 开发

```bash
git clone https://github.com/nikships/muse-cli.git
cd muse-cli
uv run muse-cli --help
uv run python -m unittest discover -s tests   # 单元测试（不需要网络）
cd src/muse_cli/tui && bun install && bun test && bunx tsc --noEmit   # 应用测试
MUSE_CLI_TUI_DIR=$PWD uv run muse-cli tui --demo   # 从本地源码运行应用
```

```
muse-cli/
assets/              README 插图（由 Muse Image 生成）和应用截图
docs/PROTOCOL.md     用于重新推导的协议参考
docs/TUI.md          全屏应用及其 bridge 协议
scripts/             发布版本号提升（CI 使用）、路由表提取器
site/                落地页（Firebase Hosting）
skills/muse-cli/     agent skill
src/muse_cli/
  cli.py             参数解析、命令和本地聊天附件
  chat.py            纯文本交互聊天（`muse-cli chat`）
  tui.py             启动全屏应用（查找 Bun、缓存应用）
  tui/               全屏应用：基于 OpenTUI 和 Bun 的 TypeScript
  bridge.py          通过 JSON Lines 在应用与 muse.ai 之间传递消息
  acp.py             通过 stdio 提供 ACP v1 JSON-RPC 2.0 服务器（`muse-cli acp`）
  demo.py            `muse-cli tui --demo` 和 `muse-cli acp --demo` 使用的模拟数据
  browsers.py        从 Firefox，或 macOS 上的 Chromium 浏览器读取 muse.ai 登录
  gateway.py         网关客户端（认证、Noise 传输、订阅）
  update.py          每日更新提示和 `muse-cli update`
  skill.py           安装和更新随包发布的智能体技能
  routes.json        从 Web 客户端提取的 457 个网关方法
  desc0.bin          用于划分传输消息帧的 Protobuf 描述符
  desc1.bin
tests/               单元测试（不需要网络）
install.sh           macOS 和 Linux 一键安装脚本（uv、CLI、技能、Bun）
install.ps1          Windows PowerShell 版安装脚本
pyproject.toml
```

发布流程和贡献者说明见 [AGENTS.md](AGENTS.md)。合并到 `main` 即发布一个版本；只改动 README、`assets/` 或网站的推送不会发布。

## 安装说明

- 登录步骤见上文的[登录一次](#登录一次)。Cookie 保存在 `~/.config/muse-cli/cookies.txt`（权限为 `600`）。访问令牌和网关令牌缓存在 `tokens.json`（权限为 `600`）中，有效期为 15 分钟；服务器拒绝时会重新获取。
- 在任何系统上，`auth export` 都能读取 Firefox 的 `cookies.sqlite`，其中保存的是明文 cookie。在 macOS 上，命令会先尝试使用登录钥匙串中的浏览器 Safe Storage 密钥，解密 Chromium 浏览器保存的 muse.ai cookie。若找不到这两类登录记录，命令会通过 [agent-browser](https://github.com/vercel-labs/agent-browser) 读取 Google Chrome 的登录状态。这需要 Chrome 保持打开、允许远程调试（`chrome://inspect/#remote-debugging`），且已登录的 muse.ai 标签页在前台。
- 请遵守 muse.ai 的条款和速率限制。内部 API 不区分版本，随时可能变化。若调用失败，请以最新的应用包为准，重新分析协议。

## 贡献

欢迎提交 issue 和 PR。如果协议发生变化，请记录哪个方法不再可用，并附上服务器返回的新错误信息。

<a href="https://github.com/nikships/muse-cli/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=nikships/muse-cli" />
</a>

## 许可证

MIT 许可证。见 [LICENSE](LICENSE)。

---

<div align="center">

[![Star History Chart](https://api.star-history.com/svg?repos=nikships/muse-cli&type=Date)](https://star-history.com/#nikships/muse-cli&Date)

</div>
