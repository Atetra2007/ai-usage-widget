# AI Usage Widget

[![Latest release](https://img.shields.io/github/v/release/Atetra2007/ai-usage-widget?label=release)](https://github.com/Atetra2007/ai-usage-widget/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/Atetra2007/ai-usage-widget/total?label=downloads)](https://github.com/Atetra2007/ai-usage-widget/releases)
![Windows 10 / 11](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6)
[![MIT](https://img.shields.io/github/license/Atetra2007/ai-usage-widget)](LICENSE)

English | [中文](README.md) · [Download the latest version](https://github.com/Atetra2007/ai-usage-widget/releases/latest) · [Changelog](CHANGELOG.md)

A Windows widget that shows your **Claude**, **Codex** and **Antigravity** usage limits, plus the generation speed and token usage of your **local LLM** (Bionic / LM Studio / Basalt). Float it on the desktop, put it on the taskbar, or keep it as tray icons only. It warns you before you run out and suggests where to go next, and you can switch between Codex accounts or workspaces by hand (without logging out and back in) and between the local models in LM Studio or Basalt with one click.

> **New in v1.3.0**: Optional Codex-only auto-switch when a limit hits 0%, zero-token local progress saving at 5%, and background auto-resume using the Microsoft Store desktop app's built-in `codex.exe` (no separate CLI install needed), reopening the desktop app when done. [Full changelog](CHANGELOG.md)

![Desktop mode: the pill in the Smoke, Frost and Clear styles, and the expanded card](docs/preview_en.png)

<p align="center"><img src="docs/taskbar_en.png" width="760" alt="Taskbar mode: the strip sits left of the tray and opens the card above it"></p>
<p align="center"><sub>Taskbar mode: the strip sits left of the tray; click it to open the card above</sub></p>

## Features

**Usage at a glance**

- **Claude / Codex limits**: how much of the 5-hour and weekly limits is left, reset countdown, tokens today and in total. Each bar shows what you've used, and a thin tick marks where you'd be at an even pace — past it means you're burning fast, with a forecast of when you'll run out.
- **Antigravity limits**: the Gemini group and the Claude · GPT group, each with how much of its 5-hour and weekly limits is left and the reset countdown, plus today's and total tokens per group read from the local session databases. Updated every minute while Antigravity is open; when it's closed, the last reading is shown. The pill, taskbar and tray show the Gemini group; hover to see both.
- **Multiple Codex accounts**: if you switch between Codex accounts on one PC, each account's limits are tracked separately (the signed-in account on top, the others listed below), and it suggests switching when another account has room. Once an account's weekly limit is used up, whatever is left of its 5-hour limit can't be used, so its 5h number in the switcher list turns red as well. Expanded `5h` / weekly rows in the switcher list also show an estimated full quota (`≈tokens/$`); hover for the basis and notes, or toggle it in settings.
- **Local model**: live speed while generating (zero when idle), a 90-second speed chart, MTP acceptance, VRAM, tokens today and in total.
- **Smart alerts**: when a limit is almost out, it suggests your local model or the other service if it has room; Antigravity comes first when it has room (its Claude · GPT group has the same Claude models).

**Where it lives and how it looks**

- **Three places to show it** (Settings → Where to show, no restart needed):
  - **Desktop**: floats on the desktop and snaps to an edge, a corner or the middle of the top/bottom edge when you release a drag. The small dot on the pill switches between expanding on hover and pill only.
  - **Taskbar**: in the empty space left of the tray, in a two-line, one-line or ring style, with text that follows the taskbar's light/dark theme. Click to open the card above it. If it doesn't fit or the taskbar auto-hides, it switches to tray icons and moves back when there's room.
  - **Tray**: one icon per source, the ring shows 5-hour usage and the number in it how much is left; hover for details, click to open the card.
- **Four styles**: Smoke, Frost, Clear (text only), and a Windows 11 Fluent-style Acrylic (a blurred copy of your desktop wallpaper as the background, following the system light/dark theme and accent color).
- Hides over fullscreen games and videos, takes no taskbar button, English and Chinese UI.

**Less clicking**

- **One-click Claude Code login**: when you're not logged in or the login has expired, a "Log in" line appears under Claude. Click it to open a console window and your browser; the limits show up as soon as you approve, with no commands to type.
- **Codex account switching & optional auto-resume** (off by default): save a few accounts or workspaces and switch with one click; conversations, projects and settings stay shared. Accounts you no longer use can be deleted in settings, and logins are encrypted locally. You can also opt in to **Codex-only** auto-switching at 0% with zero-token progress saving at 5% and background resume via the desktop app's built-in `codex.exe` (no separate CLI required). [How to use it](#manual-codex-account-switching)
- **Local model switching**: click the local model's status line in the card to list every model in LM Studio (even with its server off), and click "Load" to switch: the model in use is unloaded first, and the new one loads with the settings saved for it in LM Studio. With Basalt, every model it's configured with is listed, and progress is shown while switching. If it's generating, you're asked first. When nothing is loaded, "Load" loads the last one you used.
- **Right-click menu**: right-click the widget or a tray icon to switch Codex identities, switch or unload the local model, or change where it's shown, without opening the card. When the card is closed, a system notification tells you when a switch or a model load is done.
- **Auto-detect + choose what to show**: the first launch checks detected sources and opens the main card, with a brief hint linking to settings. If nothing is found, it shows the requirements and a "Detect again" button. Local Claude Code logs are detected even without a subscription login and show token usage. Only checked items appear, and a single item shows extra detail. Optional start with Windows.

<p align="center"><img src="docs/settings_en.png" width="460" alt="Settings"></p>

## Install

1. Download the latest `AIUsageWidget-vX.Y.Z-win-x64.zip` from [Releases](../../releases)
2. Unzip anywhere (e.g. `D:\Apps\AIUsageWidget`)
3. Run `AIUsageWidget.exe` — the first launch opens settings so you can pick what to show

> The exe is not code-signed. If SmartScreen says "Windows protected your PC", click "More info" → "Run anyway".

Requirements: Windows 11 (Windows 10 works but transparency may look different) and the WebView2 runtime (built into Windows 11).

## Data sources

| Item | What you need |
|---|---|
| Claude limits | Install [Claude Code](https://docs.claude.com/en/docs/claude-code/setup) and log in once with your Pro / Max subscription (once it's installed, you can click "Log in" in the widget). The widget reads its login to query usage; you don't need to keep using Claude Code. |
| Claude tokens today | Reads local Claude Code session logs. API key / proxy users without a subscription login can see tokens today, the total and a seven-day chart, with no subscription limits shown. Chats that leave no local logs, such as claude.ai, are not counted in tokens; subscription limit percentages are shared across clients. |
| Codex | Local session logs from Codex (CLI or app) are enough to count tokens, including for API key / proxy users; limits show "no data" when unavailable. For subscription users, the widget also queries live usage with their login by default (turn off "Live Codex usage" in settings) and estimates 5h / weekly full quota (`≈tokens/$`) from local session logs (toggle in settings). Weekly-only plans are shown as a weekly limit. |
| Antigravity | Install [Antigravity](https://antigravity.google/download) and sign in. The widget asks Antigravity's own background service on your PC, read-only (no internet, no extra sign-in), so it only updates while Antigravity is open; when it's closed, the last reading is shown (kept for 7 days). It also reads local session databases, read-only, to count today's and total tokens per group (no internet, no login tokens). |
| Local model | Run a GGUF model with [LM Studio Bionic](https://lmstudio.ai) or LM Studio. Other llama.cpp servers: add their log folder to `local_log_dirs` in `settings.json`. |
| Basalt | An installed, running Basalt inference server (default `127.0.0.1:8080`, installed in `D:\AI\Basalt`; otherwise set `basalt_url` and `basalt_dir` in `settings.json`). When it's detected, live state comes from its `/health` and `/slots`, tokens are counted from its service log, and every model configured with `dual.ps1` is listed; "Load" switches to it (`/v1/load`) and "Unload" only unloads the model (`/v1/unload`), leaving the server running. If the server is off, "Load" first runs its bundled `scripts\dual.ps1 start` (`start.ps1` on older installs). |
| Switching local models | LM Studio (Bionic runs on its engine too). The widget lists, loads and unloads models through LM Studio's local endpoint (`127.0.0.1:1234`) and its bundled `lms` command, and starts the server if it's off. Models load with the settings saved for them in LM Studio. |
| VRAM | NVIDIA GPU (via `nvidia-smi`). |

## Manual Codex account switching

Off by default, and only for the Microsoft Store version of Codex for now. Quit switchers such as Cockpit Tools first: they compete for the same refresh token, causing `refresh_token_reused`, and the widget refuses to switch while they're running.

1. Turn on "Manual Codex account switching" in settings.
2. When the Codex list says "Current login is not saved yet", click "Save".
3. Click "Add identity" in settings. The widget encrypts the current login and moves `auth.json` away (the tokens aren't revoked), so Codex shows its sign-in page.
4. Sign in to another account, pick a workspace, and come back to click "Save". Repeat for each identity. For another workspace of the same account, pick it on the browser's selection page; for another account, you can copy the sign-in page address into a private window.

After that, click "Switch" in the list. If Codex is open you're asked first; it then closes and reopens as the new identity, which interrupts running tasks.

**Auto-switch & background resume (optional, Codex only, off by default)**: once "Manual Codex account switching" is enabled, two toggles appear under it in settings:

- **Auto-switch when limit hits 0% (Codex only)**: when the active account's 5-hour or weekly limit reaches 0% before reset, a countdown banner appears ("Switch now" / "Cancel", suppressing repeat triggers for the same window once cancelled), then switches to the saved identity with the most headroom across both windows. At 5% left, it pre-saves a zero-token local snapshot combining any existing checkpoint, `PROGRESS.md`, `git status / diff --stat`, and the tail of the active conversation under `codex_handoffs\` in the data folder (redacted, never touching project folders).
- **Auto-resume thread in background CLI**: closes the desktop app and reuses the Microsoft Store desktop app's built-in `codex.exe` (probing `%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe` and the running process path; preferring AIProxyGuard's proxy route when installed — **no separate Node.js / npm Codex CLI needed**) to run a single `codex exec resume` turn on the original thread, then exits and reopens the desktop app. If the next account also hits a limit mid-turn, it saves and chains to the next saved identity — scales automatically to however many accounts are saved (2, 5, 10+, trying each saved account at most once per chain without bouncing back; override with `codex_auto_max_hops` in `settings.json`), pauses with a hint when fewer than 2 accounts are saved, stops when all are exhausted, and lets you click "Stop" at any time. Turning this off (or when no `codex.exe` is found) falls back to saving progress, switching, and reopening the desktop app.
- **Safety & conflict guards**: pauses if Cockpit Tools, an external `codex` CLI, or an unsaved login is detected; includes cooldown and mutual exclusion with manual switching.

To remove an account you no longer use, expand "Saved accounts" in settings, click "Delete" next to it and confirm. The account in use can't be deleted; switch to another one first. A deleted login is moved to `codex_vault\backups` first, so you can restore it the same way as in "Codex asks me to sign in after switching" below.

The percentages show how much is **left**, turning yellow below 30% and red below 10% (the thresholds are in `settings.json`; `warn_percent` / `danger_percent` count usage, not what's left). When the weekly limit shows 0%, the 5h number in the same row is red no matter how much is left, until the weekly limit resets. When you expand an account row, the `5h` / weekly countdown is followed by the estimated full quota (`≈tokens/$`); hover the main card's countdown line, an account row or an expanded detail row for the basis and error range. Identities that aren't signed in are checked about every 10 minutes. For saved identities not in use, the widget renews the access token once less than 2 days are left (checked at startup and regularly), so switching to one no longer shows "login expired"; Settings → Saved accounts → "Refresh all tokens" renews them all right away. Codex refreshes the account in use itself; the widget doesn't touch it. Accounts also stored in another switcher, or any while Cockpit Tools is running, are skipped so they don't compete for the same refresh token.

> Don't click "Log out" in Codex: it revokes the tokens, so that identity has to sign in again. Switching only saves you from logging in again. Follow OpenAI's terms, and don't use it to get around usage limits or to share accounts; staying compliant is up to you.

## FAQ

- **Claude shows "token expired", "token refresh failed" or "usage API HTTP 401"**: click the "Log in" line under Claude if there is one; otherwise run `claude` once in a terminal. Turning on "Auto-refresh expired Claude token" in settings makes this rarer.
- **Claude shows "Claude Code login expired"**: Claude Code logins have a final deadline, after which no new token can be issued. Click "Log in" under Claude and approve in the browser, or run `claude` in a terminal and type `/login`; the widget then recovers within 30 seconds. Signing in again in the Claude desktop app doesn't count: that's a separate login, and the widget reads Claude Code's `~/.claude/.credentials.json`.
- **The local speed says "est."**: llama.cpp's `/slots` endpoint isn't reachable (Bionic's built-in server needs a key), so while generating the widget shows the average of recent replies and switches to the real speed when each reply finishes.
- **The widget disappeared**: it hides over fullscreen games and videos and comes back when you leave fullscreen. If it never comes back, it may have quit: start it again, and attach `error.log` from the data folder if you report the problem.
- **I can't see the tray icons**: Windows 11 hides new icons under ^ at the right of the taskbar. Open it and drag the icons onto the taskbar, or turn them on in Windows Settings → Personalization → Taskbar → Other system tray icons.
- **It's set to Taskbar but shows tray icons**: when it doesn't fit (too many taskbar buttons), the taskbar auto-hides, or the taskbar isn't at the bottom of the screen, it uses tray icons for the time being and the settings say why; it moves back to the taskbar when there's room. Only the primary display's taskbar is used for now.
- **Antivirus or SmartScreen blocks it**: the exe isn't code-signed. Check the download against the SHA256 on the release page, or run from source.
- **I use several Codex accounts**: the widget reads `~/.codex/auth.json` to know which account is signed in, and tells the accounts' log entries apart by their limit reset times, so switching accounts no longer mixes their usage. With an account switcher such as Cockpit Tools, cc-switch or codex-switch, it finds the other saved accounts and queries their live usage too; otherwise other accounts show their usage as of their last use. If your switcher stores accounts elsewhere, add the file or folder to `codex_auth_files` in `settings.json`. Name accounts with `codex_labels`, e.g. `{"me@example.com": "Main"}`.
- **Two Codex accounts' usage goes up together**: in v1.2.0 and earlier, an account that had just started a window and an idle one could be taken for the same account, so usage of the one in use was also counted on the idle one. Update to the latest version; the wrong numbers are cleared the next time the idle account is checked.
- **Switching says "A Codex CLI is still running"**: `codex` is still open in a terminal, and the widget won't close it for you. End it, then switch.
- **Codex asks me to sign in after switching**: that identity's token is no longer valid (unused for too long, or used by another tool). Sign in to the same account and workspace, then click "Save" in the widget to update it. Encrypted backups are in `codex_vault\backups` in the data folder; copy one to `codex_vault\<the ID at the end of its name>.dpapi` to restore it.
- **The local model list is empty**: the list comes from LM Studio's bundled `lms` command (`%USERPROFILE%\.lmstudio\bin\lms.exe`, installed once you've opened LM Studio); without it, the list can only be read while LM Studio's server is running. A newly downloaded model shows up once LM Studio itself can see it.
- **Changing the context length and other load settings**: change the model's default load settings under My Models in LM Studio; the widget uses them the next time it loads that model.
- **Port 8765 is already in use**: change `http_port` in `settings.json`, or set `http_enabled` to `false`.

## Privacy & notes

- **Everything stays on your PC.** Network calls only go to Anthropic and OpenAI: the Claude usage query to `api.anthropic.com`, renewing an expired Claude token at `platform.claude.com` / `console.anthropic.com` (can be turned off), and the Codex usage query to `chatgpt.com` (the same endpoint Codex's `/status` uses). With "Manual Codex account switching" on, it also looks up workspace names on `chatgpt.com` (the same endpoint the Codex desktop app uses, about once a day per identity). No telemetry.
- The Codex usage query only reads login tokens. It never refreshes or rewrites `auth.json` or any switcher file (only with "Manual Codex account switching" on does the widget renew the tokens of saved identities in `codex_vault` that aren't in use, sending requests only to `auth.openai.com`), and tokens are never written to the widget's data (`codex_accounts.json` only keeps account emails and usage; `codex_windows.json` only keeps per-window token counts and account ID hashes, no emails or tokens). Turn off "Live Codex usage" in settings to use local session logs only, or set `codex_other_accounts` to `false` in `settings.json` to skip switcher accounts.
- Codex full-quota estimates ("Codex full-quota estimate (tokens / USD)" in settings, or `codex_dollar` in `settings.json`) read local session logs only and convert at official API prices; override or add prices with `codex_prices` and tune the Fast multiplier with `codex_fast_multiplier` in `settings.json`. **Limitations**: usage on the web, in cloud tasks or on other PCs leaves no local logs and can make a window's full quota read low; dollar figures are API-equivalent value, not actual spend.
- The widget only rewrites `auth.json` when "Manual Codex account switching" is on and you click a button (or when you opt in to auto-switch and the active Codex limit hits 0%). Redacted zero-token handoff summaries live in `codex_handoffs\` in the data folder without tokens; background resume runs only the official bundled `codex.exe` with API-key env vars stripped (never billing an API key) and does not modify `config.toml`. Saved logins are encrypted with Windows DPAPI in `codex_vault` in the data folder and tied to your Windows user: a copied file can't be opened elsewhere, but programs running as you can decrypt it. The active `auth.json` is still Codex's own plaintext file. Tokens only ever go to OpenAI and never appear in `/status.json`. Switching only saves you from logging in again: follow OpenAI's terms, and don't use it to get around usage limits or to share accounts.
- Claude and Codex usage come from **undocumented endpoints** used by their official clients; they may change or stop working.
- Antigravity usage only comes from Antigravity's own background service on `127.0.0.1` (its port and check code are read from the file it writes in `~/.gemini/antigravity/daemon`), and token counts only read local Antigravity session databases: no internet, no Google login tokens, and the check code is never written to the widget's data (`antigravity_last.json` only keeps percentages, reset times and model-to-group mappings). This is also an **undocumented endpoint** and may stop working after an Antigravity update.
- When the access token expires, the widget refreshes it the way Claude Code does and writes it back to `~/.claude/.credentials.json` (backed up to `.credentials.json.bak` first). Rarely, refreshing at the same moment as Claude Code may require logging in again. You can turn this off in settings; you'll then be asked to run `claude` once when the token expires.
- Exact live token speed needs llama.cpp's `/slots` endpoint. Bionic's built-in server requires a key, so while generating the widget shows the average of recent replies (marked "est.") and updates with the real speed when each reply finishes.
- Listing, loading and unloading local models only talks to LM Studio or Basalt on your PC (endpoints on `127.0.0.1`, the `lms` command, Basalt's bundled start script), never the internet.
- Not affiliated with Anthropic, OpenAI, Google or LM Studio.

## Where data lives

- exe: `%LOCALAPPDATA%\AIUsageWidget` (settings, window position, daily history, logs; `codex_windows.json` stores the last 60 days of Codex window stats with no emails or tokens; encrypted logins for account switching are in `codex_vault`; redacted auto-switch handoff summaries are in `codex_handoffs`; the remembered local model list and last used model are in `lmctl.json`). Put an empty `portable.txt` next to the exe for portable mode (data in `data\` next to it).
- Source: `data\` in the repo (git-ignored).
- Local JSON endpoint: `http://127.0.0.1:8765/status.json` (`http_lan: true` in `settings.json` to expose it on your LAN).

## Run from source / build

Python 3.11–3.13 (pythonnet, used by pywebview, doesn't support 3.14 yet).

```bat
setup_dev.bat      :: create .venv and install requirements
start_widget.bat   :: run (no console)
debug_widget.bat   :: run with console and devtools
build_exe.bat      :: build with PyInstaller into dist\AIUsageWidget\
.venv\Scripts\python -m unittest discover -s tests   :: run the tests (switching tests use fake tokens and temp folders only)
```

To release: bump `VERSION` in `app/main.py`, add a section for it at the top of `CHANGELOG.md`, then run `publish.bat`. It commits, pushes and tags `v*`; GitHub Actions then builds the zip and uses that CHANGELOG section as the release notes (`.github/workflows/release.yml`).

To add a data source, write a module in `app/providers/` with a `detect()` function and a collector class, then register it in `settings.py` and the UI.

## License

[MIT](LICENSE)
