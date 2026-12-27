# AI Usage Widget · AI 用量小组件

[![最新版本](https://img.shields.io/github/v/release/Atetra2007/ai-usage-widget?label=release)](https://github.com/Atetra2007/ai-usage-widget/releases/latest)
[![下载量](https://img.shields.io/github/downloads/Atetra2007/ai-usage-widget/total?label=downloads)](https://github.com/Atetra2007/ai-usage-widget/releases)
![Windows 10 / 11](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6)
[![MIT](https://img.shields.io/github/license/Atetra2007/ai-usage-widget)](LICENSE)

[English](README.en.md) | 中文 · [下载最新版](https://github.com/Atetra2007/ai-usage-widget/releases/latest) · [更新日志](CHANGELOG.md)

一个 Windows 小组件，实时显示 **Claude**、**Codex**、**Antigravity** 的剩余额度，以及**本地大模型**（Bionic / LM Studio / Basalt）的生成速度和 token 用量。可以浮在桌面上、嵌在任务栏里，或者只放托盘图标；额度快用完时提醒你换个工具，还能在几个 Codex 账号或空间之间手动切换（不用退出再登录），在 LM Studio 或 Basalt 的几个本地模型之间一键切换。

> **v1.3.0 新增**：Codex 额度用尽自动切号（仅 Codex、默认关闭），剩 5% 本机零消耗预存进度，复用商店版桌面端自带 `codex.exe` 后台沿原对话续跑并在完成后重开桌面端（无需另装 CLI）。[全部更新日志](CHANGELOG.md)

![桌面模式：烟灰、白雾、悬浮三种样式的胶囊和展开的卡片](docs/preview_zh.png)

<p align="center"><img src="docs/taskbar_zh.png" width="760" alt="任务栏模式：条嵌在托盘左边，点一下在上方弹出卡片"></p>
<p align="center"><sub>任务栏模式：条嵌在托盘左边，点一下在上方弹出卡片</sub></p>

## 功能

**看用量**

- **Claude / Codex 额度**：5 小时窗口和每周额度还剩多少、重置倒计时、今日和累计 token。进度条表示已经用掉的部分，上面的细竖线表示按时间均匀消耗应在的位置，越过它说明用快了，还会预测什么时候用完。
- **Antigravity 额度**：Gemini 一组、Claude · GPT 一组，各自的 5 小时和每周额度还剩多少、重置倒计时，同时只读本机会话数据库按组统计今日和累计 token。Antigravity 开着时每分钟更新，关掉后显示最后一次读到的数据。胶囊、任务栏和托盘上优先显示 Gemini 组，悬停看两组。
- **Codex 多账号**：在一台电脑上切换几个 Codex 账号时，每个号的额度分开显示（当前登录的号在上面，其他号列在下面），快用完时提示切到还有余量的号。某个号的周额度用完后，5h 还剩多少都用不了，切号列表里它的 5h 数字会一起标红。切号列表展开后的 `5h` / `周` 行会显示满额估算（`≈token/$`，悬停看依据和官方 API 折算说明，设置里可开关）。
- **本地模型**：生成时显示速度、空闲时归零，最近 90 秒速度曲线，MTP 接受率，显存占用，今日和累计 token。
- **智能提醒**：快用完时，有本地模型就提示「简单任务交给本地」，同时有 Claude 和 Codex 就提示另一个还剩多少；Antigravity 里还有余量时优先提示它（Claude · GPT 那组有同样的 Claude 模型）。

**放在哪、长什么样**

- **三种显示位置**（设置 → 显示位置，切换不用重启）：
  - **桌面**：浮在桌面上，拖动松手自动吸附到屏幕边缘、四角或上下边中间；胶囊右侧小圆点切换「悬停展开 / 只显示胶囊」。
  - **任务栏**：嵌在托盘左边的空白处，双行 / 单行 / 环形三种样式，文字跟任务栏深浅色，点一下在上方弹出卡片。放不下、任务栏自动隐藏时自动改用托盘图标，空出位置后自动回来。
  - **托盘**：每个来源一个图标，圆环是 5 小时用量，中间的数字是还剩多少，悬停看详情，左键打开卡片。
- **四种样式**：烟灰、白雾、悬浮（全透明，只有文字），以及 Win11 Fluent 风格的亚克力（模糊的桌面壁纸做底，跟随系统深浅色和强调色）。
- 全屏游戏 / 视频时自动隐藏，不占任务栏按钮，中英双语。

**少动手**

- **一键登录 Claude Code**：没登录或登录过期时，Claude 一栏下面会出现「登录」，点一下打开命令行窗口和浏览器，授权后马上显示额度，不用自己敲命令。
- **Codex 切号与自动续跑**（默认关闭）：保存几个账号或空间，点一下就能切换，对话、项目和设置都共用；不再用的号可以在设置里删掉。登录信息加密保存在本机。可按需开启**仅限 Codex** 的「额度用尽自动切号」和「切号后后台自动续跑原对话」：剩 5% 零消耗预存进度，0% 自动切到余量最高的身份并直接复用桌面端自带的 `codex.exe` 续跑（无需另装 CLI），跑完自动重开桌面端。[用法](#codex-手动切号)
- **本地模型切换**：卡片里点本地模型的状态行，就会列出 LM Studio 里的全部模型（服务没开也能列），点「加载」就换过去：先卸掉正在用的，再按 LM Studio 里给这个模型保存的设置加载。用 Basalt 时列出它配置的全部模型，切换中显示进度。正在生成时会先问一句。没加载时点「加载」，加载的是上次那个。
- **右键菜单**：在小组件或托盘图标上右键，不用打开卡片就能切 Codex 身份、切换 / 卸载本地模型、换显示位置。卡片关着时，切号或加载完成会弹一条系统通知。
- **自动识别 + 手动勾选**：第一次启动自动勾选识别到的来源并展开主卡片，顶部提示可进入设置修改；没有识别到时显示使用条件和「重新检测」。只有 Claude Code 本机日志、没有订阅登录也能识别并显示 token 用量。只显示勾选的项目；只勾一项时会显示更多细节。可开机自启。

<p align="center"><img src="docs/settings_zh.png" width="460" alt="设置"></p>

## 安装

1. 到 [Releases](../../releases) 下载最新的 `AIUsageWidget-vX.Y.Z-win-x64.zip`
2. 解压到任意文件夹（比如 `D:\Apps\AIUsageWidget`）
3. 双击 `AIUsageWidget.exe`，第一次会弹出设置，确认要显示的内容即可

> exe 没有代码签名，第一次运行 Windows 可能提示「Windows 已保护你的电脑」：点「更多信息」→「仍要运行」。

系统要求：Windows 11（Windows 10 也能用，但透明效果可能不同）；需要 WebView2 运行时（Win11 自带）。

## 让各项数据出现

| 项目 | 需要什么 |
|---|---|
| Claude 额度 | 安装 [Claude Code](https://docs.claude.com/en/docs/claude-code/setup)，用订阅账号（Pro / Max）登录一次（装好后可以直接点小组件里的「登录」）。小组件读取它的登录凭证查询额度，之后不用 Claude Code 也行。 |
| Claude 今日 token | 读取 Claude Code 的本机会话日志；API key / 中转站用户没有订阅登录时也能显示今日、累计 token 和七天柱状图，此时不显示订阅额度。网页版等不在本机留日志的聊天不计入 token；订阅额度百分比是所有入口共用的。 |
| Codex | 用 Codex（CLI 或 App）生成本机会话日志即可统计 token，API key / 中转站用户也可用；没有订阅额度时显示「暂无数据」。订阅用户默认还会用登录信息查询实时额度（设置里「Codex 实时额度」可以关掉），并从本机会话日志自动估算 5h / 周满额（`≈token/$`，设置里可关闭）；只有每周额度的套餐显示为「每周额度」。 |
| Antigravity | 装好 [Antigravity](https://antigravity.google/download) 并登录。小组件只读地问本机上 Antigravity 自己的后台服务（不联网、不用另外登录），所以只有 Antigravity 开着时才更新，关掉后显示最后一次的数据（保留 7 天）；同时只读本机会话数据库按组统计今日和累计 token（同样不联网、不读登录令牌）。 |
| 本地模型 | 用 [LM Studio Bionic](https://lmstudio.ai) 或 LM Studio 跑 GGUF 模型。其他 llama.cpp 服务器可在 `settings.json` 的 `local_log_dirs` 里加日志目录。 |
| Basalt | 装好并在跑的 Basalt 推理服务（默认 `127.0.0.1:8080`，安装在 `D:\AI\Basalt`；不一样的话改 `settings.json` 里的 `basalt_url` 和 `basalt_dir`）。检测到它就用它的 `/health`、`/slots` 读实时状态，从它的服务日志统计 token；`dual.ps1` 配了几个模型时全部列出来，点「加载」就切换过去（`/v1/load`）；「卸载」只卸模型（`/v1/unload`），服务继续开着；服务没开时「加载」会先运行它自带的 `scripts\dual.ps1 start`（旧安装是 `start.ps1`）。 |
| 切换本地模型 | LM Studio（Bionic 用的也是它的引擎）。小组件通过 LM Studio 本机的接口（`127.0.0.1:1234`）和它自带的 `lms` 命令列出、加载、卸载模型，服务没开时会自动启动。加载时用 LM Studio 里给每个模型保存的设置。 |
| 显存 | NVIDIA 显卡（通过 `nvidia-smi`）。 |

## 用法

- 鼠标悬停展开，移开 2.5 秒后收起；「固定」让卡片一直展开。
- 胶囊最右的小圆点：实心 = 悬停展开，空心 = 只显示胶囊。
- 拖动胶囊移动位置，松手自动吸附（离边距离在设置里调，吸附距离在 `settings.json` 的 `snap_distance`）。
- 放在屏幕下半边时向上展开，右半边时固定右边缘。
- 「设置」里可以勾选显示内容、换显示位置、换样式、开机自启、换语言。
- 放在任务栏上时：点一下展开卡片（设置里可以改成悬停展开），悬停先显示一行一个来源的摘要；位置由程序自动摆，不能拖。
- 右键小组件或托盘图标：切号、切换 / 卸载本地模型、刷新、设置、换显示位置、退出。

## Codex 手动切号

默认关闭，目前只支持微软商店版 Codex。开始前先退出 Cockpit Tools 这类切换工具：它们会抢同一份 refresh token，导致 `refresh_token_reused`，它们开着时小组件也会拒绝切换。

1. 在设置里打开「Codex 手动切号」。
2. Codex 列表下面提示「当前登录还没保存」时，点「保存」。
3. 在设置里点「添加身份」。小组件会加密保存当前登录并移走 `auth.json`（不会吊销令牌），Codex 就会显示登录页。
4. 登录另一个账号，选好空间，回到小组件点「保存」。需要几个身份就重复几次。登录同一个账号的另一个空间时，要在浏览器的选择页面选那个空间；登录另一个账号时，可以把登录页地址复制到无痕窗口。

之后在列表里点「切换」就行。Codex 开着时会先问你，确认后关闭并以新身份重新打开，进行中的任务会中断。

**额度用尽自动切号与后台续跑（可选，仅 Codex，默认关闭）**：在设置里打开「Codex 手动切号」后，会出现两个子开关：

- **额度用尽自动切号（仅 Codex）**：当当前账号的 5 小时或周剩余额度归零（且未到重置时间）时，先倒计时提示（可「立即切换」或「取消」，取消后同一窗口不再重复触发），再从已保存、令牌有效且双窗口都有余量的身份里自动选综合余量最高的一个切换。剩 5% 时会先在本机零消耗预存一次进度快照（合并已有断点、`PROGRESS.md`、`git status / diff --stat` 和活跃对话末尾摘要，脱敏存在数据目录 `codex_handoffs\`，不写入项目目录，不消耗旧号 token）。
- **切号后后台自动续跑原对话**：开启后，切号前关闭桌面端，后台直接复用微软商店版 Codex 桌面端自带的 `codex.exe`（自动探测 `%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe` 与运行中进程路径，装有 AIProxyGuard 时优先走其专用出口；**无需用户另装 Node.js / npm 版 CLI**），沿原对话跑完这一轮后立即退出并重新打开桌面端；中途再撞限流会自动保存并链式切往下一个身份，单轮自动按已保存账号数量适配（无论 2 个还是 10 个以上，每个身份单轮最多切一次、防回跳；也可在 `settings.json` 用 `codex_auto_max_hops` 设固定上限），少于 2 个已保存账号时自动提示并暂停，全部用尽自动停止并通知，卡片里可随时点「停止」。关闭此开关（或本机找不到 `codex.exe`）时，仅保存进度并自动切号重开桌面端。
- **风控与冲突保护**：检测到 Cockpit Tools、外部 `codex` 命令行或未保存登录时会暂停拦截；内置冷却时间与手动切号互斥。正常使用仍建议避免多个号 7×24 小时连续打满。

账号换了、某个号不再用：在设置里点开「已保存的账号」，在那个号后面点「删除」，再确认一次。正在用的号不能删，先切到别的号。删掉的登录信息会先放进 `codex_vault\backups`，删错了可以按下面「切号后 Codex 要求重新登录」里的办法恢复。

列表显示的百分比是**剩余**额度，剩不到 30% 变黄，剩不到 10% 变红（阈值可在 `settings.json` 改，`warn_percent` / `danger_percent` 按已用算）；周额度显示 0% 时，同一行的 5h 数字不管剩多少都变红，周额度重置后恢复。点开账号行展开详情时，`5h` / `周` 倒计时后会显示满额估算（`≈token/$`），悬停主卡倒计时行、账号行或详情行可看估算依据和误差范围。没登录的身份约 10 分钟查一次额度。保存着、没在用的身份，访问令牌还剩不到 2 天时小组件会自动换新（开机时和平时都会检查），切过去就不会显示「登录已过期」；设置 → 已保存的账号 → 「刷新全部令牌」可以立刻全部换新。正在用的号由 Codex 自己刷新，小组件不碰。别的切换工具里也存着同一个号、或 Cockpit Tools 开着时不换，免得抢同一份 refresh token。

> 不要在 Codex 里点「退出登录」，那会吊销令牌，这个身份就得重新登录。切号只是省去重新登录，请遵守 OpenAI 的条款，不要用它规避用量限制或与他人共用账号；是否合规由你自己负责。

## 常见问题

- **Claude 显示「令牌已过期」「令牌刷新失败」或「额度接口 HTTP 401」**：下面有「登录」一行时点它重新登录；没有的话在终端运行一次 `claude`。设置里打开「Claude 令牌过期时自动刷新」可以少遇到。
- **Claude 显示「Claude Code 登录已过期」**：Claude Code 的登录有最后期限，过了就换不了新令牌。点 Claude 一栏下面的「登录」，在浏览器里授权就会恢复；也可以在终端运行 `claude`，输入 `/login`，小组件 30 秒内恢复。只在 Claude 桌面版里重新登录不算：桌面版的登录是另一份，小组件读的是 Claude Code 的 `~/.claude/.credentials.json`。
- **本地模型速度后面写着「估算」**：读不到 llama.cpp 的 `/slots` 接口（Bionic 内置服务器需要密钥），生成中先显示最近几次的平均速度，每条回复结束后更新为真实速度。
- **小组件不见了**：全屏玩游戏 / 看视频时会自动隐藏，退出全屏就回来。如果一直不出现，可能是程序退出了：重新打开它；反馈问题时请附上数据目录里的 `error.log`。
- **托盘图标看不到**：Win11 默认把新图标收进任务栏右边的「^」里。点开「^」，把图标拖到任务栏上就能一直看到；也可以在 Windows 设置 → 个性化 → 任务栏 → 其他系统托盘图标 里打开。
- **设成了任务栏，却显示成托盘图标**：任务栏上放不下（任务按钮太多）、任务栏设成了自动隐藏、或任务栏不在屏幕底部时，会暂时改用托盘图标，设置里会写明原因；空出位置后自动回到任务栏。目前只放在主显示器的任务栏上。
- **杀毒软件或 SmartScreen 拦截**：exe 没有代码签名。可以用 Release 页面上的 SHA256 核对下载的文件，或者从源码运行。
- **Codex 用了好几个账号**：小组件读 `~/.codex/auth.json` 认出当前登录的号，再用额度窗口的重置时间区分日志里各个号的记录，切号后也不会把两个号的额度混在一起。用 Cockpit Tools、cc-switch、codex-switch 这类切换工具时，会自动找它们保存的其他账号一起查询实时额度；找不到的话，其他号显示最后一次使用时的额度。工具把账号存在别的地方时，可以在 `settings.json` 的 `codex_auth_files` 里填文件或文件夹路径；`codex_labels` 可以给账号起名字，例如 `{"me@example.com": "主号"}`。
- **两个 Codex 号的用量一起涨**：v1.2.0 及以前的版本里，刚开始用的号和一个闲置的号可能被认成同一个，正在用的号的用量会同时记到闲置的号上。升级到最新版即可，错记的数据会在下一次查询那个闲置的号时自动清掉。
- **切号时提示「还有 Codex 命令行在运行」**：终端里还开着 `codex`，小组件不会替你关，结束它再切换。
- **切号后 Codex 要求重新登录**：这个身份的令牌失效了（比如太久没用，或被别的工具用过）。登录同一个号和空间，回到小组件点「保存」就会更新。加密备份在数据目录的 `codex_vault\backups`，把备份复制成 `codex_vault\<文件名最后的 ID>.dpapi` 可以恢复。
- **本地模型列表是空的**：列表来自 LM Studio 自带的 `lms` 命令（`%USERPROFILE%\.lmstudio\bin\lms.exe`，打开过一次 LM Studio 就会装好），没有它时只能在 LM Studio 服务开着时读到。新下载的模型要等 LM Studio 自己能看到它，才会出现在列表里。
- **想改加载时的上下文长度等参数**：在 LM Studio 的「我的模型」里改这个模型的默认加载设置，小组件下次加载它时就会用新的设置。
- **端口 8765 被占用**：在 `settings.json` 里改 `http_port`，或把 `http_enabled` 设为 `false`。

## 隐私与说明

- **所有数据都在你的电脑上。** 网络请求只发给 Anthropic 和 OpenAI：向 `api.anthropic.com` 查询 Claude 额度，Claude 令牌过期时向 `platform.claude.com` / `console.anthropic.com` 换新（可以关掉）；向 `chatgpt.com` 查询 Codex 额度（Codex 的 `/status` 用的同一个接口）。打开「Codex 手动切号」后，还会向 `chatgpt.com` 查一下空间名（Codex 桌面版用的同一个接口，每个身份大约一天一次）。没有任何统计上报。
- Codex 额度查询只读取登录令牌，不会刷新或改写 `auth.json` 和切换工具里的任何文件（只有打开「Codex 手动切号」时，小组件会给 `codex_vault` 里保存着、没在用的身份换新令牌，请求只发给 `auth.openai.com`），令牌也不会写进小组件的数据文件（`codex_accounts.json` 只存账号邮箱和额度，`codex_windows.json` 只存窗口 token 统计和归属哈希，不存邮箱和令牌）。不想联网查询可以在设置里关掉「Codex 实时额度」，只读本机会话日志；不想读取切换工具里的账号，把 `settings.json` 的 `codex_other_accounts` 设为 `false`。
- Codex 满额估算（设置里的「Codex 满额估算（token / 美元）」，或 `settings.json` 的 `codex_dollar`）只读本机会话日志并按官方 API 价折算；可在 `settings.json` 用 `codex_prices` 覆盖或补充单价、用 `codex_fast_multiplier` 调整 Fast 档倍率。**局限**：网页版、云端任务或其他电脑的用量不在本机留日志，会让对应窗口的满额被估低；美元数值是按 API 价折算的等价算力，不是实际花费。
- 只有打开「Codex 手动切号」并点按钮（或你手动开启「额度用尽自动切号」且额度归零）时，小组件才会改写 `auth.json`。自动切号时本机零消耗保存的交接摘要放在数据目录的 `codex_handoffs\` 下，已自动脱敏且不含令牌；续跑时只调用官方客户端自带的 `codex.exe` 并移除 API Key 环境变量（不会误走 API 计费），不修改 `config.toml`。保存的登录信息用 Windows DPAPI 加密放在数据目录的 `codex_vault`，绑定当前 Windows 用户：文件被拷走也解不开，但以你的身份运行的程序可以解密。正在使用的 `auth.json` 仍是 Codex 自己的明文文件。令牌不会上传到除 OpenAI 以外的地方，也不会出现在 `/status.json` 里。切号只是省去重新登录，请遵守 OpenAI 的条款，不要用它规避用量限制或与他人共用账号。
- Claude 和 Codex 的额度接口都是官方客户端内部使用的**非公开接口**，随时可能变化或失效。
- Antigravity 的额度只问本机 `127.0.0.1` 上 Antigravity 自己的后台服务（端口和校验码从它写在 `~/.gemini/antigravity/daemon` 里的文件读），token 用量只读本机 Antigravity 会话数据库，不联网，不读 Google 登录令牌，校验码也不写进小组件的数据文件（`antigravity_last.json` 只存百分比、重置时间和模型到分组的映射）。这同样是**非公开接口**，Antigravity 更新后可能失效。
- 访问令牌过期时，小组件默认按 Claude Code 的方式刷新并写回 `~/.claude/.credentials.json`（写前会备份为 `.credentials.json.bak`）。极少数情况下和 Claude Code 同时刷新可能需要重新登录一次；不想要可以在设置里关掉，关掉后令牌过期时会提示你运行一次 `claude`。
- 本地模型的逐字实时速度需要读取 llama.cpp 的 `/slots` 接口；Bionic 的内置服务器需要密钥，读不到时生成中显示的是最近几次的平均速度（标注「估算」），每条回复结束后用真实速度更新。
- 本地模型的列表、加载和卸载只和本机的 LM Studio 或 Basalt 打交道（`127.0.0.1` 上的接口、`lms` 命令、Basalt 自带的启动脚本），不联网。
- 本项目与 Anthropic、OpenAI、Google、LM Studio 无关。

## 数据位置

- exe 版：`%LOCALAPPDATA%\AIUsageWidget`（设置 `settings.json`、窗口位置、每日用量历史、日志；`codex_windows.json` 存近 60 天 Codex 窗口统计，不含邮箱和令牌；切号保存的加密登录信息在 `codex_vault`；自动切号生成的脱敏进度交接摘要在 `codex_handoffs`；记下的本地模型列表和上次用的模型在 `lmctl.json`）。在 exe 旁边放一个空的 `portable.txt` 就改为便携模式，数据存在 exe 旁的 `data\`。
- 源码版：仓库里的 `data\`（已在 .gitignore 里）。
- 本机 JSON 接口：`http://127.0.0.1:8765/status.json`（`settings.json` 里 `http_lan: true` 可让局域网设备访问）。

## 从源码运行 / 打包

需要 Python 3.11–3.13（pywebview 依赖的 pythonnet 暂不支持 3.14）。

```bat
setup_dev.bat      :: 在仓库里建 .venv 并安装依赖
start_widget.bat   :: 启动（无控制台）
debug_widget.bat   :: 带控制台和开发者工具启动
build_exe.bat      :: 用 PyInstaller 打包到 dist\AIUsageWidget\
.venv\Scripts\python -m unittest discover -s tests   :: 运行测试（切号测试只用假令牌和临时目录）
```

发布新版本：改 `app/main.py` 里的 `VERSION`，在 `CHANGELOG.md` 顶部写好这个版本的更新内容，然后双击 `publish.bat`。它会提交、推送并打上 `v*` 标签，GitHub Actions 随后自动打包，用 CHANGELOG 里对应的段落作为 Release 说明（见 `.github/workflows/release.yml`）。

代码结构：

```
app/
  main.py          采集调度、窗口、透明/吸附/全屏隐藏、显示位置
  taskbar.py       任务栏模式：读任务栏位置、摆在托盘左边、保持在任务栏上面
  tray.py          托盘图标、右键菜单、系统通知
  settings.py      设置、自动识别、开机自启
  paths.py         资源与数据目录
  providers/       每个数据来源一个模块（claude / codex / antigravity / local / gpu），codex_switch.py 是手动切号，codex_auto.py 是仅限 Codex 的自动切号、进度保存与后台续跑，lmctl.py 是本地模型加载 / 切换，basalt.py 是 Basalt 的采集和加载 / 切换 / 卸载
  ui/index.html    界面（含中英文案）
tests/             各数据来源、切号、任务栏、设置和本地模型切换的测试
```

想加新的数据来源：在 `providers/` 里写一个带 `detect()` 和采集类的模块，再在 `settings.py` 和界面里注册即可。

## 许可

[MIT](LICENSE)
