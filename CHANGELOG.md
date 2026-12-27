# 更新日志 · Changelog

每个版本的说明会自动出现在 GitHub Release 页面上。
Each section below becomes the notes of the matching GitHub release.

## v1.3.1 — 2026-12-27

**修复**

- 修复 Codex 自动切号后台续跑同时传入 `--sandbox workspace-write` 与 `--approve-for-me` 导致 `codex-cli` 参数互斥退出（`exit 2`）的问题，并增加旧版 CLI 审批参数自动回退（`--approve-for-me` → `--full-auto` → `--sandbox workspace-write`）。
- 修复后台续跑失败时只截取 stderr 末行（如 `For more information, try '--help'.`）遮住真实报错的问题，优先提取有效错误行并将失败详情记录到 `debug.log`。
- 修复续跑失败后无差别全量轮询所有账号导致界面卡顿数十秒的问题：`exit 2` 参数错误直接跳过轮询，其他失败仅按目标账号单独复核额度。

**English**

- Fixed a CLI flag conflict where background Codex auto-resume passed both `--sandbox workspace-write` and `--approve-for-me` (causing `codex-cli` to exit with code `2`), and added automatic fallback across approval flags (`--approve-for-me` → `--full-auto` → `--sandbox workspace-write`) for older CLI versions.
- Fixed CLI error extraction showing only the last stderr line (e.g. `For more information, try '--help'.`) instead of the actual error line, and logged failure details to `debug.log`.
- Fixed unnecessary full-account polling after a failed resume turn: `exit 2` flag errors now skip polling, and other failures only recheck the target account.

## v1.3.0 — 2026-12-27

**新增**

- **Codex 额度用尽自动切号（仅 Codex，默认关闭）**：设置 →「Codex 手动切号」下新增「额度用尽自动切号（仅 Codex）」和「切号后后台自动续跑原对话」。检测到当前账号 5 小时或周剩余额度为 0%（且未过重置时间）时，倒计时提示（支持「立即切换」或「取消」，取消后同一窗口不再重复触发），自动从已保存、令牌有效且双窗口均 > 0% 的身份中挑选综合余量最高的一个切换；单轮自动按已保存账号数量适配（无论 2 个还是 10 个以上，每个身份单轮最多切一次、防回跳；也可在 `settings.json` 用 `codex_auto_max_hops` 设固定上限），少于 2 个已保存账号时自动提示并暂停；内置冷却时间、全部用尽自动停止并通知、以及手动切号互斥保护（检测到 Cockpit Tools、外部 `codex` 命令行或未保存登录时暂停拦截）。
- **切号前零消耗进度保存**：剩余额度 ≤ 5% 时静默预存一份兜底快照，0% 切号前再更新一次最终快照；纯本地整合已有断点（如本机 `resume.sqlite3`）、项目 `PROGRESS.md`、`git status / diff --stat` 与活跃对话末尾摘要，自动脱敏常见令牌 / 密钥后原子写入数据目录 `codex_handoffs/`（保留最近 20 份，不写入用户项目目录，也不消耗旧号任何 token）。
- **复用桌面端自带 `codex.exe` 后台自动续跑**：无需用户另装 Node.js / npm 版 Codex CLI。小组件按优先级自动探测可用入口（AIProxyGuard 专用代理 → 关窗前捕获的桌面端运行中 `codex.exe` → `%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe` → `config.toml` 的 `CODEX_CLI_PATH` → 用户注册表中的商店版应用包路径 → `PATH`），在后台沿原对话执行单轮 `codex exec resume`（移除 API Key 环境变量避免误走 API 计费）并带上精简进度摘要引导新号跳过已完成步骤；本轮跑完或点「停止」后立即退出并重新打开 Codex 桌面端，中途再次耗尽可链式切往下一个可用身份。找不到 `codex.exe` 或关闭续跑开关时，自动退化为仅保存进度并切号重开桌面端。
- **耗尽检测加速**：Codex 日志中当前账号出现 ≥ 95% 的额度快照时，会按短节流提前触发实时额度接口复核，切号前也会再次即时核实，避免苦等常规轮询或因过时快照误切。

**English**

- **Auto-switch on exhausted Codex limits (Codex only, off by default)**: Settings → Manual Codex account switching now adds "Auto-switch when limit hits 0% (Codex only)" and "Auto-resume thread in background CLI". When the active account's 5-hour or weekly limit reaches 0% (before its reset time), a countdown banner appears ("Switch now" / "Cancel", suppressing repeat triggers for the same window after cancelling) and switches to the saved identity with the most headroom across both windows. Scales automatically to however many accounts are saved (2, 5, 10+, trying each saved account at most once per chain without bouncing back; override with `codex_auto_max_hops` in `settings.json`), and pauses with a hint when fewer than 2 accounts are saved. Includes cooldown, stop-and-notify when every saved identity is exhausted, and mutual exclusion with manual switching (pauses if Cockpit Tools, an external `codex` CLI, or an unsaved login is present).
- **Zero-token local progress saving before switching**: pre-saves a snapshot at 5% left and updates it before switching at 0%, combining any local checkpoint (such as `resume.sqlite3`), project `PROGRESS.md`, `git status / diff --stat`, and the tail of the active conversation. Secrets/tokens are redacted and written atomically to `codex_handoffs/` in the data folder (keeps the latest 20, never writes into project folders, and spends no tokens on the old account).
- **Background auto-resume using the desktop app's built-in `codex.exe`**: no separate Node.js / npm Codex CLI install required. The widget probes executables in order (AIProxyGuard proxy route → running desktop `codex.exe` captured before closing → `%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe` → `CODEX_CLI_PATH` in `config.toml` → Store package path from HKCU registry → `PATH`), runs a single `codex exec resume` turn on the original thread (with API-key env vars stripped so it stays on subscription auth) using the compact handoff summary, then exits immediately and reopens the Codex desktop app. If the next account also hits a limit mid-turn, it saves and chains to the next saved identity. When no `codex.exe` is found or auto-resume is off, it falls back cleanly to saving progress, switching, and reopening the desktop app.
- **Faster exhaustion detection**: when local Codex logs report ≥ 95% usage on the active account, the widget triggers an immediate throttled live-API recheck and re-verifies again right before switching.

## v1.2.6 — 2026-12-24

**新增**

- **一键登录 Claude Code**：Claude 没有登录、或 Claude Code 登录过期 / 令牌刷新失败时，Claude 一栏下面多一行「登录」。点它会打开一个命令行窗口运行 `claude auth login --claudeai`，在浏览器里授权后，小工具看到凭证文件写好就马上查额度，不用等下一轮，并弹通知「Claude Code 已登录」。等待中可以取消，5 分钟没完成会自动结束。设置里 Claude 那一行、首次打开的空状态、托盘右键菜单里也有同样的入口。没装 Claude Code 命令行时改为打开安装说明。
- Claude 卡片标题悬停显示套餐（如「套餐：Pro」）。
- **Antigravity 额度和 token**：新增 Antigravity 一栏，Gemini 一组、Claude · GPT 一组，各自显示 5 小时剩余、重置倒计时、本周剩余，以及今日 / 累计 token。额度只读地取自本机正在运行的 Antigravity 后台服务（不联网、不用另外登录），Antigravity 开着时每分钟更新，关掉后显示最后一次读到的数据并注明时间；token 只读本机 Antigravity 会话数据库（还没写回主库的 WAL 改动也算），按模型归到两组，遇到新模型时向本机服务查一次它属于哪一组。胶囊、任务栏（环形样式下写作「AG」）和托盘（第 4 个图标）优先显示 Gemini 组，Claude · GPT 组用完也不会把它们拉成 0%；卡片和悬停提示里两组都有。Claude / Codex 快用完时，Antigravity 里还有余量就先提示它；Antigravity 某一组快用完时提示另一组、本地模型或 Claude / Codex。设置里的「显示内容」多了一行，检测到 Antigravity 时标「新」。
- **Codex 满额估算**：切号列表点开某个号后，`5h` / `周` 行的倒计时后面显示这个窗口满额大约多少 token、按官方 API 标准价折合多少美元（`≈token/$`，Fast 档按倍率计）；悬停主卡的倒计时行、账号行或展开的详情行，能看到估算依据（本窗口的区间，或近几个窗口、同套餐窗口的中位数）。只读本机会话日志：网页版、云端任务和其他电脑上的用量不算，会让满额估低；美元是按 API 价折算的等价算力，不是实际花费。设置里可以关掉（「Codex 满额估算（token / 美元）」，即 `settings.json` 的 `codex_dollar`）；`codex_prices` 可以覆盖或补充单价，`codex_fast_multiplier` 调整 Fast 档倍率（默认 2）。近 60 天的窗口统计存在 `codex_windows.json`，只有短哈希，不含邮箱和令牌，会话日志被压缩清理后历史中位数仍在。
- **Basalt 多个模型**：用 Basalt 的 `dual.ps1` 配了几个模型时，卡片和右键菜单的模型列表会列出全部模型（读 `/v1/models`），每个显示大小和是否已加载，点「加载」就换过去（Basalt 自己先卸掉另一个），切换中显示进度百分比。服务没开时先运行 `dual.ps1 start` 再加载选中的模型；没有 `dual.ps1` 的旧安装照旧用 `start.ps1`。

**改动**

- Codex 切号列表里，周额度显示 0% 时同一行的 5h 数字也标红：周额度用完后 5h 剩多少都用不了，原来仍按 5h 自己的余量显示，容易误解。周额度重置后恢复。
- 检测更准确：找到了 Claude Code 命令行但没登录时显示「已安装 Claude Code 但未登录」；只有 Claude 桌面版日志、没装命令行时说明需要安装 Claude Code 并登录，并给安装说明链接。文案里写明 Claude 桌面版的登录不算。
- Claude 的错误提示去掉了「在终端运行 claude 后输入 /login」这类说明，改由下面的「登录」一行处理。
- Basalt 的「卸载」改为只卸模型（`/v1/unload`），服务继续开着，下次请求时 Basalt 会自动加载；以前是停掉整个服务。
- Codex 切号后重新打开 Codex 时，本机装了 AIProxyGuard（`%LOCALAPPDATA%\AIProxyGuard` 里有 `installed` 标记和 `openai.lnk`）就从它的专用代理入口启动；没装或已还原时照旧从商店入口启动。

**修复**

- 桌面模式下几个来源全开时，展开的卡片顶栏放不下，本地模型速度和右侧小圆点会被切掉。现在卡片会按顶栏的宽度变宽。
- Basalt 改用 `dual.ps1` 启动后，今日 token 和「最近一次」不再更新：现在能找到 `logs\dual-<端口>-*.out.log` 和 `dual-<端口>.json` 里记的当前日志，并按新版日志的格式统计（真实的输出 token 和速度在 `done` 行里），之前漏掉的会补上。别的端口上的测试实例不算。
- Basalt 模型列表里的大小不再错拿另一个模型文件的大小。
- Basalt 的今日 token 不再把小组件关着时写完的旧日志算进今天：之前只读了一半的日志，剩下的部分按它最后写入的那天记。
- Codex 在 `/usage` 里手动重置额度后（旧窗口提前结束、新窗口重新计时，新旧时间重叠），新快照会被记成「其他账号」、记到会话开始时的另一个号上，或者一直跳过、额度停在重置前。现在重置前的旧快照直接不用；登录的号对不上时先请接口确认（同一个号最多 60 秒一次）。
- Codex 分叉出来的会话（接着原会话继续）第一条 token 记录会把原会话的累计数再算一遍，今日和累计 token 偏多。现在用这条记录自己的用量（`last_token_usage`），以前多算的部分在新版第一次统计时一次性扣回。

**English**

- **One-click Claude Code login**: when Claude Code isn't logged in, or its login expired / the token refresh failed, the Claude row gets a "Log in" line. It opens a console running `claude auth login --claudeai`; once you approve in the browser and the credentials file is written, the widget fetches the limits right away and shows a "Claude Code is logged in" notification. You can cancel while waiting, and it gives up after 5 minutes. The same entry is in Settings (Claude row), the first-run empty state and the tray menu. If the Claude Code CLI isn't installed, it opens the install guide instead.
- Hovering the Claude card title shows the plan (e.g. "Plan: Pro").
- **Antigravity limits and tokens**: a new Antigravity row shows the Gemini group and the Claude · GPT group, each with its 5-hour limit left, reset countdown, weekly limit left, and tokens today / in total. Limits are read, read-only, from Antigravity's own background service on your PC (no internet, no extra sign-in): they update every minute while Antigravity is open, and the last reading is shown with its time when it's closed. Tokens are read only from Antigravity's local conversation databases (changes not yet written back from the WAL included) and assigned to the two groups by model; for a model it doesn't know yet, the widget asks the local service once which group it belongs to. The pill, the taskbar strip ("AG" in the ring style) and the tray (a 4th icon) show the Gemini group first, so a used-up Claude · GPT group no longer pulls them to 0%; the card and the hover text show both groups. When Claude or Codex is almost out, Antigravity is suggested first if it has room; when an Antigravity group is almost out, the other group, the local model or Claude / Codex is suggested. Settings → Show has a new row, marked "new" when Antigravity is detected.
- **Codex full-quota estimate**: when you expand an account in the switch list, the `5h` / `week` rows show, after the countdown, roughly how many tokens a full window holds and what that comes to at official API list prices (`≈tokens/$`, with the Fast tier at its multiplier). Hover the countdown line in the main card, an account row or an expanded row to see how it was estimated (a range from this window, or the median of recent windows or of windows on the same plan). It only reads local session logs: usage on the web, in cloud tasks or on other PCs isn't counted, which makes the estimate low, and the dollars are equivalent compute at API prices, not what you actually pay. Turn it off in Settings ("Codex full-quota estimate (tokens / USD)", `codex_dollar` in `settings.json`); `codex_prices` overrides or adds prices and `codex_fast_multiplier` sets the Fast multiplier (default 2). Window stats for the last 60 days are kept in `codex_windows.json` with short hashes only, no emails or tokens, so the medians survive when session logs are compacted.
- In the Codex switch list, when the weekly limit shows 0% the 5h number in the same row is red too: with the week used up, what's left of the 5-hour limit can't be used. It goes back to normal when the weekly limit resets.
- Detection is more precise: with the CLI found but not logged in it says "Claude Code installed but not logged in"; with only Claude desktop logs and no CLI it says the CLI must be installed and logged in, with an install link. The texts note that the Claude desktop app login doesn't count.
- Claude error messages no longer tell you to run claude in a terminal and type /login; the "Log in" line handles that.
- **Several Basalt models**: when Basalt's `dual.ps1` runs more than one model, the model list in the card and the right-click menu shows them all (from `/v1/models`) with each one's size and load state; click "Load" to switch (Basalt unloads the other first), with a progress percentage while it switches. If the server is off, the widget runs `dual.ps1 start` first and then loads the chosen model; older installs without `dual.ps1` still use `start.ps1`.
- Basalt's "Unload" now only unloads the model (`/v1/unload`) and leaves the server running, so the next request loads it again; it used to stop the whole server.
- After switching Codex accounts, Codex is reopened through AIProxyGuard's own proxy shortcut when AIProxyGuard is installed (an `installed` marker and `openai.lnk` in `%LOCALAPPDATA%\AIProxyGuard`); otherwise it starts from the Store entry as before.
- Fixed: in desktop mode with every source on, the expanded card was too narrow for its header, cutting off the local model speed and the small dot on the right. The card now widens to fit the header.
- Fixed: after Basalt moved to `dual.ps1`, today's tokens and the last reply stopped updating. The widget now finds `logs\dual-<port>-*.out.log` and the current log named in `dual-<port>.json`, and reads the new log format (the real output tokens and speed are on the `done` line); requests missed so far are counted. Test instances on other ports aren't counted.
- Fixed: the Basalt model list no longer shows another model file's size.
- Fixed: Basalt's tokens for today no longer include an old log that finished while the widget was closed; the unread rest of a half-read log counts toward the day it was last written.
- Fixed: after a manual Codex limit reset in `/usage` (the old window ends early and a new one starts, so their times overlap), new snapshots were filed under "Other account", under the account the session started with, or skipped so the limits stayed at the pre-reset values. Snapshots from before the reset are now ignored, and when the signed-in account doesn't match, the widget asks the usage API first (at most once a minute per account).
- Fixed: a forked Codex session (one that continues an earlier one) counted the earlier session's running total again in its first token record, inflating tokens today and in total. The widget now uses that record's own usage (`last_token_usage`), and what was counted twice before is subtracted once, the first time the new version tallies tokens.

## v1.2.5 — 2026-12-03

**新增**

- **支持 Basalt 本地推理服务**：`/health` 报告自己是 Basalt（默认 `http://127.0.0.1:8080`）时，本地模型卡片直接读它的 `/health` 和 `/slots`，显示模型名、上下文、是否加载、生成中的实时速度和速度曲线，不再靠解析日志估算。每日 token 和「最近一次」的速度、token 数、MTP 接受率从 Basalt 的服务日志里取。Basalt 没开时卡片显示「未加载」，过几秒会自己再探一次。
- Basalt 模式下「加载」运行 Basalt 自带的 `scripts\start.ps1`（隐藏窗口），加载过程中显示用时和进度百分比；「卸载」运行 `scripts\stop.ps1`。服务开着但模型被卸载时先请求 Basalt 加载，被拒就提示下次请求时会自动加载。模型列表只有 Basalt 配置里的那一个。
- 新设置 `basalt_url`、`basalt_dir`（`settings.json`），默认 `http://127.0.0.1:8080` 和 `D:\AI\Basalt`。
- **Codex 保存的账号自动换新令牌**：开着「Codex 手动切号」时，保存着、没在用的身份在访问令牌还剩不到 2 天时自动换新（开机时和平时都会检查），切过去不再显示「登录已过期」。设置 → 已保存的账号里多了「刷新全部令牌」，一键全部换新。正在用的号仍由 Codex 自己刷新；别的切换工具里也存着的号、Cockpit Tools 开着时都不换。refresh token 已失效的号会提示切过去重新登录。

**改动**

- Claude Code 的登录过期（refresh token 到了最后期限或被吊销）时，Claude 一栏显示「Claude Code 登录已过期 · 在终端运行 claude 后输入 /login」，不再笼统地报「令牌刷新失败」，也不再反复去换令牌；在命令行重新登录后 30 秒内恢复。
- 没有 Basalt 的电脑上一切照旧：LM Studio / Bionic / llama.cpp 日志和 LM Studio 的加载切换都不变。

**English**

- **Basalt support**: when `/health` reports a Basalt server (default `http://127.0.0.1:8080`), the local model card reads its `/health` and `/slots` directly for the model name, context length, load state, live speed and the speed graph, with no log-based estimates. Daily tokens and the last reply's speed, tokens and MTP acceptance come from Basalt's service log. When Basalt isn't running the card says "not loaded" and checks again every few seconds.
- With Basalt, "Load" runs Basalt's own `scripts\start.ps1` (hidden window) and shows the elapsed time and progress percentage; "Unload" runs `scripts\stop.ps1`. If the server is up but the model was unloaded, the widget asks Basalt to load it and, if refused, says it will load on the next request. The model list shows the one model from Basalt's config.
- New settings `basalt_url` and `basalt_dir` in `settings.json`, defaulting to `http://127.0.0.1:8080` and `D:\AI\Basalt`.
- **Saved Codex accounts renew their tokens**: with manual Codex switching on, saved identities not in use get a new access token once less than 2 days are left (checked at startup and regularly), so switching to one no longer shows "login expired". Settings → Saved accounts has a new "Refresh all tokens" button. Codex still refreshes the account in use itself; accounts also stored in another switcher, or any while Cockpit Tools is running, are skipped. Identities whose refresh token no longer works say to sign in again after switching.
- When the Claude Code login expires (its refresh token reached its deadline or was revoked), the Claude row says "Claude Code login expired · run claude in a terminal and type /login" instead of a generic "token refresh failed", and stops retrying the refresh; it recovers within 30 seconds of logging in again.
- Nothing changes on PCs without Basalt: LM Studio / Bionic / llama.cpp logs and LM Studio loading and switching work as before.

## v1.2.4 — 2026-11-08

**新增**

- **本地模型可以选了**：以前加载按钮只认 Flash-Next，现在卡片里点本地模型的状态行，会列出 LM Studio 里的全部聊天模型（服务没开时用 `lms ls` 读），每个显示大小，点「加载」就换过去（先卸掉正在用的）。正在生成时会先问一句再换。右键菜单里也多了「切换模型」子菜单。没加载时点「加载」，加载的是上次用的那个；列表和上次的模型记在数据目录的 `lmctl.json`。

**改动**

- 加载模型不再固定用 64K 上下文、KV 缓存放显卡，改成用 LM Studio 里给每个模型保存的加载设置（上下文长度、GPU 卸载等），在 LM Studio 里改了就生效。
- 「卸载」只卸聊天模型，嵌入模型不动。

**English**

- **Pick your local model**: the Load button used to work only for Flash-Next. Click the local model's status line in the card to list every chat model in LM Studio (read with `lms ls` when its server is off), each with its size, and click "Load" to switch (the model in use is unloaded first). If it's generating, you're asked first. The right-click menu has a "Switch model" submenu too. When nothing is loaded, "Load" loads the last model you used; the list and that model are kept in `lmctl.json` in the data folder.
- Models now load with the settings saved for them in LM Studio (context length, GPU offload and so on) instead of a fixed 64K context with the KV cache on the GPU.
- "Unload" only unloads chat models and leaves embedding models alone.

## v1.2.3 — 2026-11-04

**改动**

- 所有百分比数字改成显示**还剩多少**，不再是已经用了多少：卡片、胶囊、任务栏条、托盘圆环里的数字、悬停提示、右键菜单和 Codex 切号列表都一样，数字的写法不变，只是意思反过来了。进度条、细竖线和圆环跟以前一样，还是画已经用掉的部分。变黄、变红的时机不变（剩不到 30% / 10%），`/status.json` 里的 `used` 也不变。

**修复**

- 修复任务栏「双行」样式只显示 Claude 或 Codex 其中一个时，底下那行重置时间出不来、整条不更新。

**English**

- All percentage numbers now show how much is **left** instead of how much is used: the card, the pill, the taskbar strip, the numbers in tray rings, tooltips, the right-click menu and the Codex switch list. The numbers look the same; only their meaning is flipped. Bars, the pace tick and rings are unchanged and still show what you've used. Colors change at the same points as before (below 30% / 10% left), and `used` in `/status.json` is unchanged.
- Fixed the two-line taskbar style not updating when it shows only Claude or only Codex.

## v1.2.2 — 2026-11-04

**修复**

- 修复任务栏模式下，系统从浅色切回深色后，任务栏上那条的文字颜色不跟着变：以前只在任务栏位置变化时才重新读深浅色，切换主题时任务栏通常不动，所以有时跟不上。现在每秒都会检查，切换后 1 秒内跟上。

**English**

- Fixed the taskbar strip's text color not following a switch from the light back to the dark system theme: the theme was only re-read when the taskbar moved, and switching themes usually doesn't move it. It is now checked every second and follows within a second.

## v1.2.1 — 2026-11-04

**新功能**

- 新增「显示位置」（设置 → 显示位置），三选一，切换不用重启：
  - **桌面**：和以前一样浮在桌面上。
  - **任务栏**：嵌在任务栏托盘左边的空白处，高度跟任务栏一致，文字跟任务栏的深浅色走。默认「双行」（上面是名字和百分比，下面是进度条，本地模型是速度曲线），另有「单行」和更窄的「环形」。点一下在上方弹出详情卡片（设置里可以改成悬停展开），悬停先显示摘要。任务按钮太多放不下时先换成环形，还放不下、任务栏设成自动隐藏或不在屏幕底部时改用托盘图标，空出位置后自动回来。
  - **托盘**：只放托盘图标，每个来源一个（Claude、Codex 是 5 小时用量的圆环，本地模型是闪电），悬停看详情，左键打开卡片并停在那一节。桌面和任务栏模式下也可以打开「同时显示托盘图标」。
- 右键菜单：在小组件或托盘图标上右键，可以直接切 Codex 身份、加载 Flash-Next 或卸载本地模型、刷新、打开设置、换显示位置、退出。Codex 开着时切号会先弹出卡片确认，和在卡片里点「切换」一样。
- 卡片关着时，切号、加载 / 卸载模型完成或失败会用托盘图标弹一条系统通知；没有托盘图标时在任务栏条上对应那一栏闪几下。条上还会显示「切换中」「加载中 0:42」，Codex 快用完而另一个已保存的身份还有余量时名字旁边会出现 ⇄。
- 设置里可以删除保存的 Codex 账号：点开「Codex 手动切号」下面的「已保存的账号」，在不再用的号后面点「删除」，再确认一次。正在用的号不能删；删掉的登录信息会先放进备份目录，删错了还能找回。

**改进**

- 卡片在正在切号、等待确认或模型加载中时，鼠标移开也不会收起。
- 切号列表更整齐：「切换」按钮更小更淡，和「当前」同宽对齐，每行一样高。所有按钮的字号回到原本设计的大小（之前这条样式没生效，按钮偏大）。
- Claude 一栏第二行改为「今日 · 累计」token，今天用掉了多少额度放到鼠标悬停提示里。

**修复**

- 修复 Codex 正在用的号的用量同时被记到另一个闲置的号上（两个号一起涨）：闲置的号额度是 0% 时，接口报的重置时间是「现在 + 窗口长度」，正好和刚开始用的号撞上，被认成了同一个号。
- 修复刚过重置时间、新数据还没到时显示「窗口已重置 后重置」：现在显示「窗口已重置」，用量归零。

**English**

- New "Where to show" setting (Settings → Where to show), switchable without restarting:
  - **Desktop**: floating on the desktop as before.
  - **Taskbar**: in the empty space left of the tray, as tall as the taskbar, with text that follows the taskbar's light/dark theme. Two-line by default (name and percentage over a progress bar, a speed chart for the local model), plus one-line and a narrower ring style. Click it to open the details card above (or switch to opening on hover in settings); hovering shows a summary first. When there are too many taskbar buttons it switches to rings, and if even that doesn't fit, the taskbar auto-hides or isn't at the bottom, it uses tray icons instead, moving back when there's room.
  - **Tray**: tray icons only, one per source (5-hour usage rings for Claude and Codex, a bolt for the local model). Hover for details, click to open the card at that section. Tray icons can also be turned on in the desktop and taskbar modes.
- Right-click menu: right-click the widget or a tray icon to switch Codex identities, load Flash-Next or unload the local model, refresh, open settings, change where it's shown, or quit. If Codex is open, switching opens the card to confirm first, just like clicking "Switch" there.
- When the card is closed, a system notification from the tray icon tells you when a switch or a model load/unload finishes or fails; without tray icons, that column on the taskbar strip flashes instead. The strip also shows "switching" and "loading 0:42", and a ⇄ next to Codex when it's running low and another saved identity has room.
- The card no longer closes when the mouse leaves while a switch is running, a confirmation is waiting, or a model is loading.
- Saved Codex accounts can now be deleted in settings: expand "Saved accounts" under manual Codex switching, click "Delete" next to one you no longer use and confirm. The account in use can't be deleted; a deleted login is moved to the backup folder first, so it can be restored.
- Tidier account list: the "Switch" buttons are smaller and quieter, line up with "current", and every row has the same height. All buttons are back to their intended font size (the style rule never applied, so they were too large).
- The second line under Claude now shows today's and total tokens; how much of your limit you used today moved to the hover tip.
- Fixed usage of the Codex account in use also being counted on an idle account, so both went up together: while an account is at 0%, the usage API reports its reset time as "now plus the window length", which matched the account that had just started a window.
- Fixed "window reset" being shown as "resets in window reset" just after a reset, before new data arrived. It now shows "window reset" with usage at 0.

## v1.2.0 — 2026-11-04

**新功能**

- 新增「亚克力」样式（设置 → 样式，原来的烟灰、白雾、悬浮都还在）：Win11 Fluent 风格，像右下角的快速设置面板。底是模糊过的桌面壁纸，跟随系统深浅色和强调色；每项带图标，进度条、开关、按钮和提醒都换成 Fluent 的样子，底部一条工具栏。透明窗口看不到后面的窗口，所以和 Win11 的 Mica 一样只透出壁纸。

**改进**

- 悬停提示改成跟随当前样式的浮窗，可以显示多行，不再是系统的黑框。
- Codex 切号列表：点账号行可以展开看详情（邮箱、套餐、5 小时 / 周额度的进度条和均匀消耗竖线、重置时间）。认不出是哪个账号的记录不再显示，也不能切过去。

**修复**

- 彻底修复小组件变成不透明的问题。真正的原因是：深色主题下，pywebview 每收到一次系统的偏好设置变更通知，就把窗口的系统背景改回 Mica，而不在前台的窗口 Mica 是实心的 `#202020`，所以开机后或用着用着都可能突然变成不透明。现在窗口不再使用系统背景；万一被其他程序改掉，也会在 2 秒内自动恢复。
- 修复小组件用着用着突然消失（程序还在运行，屏幕上却什么都看不到）的问题：窗口里显示网页的那一层偶尔会被挪到窗口外面，整个窗口就变成全透明。现在几秒内会自动挪回来，并在 `debug.log` 里记一笔。
- 修复关机时弹出「nvidia-smi.exe - 应用程序无法正常启动（0xc0000142）」：Windows 关机、等其他程序退出期间，小组件还在每 2 秒读一次显卡，这时新开的程序都会启动失败。现在一收到关机 / 注销通知就暂停采集（取消关机后恢复），关机时也不会再自动重启自己。

**English**

- New "Acrylic" style (Settings → Style; Smoke, Frost and Clear are still there): Windows 11 Fluent style, like the Quick Settings flyout. The background is a blurred copy of your desktop wallpaper and follows the system light/dark theme and accent color; each item has an icon, the bars, toggles, buttons and alerts use Fluent styling, and there is a toolbar along the bottom. A transparent window can't see the windows behind it, so like Windows 11's Mica it only shows the wallpaper through.
- Hover tips are now drawn in the widget's current style and can span several lines, instead of the system's black tooltip box.
- Codex account list: click an account to expand its details (email, plan, 5-hour and weekly usage bars with the even-pace tick, and reset times). Log entries that can't be matched to an account are no longer listed and can't be switched to.
- Fixed the widget turning opaque for good. The real cause: on the dark theme, pywebview switched the window back to the Mica backdrop on every system preference change, and Mica is solid `#202020` on a window that isn't in the foreground, so it could turn opaque after a reboot or at any time later. The window no longer uses a system backdrop, and recovers within 2 seconds if something else changes it.
- Fixed the widget sometimes vanishing while still running: the web view inside the window could get pushed outside it, leaving a fully transparent window. It is now moved back within a few seconds and noted in `debug.log`.
- Fixed the "nvidia-smi.exe - Application Error (0xc0000142)" dialog during shutdown: while Windows waited for other apps to close, the widget kept reading the GPU every 2 seconds, and programs started at that point fail to launch. Collection now pauses on the shutdown / sign-out notice (and resumes if shutdown is cancelled), and the widget no longer restarts itself during shutdown.

## v1.1.0 — 2026-10-30

**新功能**

- Codex 手动切号（默认关闭，设置里打开）：保存几个登录身份，点一下就切换，不用退出再登录；对话、项目和设置都共用。身份自动用空间名命名，列表里同时显示 5 小时额度和周额度。保存的登录信息用 Windows DPAPI 加密。只在你点按钮时切换，不会按额度自动换号。目前只支持微软商店版 Codex。
- Codex 支持多个账号：以前切换账号后，小组件只取日志里最新的一条额度，两个号的数据会互相覆盖、来回跳。现在读 `auth.json` 认出当前登录的号，用额度窗口的重置时间区分各个号的记录（切号前开的会话还在跑也不会算错），每个号分开显示，当前号快用完时提示切到还有余量的号。
- Claude 新增「今日用掉的额度」：网页版、Cowork、手机端的 Claude 不在本机留日志，官方接口也只给百分比，所以按额度百分比的增量统计今天用了周额度的多少（例如「今日 周额度 +8%」）。本机 Claude Code 的 token 照常显示。

**改进**

- Codex 额度改为实时查询（和 Codex `/status` 同一个接口，只读，不刷新令牌）：切号后马上显示新号的额度，不用等它发一次请求。会自动找 Cockpit Tools、cc-switch、codex-switch 等切换工具保存的其他账号一起查询；也可以在 `settings.json` 的 `codex_auth_files` 里指定位置，`codex_labels` 给账号起名。设置里「Codex 实时额度」可以关掉。
- 也会读取 Claude 桌面版在本机运行的会话日志。

**修复**

- 修复开机自启后小组件有时变成不透明、要退出重开才正常的问题：登录后先等桌面和显卡稳定（默认 40 秒，`settings.json` 里的 `boot_delay` 可改）再显示窗口；显示器 / 显卡驱动重置后自动重新应用透明；WebView2 掉到软件渲染时自动重启（最多连续 2 次）。

**English**

- Manual Codex account switching (off by default, enable it in settings): save a few logins and switch with one click instead of logging out and back in; conversations, projects and settings stay shared. Identities are named after their workspace, and the list shows both 5-hour and weekly usage. Saved logins are encrypted with Windows DPAPI. It only switches when you click, never automatically based on usage. Microsoft Store version of Codex only for now.
- Multiple Codex accounts: switching accounts used to make the widget jump between them, because it only took the newest limit entry from the logs. It now reads `auth.json` to know the signed-in account, tells accounts apart by their limit reset times (even when a session started before the switch is still running), shows each account separately, and suggests switching when the current one is almost out.
- Claude now shows how much of your limit you used today (e.g. `today +8% of week`). Claude on the web, in Cowork and on mobile leaves no local logs and the usage API only reports percentages, so this is tracked from the quota changes. Local Claude Code tokens are still shown.
- Codex usage is now queried live (the same read-only endpoint as Codex's `/status`; tokens are never refreshed), so a newly signed-in account shows its usage right away. Accounts saved by switchers such as Cockpit Tools, cc-switch or codex-switch are found and queried too; set `codex_auth_files` in `settings.json` if yours stores them elsewhere, and name accounts with `codex_labels`. Turn it off with "Live Codex usage" in settings.
- Also reads session logs from Claude desktop sessions that run on this PC.
- Fixed the widget sometimes turning opaque after starting with Windows until it was reopened: it now waits for the desktop and GPU to settle after login (40 s by default, `boot_delay` in `settings.json`), re-applies transparency after display or driver resets, and restarts itself if WebView2 falls back to software rendering (at most twice in a row).

## v1.0.3 — 2026-10-28

**改进**

- 显存精确到小数点后一位，例如「显存 27.4/32.0G」。
- 多显示器：重启后回到上次所在的那块屏幕，不再被拉回主屏。
- 只有每周额度的 Codex 套餐会正确显示为「每周额度」，不再被当成 5 小时窗口；同时兼容旧版 Codex 的重置时间格式。

**修复**

- 修复多个采集线程同时读写缓存时偶尔保存失败的问题。
- 缓存会清理已删除日志的记录，`cache.json` 不会越来越大（每日用量历史不受影响）。
- `settings.json` 损坏时，会备份为 `settings.json.bad` 并重新识别数据来源，不会再什么都不显示。
- 启动时 WebView2 还没就绪不再往 `error.log` 里写多余的报错。

**English**

- VRAM is shown with one decimal place, e.g. `VRAM 27.4/32.0G`.
- Multi-monitor: the widget reopens on the screen it was last on instead of jumping back to the primary display.
- Codex weekly-only plans are shown as a weekly limit instead of being mislabeled as the 5-hour window. Older Codex reset-time formats are supported too.
- Fixed occasional cache save errors when collectors ran at the same time. The cache now drops entries for deleted logs.
- A corrupt `settings.json` is backed up to `settings.json.bad` and sources are detected again, so the widget no longer shows nothing.
- No more spurious startup errors in `error.log` while WebView2 is still loading.

## v1.0.2 — 2026-10-28

首个公开版本 · First public release.

- Claude / Codex 的 5 小时和每周额度、重置倒计时、按时间均匀消耗的参考线和用完时间预测，以及今日和累计 token。
- 本地模型（Bionic / LM Studio）：实时生成速度、90 秒速度曲线、MTP 接受率、显存，以及今日和累计 token。
- 首次启动自动识别已安装的工具；智能提醒；三种透明样式；贴边吸附；全屏时自动隐藏；开机自启；中英双语。
- Claude / Codex 5-hour and weekly limits with reset countdown, pace marker and run-out forecast, plus tokens today and in total.
- Local model (Bionic / LM Studio): live speed, 90-second chart, MTP acceptance, VRAM, tokens today and in total.
- Auto-detects your tools on first launch; smart alerts; three transparent styles; edge snapping; hides over fullscreen apps; start with Windows; English and Chinese UI.
