# agent-bridge — Telegram ⇄ Claude Code (or OpenAI Codex)

A pip-installable daemon that lets you talk to Claude Code from Telegram. Each
message spawns one `claude -p` turn on the host with **full tool access**;
continuity comes from `--resume <session_id>`. A `va-watch` CLI lets Claude
schedule its own wake-ups (pid exit, file appears, timer) so background work
actually gets reported back.

It can drive the **OpenAI Codex CLI** as well, and you can switch between the
two inside one chat — see [Claude and Codex](#claude-and-codex).

Stdlib only — no dependencies. Runs as a **launchd LaunchAgent on macOS** or a
**systemd user unit on Linux**; the same `agent-bridge` CLI manages both.

## ⚠️ Security first

Claude runs with `--dangerously-skip-permissions` — a Telegram message becomes
an unattended shell on this machine, as your user. That's the point (it's a
personal remote-control bot), but it means **the allowlist is the only gate.**

- Never run it with an empty `TELEGRAM_ALLOWED_USER_IDS` (empty = bootstrap
  mode: the bot only tells you your id and runs nothing).
- The bot only works in a private chat. Added to a group, it refuses and
  leaves — a group would show Claude's output and files to every member.
- Keep the bot token secret; anyone with it can impersonate the bot.

## Install

### Option A — the installer (no terminal needed to install)

Grab `agent-bridge-0.1.0.dmg`, open it, double-click **Install agent-bridge.pkg**.
It asks for your bot token, sets everything up, and starts the service.

> Unsigned build: macOS will say "unidentified developer". Right-click the
> `.pkg` → **Open** → **Open**. (Sign it with a Developer ID to avoid this —
> see *Building the installer* below.)

You still need the `claude` CLI installed and authorized (`claude setup-token`)
— the installer detects it and warns if it's missing.

### Option B — pipx (recommended if you live in a terminal)

```bash
pipx install /path/to/agent-bridge     # or: pip install --user .
agent-bridge install
```

`install` creates `~/.agent-bridge/` (config, workspace, watches.db, logs) and
the service file, but does **not** start anything. Then:

1. Create the bot with [@BotFather](https://t.me/BotFather) → `/newbot`.
2. Edit `~/.agent-bridge/.env` — set `TELEGRAM_BOT_TOKEN`,
   `ASSISTANT_USER_NAME`, and `CLAUDE_CODE_OAUTH_TOKEN`
   (get one with `claude setup-token`).
3. `agent-bridge start`
4. Message the bot once — it replies with your user id. Add it to
   `TELEGRAM_ALLOWED_USER_IDS` in `.env`, then `agent-bridge restart`.
5. Linux only: `loginctl enable-linger $USER` so it survives logout.

## Managing the daemon

```
agent-bridge start | stop | restart | status
agent-bridge config                       # show settings (secrets masked)
agent-bridge config KEY=VALUE ...         # set them
agent-bridge logs [-f] [-n 200]
agent-bridge run          # foreground, for debugging
agent-bridge uninstall    # removes the service, keeps ~/.agent-bridge
```

Restarting the daemon never kills an in-flight Claude turn
(`AbandonProcessGroup` on launchd, `KillMode=process` on systemd).

## Telegram commands

| Command | What it does |
|---|---|
| `/help` | Help, host + current model |
| `/new` | Fresh session (old one stays reachable via `/sessions`) |
| `/stop` `/cancel` | Abort the running turn and every process it started |
| `/status` | Dashboard: units, detached sub-agents, watches, heartbeat — with stop/log buttons |
| `/agent` `/claude` `/codex` | Switch which agent answers in this chat; `/codex fix it` switches and sends |
| `/model` | Model picker for the current agent (persists across restarts) |
| `/context` | Context-window usage bar for the current session |
| `/sessions` | Switch between the last 5 sessions |
| `/summarize` | Recap the conversation |
| `/hb_arm 20m 8h` | Mechanical heartbeat: status-check prompt every 20m for 8h |
| `/hb` `/hb_freq` `/hb_message` `/hb_disarm` | Heartbeat controls |
| `/reconnect` `/disconnect` | OAuth re-auth / logout (Claude only) |
| `/restart` | Restart the daemon (the service manager respawns it) |
| `/code_review` `/security_review` `/simplify` `/verify` `/run` `/review` `/schedule` `/loop` | Passed through to the matching Claude skill (Claude only) |

## How follow-ups work

Claude's process exits at turn end — it cannot poll or sleep. For anything
longer than ~30s it launches the job detached (`nohup … &`) and registers a
watch:

```
va-watch pid 12345 "the pytest run"     # wake when the pid exits
va-watch file /tmp/build.done "build"   # wake when the file appears
va-watch in 15 "check the deploy"       # wake after 15 minutes
va-watch run "the build" -- make all    # start it detached + wake when it exits
```

`va-watch run` starts the command in its own session, sends its output to
`~/.agent-bridge/log/jobs/`, and registers the pid watch in one step. Codex
needs it (see below); Claude can use either form.

The bridge polls `watches.db` and re-invokes Claude with an
`[automated wake]` prompt when a watch fires. Watches expire after 8h by
default but **still fire** flagged as expired, so nothing is silently dropped.
Files/images Claude wants to send you are tagged `[[send:/path]]` in its reply
and uploaded to the chat.

## Claude and Codex

One bot can talk to both. Each chat has a current agent, and `/agent`,
`/claude` or `/codex` switches it:

```
/codex                    switch this chat to Codex
/claude fix the build     switch to Claude and send that message
/agent                    picker showing both, with their models
```

Each agent keeps **its own conversation, session history and model** for the
chat, so switching back resumes where that agent left off. They don't see each
other's conversation — but they share the workspace, so files one writes are
there for the other. The choice survives restarts.

Set which agent a chat starts on in `~/.agent-bridge/.env`:

```
AGENT_BACKEND=claude     # or codex
#CODEX_MODEL=            # empty = Codex's own configured default
#CODEX_BIN=codex
```

For Codex, install its CLI and run `codex login` on the host first (or set
`CODEX_API_KEY` in `.env`). Each turn runs
`codex exec --json --dangerously-bypass-approvals-and-sandbox`, resumed with
`codex exec resume <thread id>` — the same unattended, full-access model as
Claude, so the same security warnings apply.

How it behaves:

- **One turn at a time per chat.** Switching while a turn is running lets that
  turn finish on the old agent; your next message goes to the new one.
- **Wake-ups go back to whoever set them.** A watch registered by Codex wakes
  Codex even if the chat is on Claude by then; the reply is marked **Codex:**.
- **`/model`, `/context`, `/sessions` and `/new`** act on the current agent only.
- **Switching disarms the heartbeat**, since it is bound to one session.

What differs on Codex:

- **Background jobs** — Codex kills anything left in its process group when a
  turn ends, so a plain `nohup … &` job dies. The bridge tells Codex to use
  `va-watch run` instead, which survives.
- **`/model`** lists the models from Codex's own cache, plus "Codex default".
- **`/reconnect`, `/disconnect` and the skill commands** are Claude-only.
- **Usage limits** are reported but not auto-resumed, and `SHOW_COST` has
  nothing to show.

State is kept apart per agent (`.sessions.codex.json`, `.model.codex`; Claude's
files keep their original names), with the per-chat choice in `.agents.json`.
Adding another agent CLI means adding a class to `agent_bridge/backends.py`.

## Safety nets

- **Timeout** — a turn is aborted after `CLAUDE_TIMEOUT_MIN` minutes (default
  120; `0` disables). Like `/stop`, this kills the turn's whole process group,
  including detached jobs it launched *in that turn*. Jobs from earlier turns
  are untouched.
- **No blind re-runs** — if Claude dies partway through a turn after running
  tools, the bridge tells you and stops. It only retries by itself when nothing
  ran (e.g. a stale session id).
- **Audit log** — every prompt that reaches Claude (yours, wake-ups,
  heartbeats) and how the turn ended is appended to
  `~/.agent-bridge/log/audit.log` as JSON lines, owner-only. The commands
  Claude ran are in its own transcripts under `~/.claude/projects/`.
- **Tokens** — `/reconnect` stores the new OAuth token only in the instance
  `.env` (0600), with a single owner-only `.env.bak`. It is no longer exported
  from `~/.bashrc`/`~/.zshrc`, so on a host where `/reconnect` removes
  `~/.claude/.credentials.json` (Linux), an interactive `claude` in your own
  terminal needs its own `claude /login` afterwards.

## Tests

```bash
python3 -m unittest
```

Stdlib `unittest`, no dependencies, under ten seconds. The suite runs the real
daemon code against a fake `claude` and a fake `codex` (`tests/fake_*.py`) with
Telegram stubbed out, in a throwaway `$HOME` and instance dir — it never touches
`~/.agent-bridge` or `~/.claude`.

## Building the installer

```bash
/usr/bin/python3 -m venv build/venv          # arm64-native Python
build/venv/bin/pip install pyinstaller
./packaging/build_dmg.sh                     # -> dist/agent-bridge-<version>.dmg
```

Builds a PyInstaller binary (no Python needed on the target Mac), wraps it in a
`.pkg` with pre/post-install scripts, and stages a DMG with the installer, a
read-me, and an uninstaller. Signed + notarized builds:

```bash
DEVELOPER_ID_APP="Developer ID Application: You (TEAMID)" \
DEVELOPER_ID_INSTALLER="Developer ID Installer: You (TEAMID)" \
NOTARY_PROFILE=your-notary-profile \
./packaging/build_dmg.sh
```

The installer puts the binary in `/usr/local/agent-bridge` with shims at
`/usr/local/bin/{agent-bridge,va-watch}`, then runs the same per-user setup
`agent-bridge install` does. Install log: `/tmp/agent-bridge-install.log`.

## Layout

| Path | Purpose |
|---|---|
| `~/.agent-bridge/.env` | Config (chmod 600, never commit) |
| `~/.agent-bridge/workspace/` | Claude's cwd; incoming media in `workspace/inbox/` |
| `~/.agent-bridge/watches.db` | Watches + heartbeats (SQLite) |
| `~/.agent-bridge/log/bridge.log` | Daemon log (macOS; Linux uses journald) |
| `~/.agent-bridge/log/audit.log` | Prompts sent to the agent + turn outcomes (chmod 600) |
| `~/.agent-bridge/log/jobs/` | Output of jobs started with `va-watch run` |
| `~/.agent-bridge/.sessions.json` `.sessions_history.json` `.model` | Claude session state, model choice (`*.codex*` for Codex) |
| `~/.agent-bridge/.agents.json` | Which agent each chat is on |
| `~/Library/LaunchAgents/com.agent-bridge.plist` | macOS service |
| `~/.config/systemd/user/agent-bridge.service` | Linux service |

## Multiple bots

Set `VA_INSTANCE_DIR=/path/to/other-instance` before `agent-bridge install`
(and in the second service's environment) to run another bot — its own token,
sessions, workspace, and `watches.db` — from the same install.
