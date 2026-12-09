# Build a Telegram ⇄ Claude Code bridge

Build me a single-file Python daemon that lets me talk to Claude Code from
Telegram. I send a message, Claude Code runs on my Linux box with full tool
access, and the answer comes back in the chat.

Target: one `bot.py`, **Python 3 stdlib only** — no `python-telegram-bot`, no
`anthropic` SDK, no `requests`. Telegram is plain `urllib` against the HTTP
API. Claude is the `claude` CLI spawned as a subprocess. Plus a small `va-watch`
CLI and a systemd user unit.

Everything below is a hard requirement. The "why" notes explain the failure
each rule prevents — respect them.

---

## 1. Core architecture

**One Telegram message = one `claude -p` subprocess that exits when the turn
ends.** Continuity comes *only* from `--resume <session_id>`. There is no
long-lived Claude process.

The exact invocation:

```python
args = [
    CLAUDE_BIN, "-p", prompt,
    "--model", MODEL,
    "--output-format", "stream-json",
    "--verbose",
    "--include-partial-messages",
    "--dangerously-skip-permissions",
    "--append-system-prompt", TG_SYSTEM,
]
sid = sessions.get(str(chat_id))
if sid:
    args += ["--resume", sid]

claude_env = os.environ.copy()
claude_env["VA_BOT_TOKEN"]    = TOKEN         # sub-agents can reply to the right bot
claude_env["VA_CHAT_ID"]      = str(chat_id)  # va-watch learns its destination
claude_env["VA_INSTANCE_DIR"] = INSTANCE_DIR  # which bot instance

proc = subprocess.Popen(
    args, cwd=WORK_DIR, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    text=True, bufsize=1, start_new_session=True, env=claude_env,
)
```

- `start_new_session=True` is **required**: combined with `KillMode=process` in
  the systemd unit, restarting the bot does not kill an in-flight Claude run.
- `stderr` to DEVNULL — all signal comes from the stream-json on stdout.
- `cwd=WORK_DIR` — a dedicated `workspace/` dir. That's Claude's working dir.

## 2. Ingress: long-poll, never a webhook

`main()` loops forever on `getUpdates` with `timeout=50`. **Before** each poll,
tick the side systems:

```python
while True:
    watches_tick()       # fire due wake-ups
    heartbeats_tick()    # user-armed timer
    resp = tg("getUpdates", timeout=50, offset=offset)
```

Ticking *before* the poll is deliberate: if Telegram is down or erroring, wake-ups
must still fire instead of starving behind the failure.

`tg(method, **params)` is the whole Telegram client: urlencode → POST →
`json.load`, wrapped in try/except returning `{"ok": False}`.

## 3. Dispatch rules

- **Auth gate**: `user_id` must be in `TELEGRAM_ALLOWED_USER_IDS` (comma list),
  else reply "Not authorized (your id: N)". If the allowlist is *empty*, reply
  with the id and instructions to add it — that's the bootstrap path.
- **Drop messages older than 600s** (`msg["date"]`). Otherwise a restart after
  downtime replays a backlog of stale requests.
- Accept `text` **or** `caption` (so captioned photos work).
- Slash commands listed below are handled locally and never reach Claude.
  A `SKILLS` dict maps `/code_review` → the real skill `/code-review` (Telegram
  commands can't contain hyphens) — same for `security_review`, `simplify`,
  `verify`, `run`, `review`, `schedule`, `loop`.
- Anything else → `runner.submit(text, files)`.

## 4. Per-chat queue

A `ChatRunner` class, one instance per `chat_id`, so the Telegram loop never
blocks:

- Busy → append to queue, reply `"Noted — I'll pick that up right after this."`
- Free → send a random human ack (`"On it."`, `"Let me check."`, `"One sec..."`,
  `"Looking into that."`, `"Got it — give me a moment."`), start a typing thread
  that re-sends `sendChatAction` every 4s, run the turn in a daemon thread.
- `submit(..., announce=False)` suppresses the ack — used by automated wakes, so
  the eventual report is the only message the user sees.
- `_finish_turn()` pops the next queued job.
- `stop()` sets a `threading.Event` and terminates the process → `/stop`.

## 5. Attachments

Photos, documents, voice, video, video_note, audio, sticker. Download via
`getFile` → `https://api.telegram.org/file/bot<TOKEN>/<path>` → save to
`workspace/inbox/<ts>_<name>`. For photos pick the largest `file_size`.

Append to the prompt as a note — Claude reads the file itself:

```
[user sent a photo, saved at /path/to/inbox/1234_pic.jpg]
```

## 6. Reading the stream

Read stdout line by line, `json.loads` each:

| event type | action |
|---|---|
| `stream_event` → `delta.text_delta` | buffer text |
| `stream_event` → `content_block.tool_use` | tool narration |
| `assistant` → content blocks (`text`, `tool_use`) | same |
| `result` | terminal event — return it |

A `StreamSink` class buffers and flushes on a ~2s throttle. In **QUIET mode
(default, `TG_QUIET=1`)** nothing is emitted mid-stream — only the typing
indicator shows, and the final result is sent as one clean message. Set
`TG_QUIET=0` to see the play-by-play for debugging.

Tool narration should be human, not raw JSON: `Bash` → `"Running a command: …"`,
`Read` → `"Reading /path"`, `Write`/`Edit` → `"Editing /path"`, else
`"Using <name>..."`. De-duplicate identical labels within a turn.

Loop guards: a `stop_ev` Event (from `/stop`) and an optional timeout, both
closing the pipes and terminating the process.

## 7. Terminal event handling — get these right

From the `result` event:

1. **Persist `session_id`** to `.sessions.json`. If it differs from the stored
   one, a `--resume` silently failed and forked a fresh session — push the old
   id to `.sessions_history.json` so `/sessions` can reach it.
2. **`is_error` + usage/session limit** → regex the reset time out of the
   message (`limit ... resets at 10pm`), and register an `at` watch shortly
   after it to auto-resume. Tell the user the scheduled time.
3. **`is_error` + 401 / expired / authenticate** → force a token refresh by
   running a throwaway `claude -p ok --model claude-haiku-4-5-20251001`, then
   retry the turn **once** (guard with a `retry_auth=False` flag so it can't
   loop). If it still fails, show a 🔄 Reconnect inline button.
4. **Non-zero exit with a session id** → drop the session and retry once
   (`retry_without_session=False` on the recursive call).
5. The CLI sometimes delivers the limit message as a *normal* result, not an
   error — also check `^you.?ve hit your\b` on success.

## 8. Egress

- `[[send:/path/to/file]]` tags in Claude's reply are extracted and uploaded as
  real Telegram photos/documents via multipart. Images (jpeg/png/webp) →
  `sendPhoto`, everything else → `sendDocument`.
- Chunk text at 3500 chars, splitting on paragraph then line boundaries, with a
  hard character-split fallback so an unsplittable blob still sends.
- Convert markdown → Telegram HTML. Telegram only allows
  `<b> <i> <u> <s> <code> <pre> <a href> <blockquote>`. Lists, headers and
  tables must be rendered as plain text. The converter must **always** return
  balanced, well-formed HTML.
- **If Telegram rejects the HTML, re-send the chunk as plain text.** A converter
  bug must never brick the channel.

## 9. The wake system — the hard part

Claude's process exits at turn end and the harness kills its background tasks.
So Claude *cannot* follow up on its own. Solve it with a shared SQLite table.

**`watches.db`, table `watches`:**
`id, chat_id, kind, target, note, created_at, fire_at, expires_at, status, fired_at`
where `kind` ∈ `pid` | `file` | `at`.

**A `va-watch` CLI** (on PATH, reads `$VA_CHAT_ID` and `$VA_INSTANCE_DIR` from
the env the bot injected):

```
va-watch pid <pid> "<note>" [expire_hours]    # wake when that pid exits
va-watch file <path> "<note>" [expire_hours]  # wake when that file appears
va-watch in <minutes> "<note>"                # wake after a delay
va-watch list                                 # last 20 watches
```

Guard rails that matter:
- `va-watch pid` on an already-dead pid must **refuse** with a message telling
  Claude to just report the result, or watch the real worker pid / a marker file.
- `va-watch file` on an existing path must **refuse** the same way.
- No `$VA_CHAT_ID` → refuse. Never register a watch with no destination.

**`watches_tick()`** checks each pending row — `os.kill(pid, 0)` for pid,
`os.path.exists` for file, clock for at — and claims it with a conditional
`UPDATE ... WHERE id=? AND status='pending'`, skipping if `rowcount == 0` (so a
parallel firing can't double-send). On fire, submit with `announce=False`:

```
[automated wake — not a message from <USER>] A watch you registered fired:
<note> — <what happened> (registered N min ago). Check the actual
results/output now and send <USER> a short factual report. If follow-up
background work is needed, launch it and register a new watch.
```

**Default expiry 8h, and an expired watch still fires** — flagged as expired,
with text telling Claude to investigate whether the job is stuck. Nothing is
ever silently dropped.

## 10. The system prompt

`--append-system-prompt` must tell the model the bridge's physics, or it will
promise follow-ups it can never deliver:

```
You are chatting with <USER> on Telegram through a bridge that runs each of
your turns as a one-shot `claude -p` process. Reply like a human coworker:
short, clear, conversational. Hard facts about this bridge — work WITH them:
1. Only your FINAL message of a turn is delivered to Telegram; mid-turn text
is dropped. Put everything <USER> needs in your last message.
2. When your turn ends, your process EXITS and harness background tasks are
KILLED. Foreground wait loops (sleep/until/while) only make you unresponsive.
For any work >30s: launch it detached (`nohup ... > /path/log 2>&1 &`),
capture the real worker pid ($!), then register a watch so the bridge wakes
you when it's done:
   va-watch pid <pid> "<what it is>"        -> wakes you when the pid exits
   va-watch file <path> "<what it is>"      -> wakes you when the file appears
   va-watch in <minutes> "<what to check>"  -> wakes you after a delay
3. NEVER promise to follow up, monitor, or report back without registering a
watch in the same turn. An unwatched promise is never kept — nothing else
re-invokes you.
4. A message starting with [automated wake] comes from the bridge, not
<USER>: check the actual results and report immediately.
5. A message starting with [heartbeat] is a mechanical timer: answer in ONE
short line unless something finished, failed or stalled since the last check
— then give details.
```

Make `<USER>` come from an `ASSISTANT_USER_NAME` env var. Do not hardcode a name.

## 11. Commands

Register all of these with `setMyCommands` at startup.

| Command | Behaviour |
|---|---|
| `/start`, `/help` | Help text naming the host and current model |
| `/new` | Drop the session id (fresh start). Archive the old one to history so `/sessions` can return to it. Auto-disarm the heartbeat. |
| `/stop`, `/cancel` | Terminate the running turn. "Stopped. What's next?" / "Nothing running." |
| `/status` | Inline-keyboard dashboard: active systemd `--user` units matching configurable prefixes, count + hints of detached `claude -p` sub-agents (`pgrep -af`), pending watches, armed heartbeats. Buttons: ⏹ stop unit, 📄 log (last 20 journalctl lines), 🔄 Refresh, 🧹 Clean finished (`reset-failed`). |
| `/model` | Inline picker, ✅ on the active one. Persist choice to a `.model` file so it survives restarts and overrides the env default. |
| `/context` | Read the session JSONL, take the **last** `usage` block, compute `input + cache_creation + cache_read` against the model's window. Render a 20-char `█░` bar, token breakdown, message count, session id. Warn over 80%. |
| `/sessions` | Inline picker of the last 5 sessions, labelled `"Aug 06 07:15 · last thing you said"`. Prune entries whose JSONL is gone. |
| `/summarize` | Ask Claude to summarize the conversation and compact context. |
| `/id` | Reply with the Telegram user id. |
| `/hb_arm [freq] [ttl]` | Arm the mechanical heartbeat, e.g. `/hb_arm 20m 8h`. |
| `/hb_disarm`, `/hb_freq`, `/hb_message`, `/hb` | Disarm / set interval / view-set prompt / status. |
| `/reconnect`, `/disconnect` | OAuth re-auth and logout (section 13). |
| `/restart` | Exit so systemd respawns with updated code (section 12). |
| Skill passthroughs | `/code_review`, `/security_review`, `/simplify`, `/verify`, `/run`, `/review`, `/schedule`, `/loop` |

### Session picker ordering bug to avoid

When switching sessions: remove the chosen id from history **first**, *then*
archive the current one. Do it the other way round and the cap-at-5 can evict
the very entry you're switching to.

### Finding a session's JSONL

Sessions live in `~/.claude/projects/<escaped-cwd>/<session_id>.jsonl`. The
cwd-escaping rule is non-trivial — **search all project dirs** for the filename
rather than trying to reproduce it.

For the `/sessions` label, read the **last 512KB** of the file to find the last
user message: tool-result turns can bury it hundreds of KB deep.

## 12. `/restart`

Set a flag, then **commit the update offset before exiting** — three attempts at
`getUpdates(offset=offset, timeout=0, limit=1)` — otherwise Telegram redelivers
`/restart` on respawn and you get a restart loop. Then `os._exit(0)` and let
systemd bring it back.

## 13. OAuth reconnect

Drive `claude /login` on a **pty** (it's interactive), send the auth URL to
Telegram, treat the user's next non-slash message as the auth code, scrape the
`sk-ant-oat01-…` token out of the output with a regex.

Three pitfalls to avoid:

1. **`claude auth logout` revokes whatever token it finds in the environment.**
   Always run it with `CLAUDE_CODE_OAUTH_TOKEN` stripped from the env. Running
   it with the inherited env means every `/reconnect` revokes the very token it
   was meant to renew.
2. **Verify a new token in a throwaway `CLAUDE_CONFIG_DIR`** (a `mkdtemp`) with
   a cheap `claude -p "reply with exactly: TOKEN_OK" --model haiku`, so the real
   `~/.claude` is neither read nor written during verification.
3. After installing, **delete the short-lived credentials file** that would
   otherwise shadow the long-lived token, and write the token to every `.env`
   that reads it plus `~/.bashrc`. Back up each file before overwriting.

## 14. Mechanical heartbeat

A fixed-interval timer that injects a status-check prompt — the guaranteed floor
under the event-driven watches, since it doesn't depend on Claude remembering to
register anything. Table `heartbeats` in the same DB:
`chat_id, armed, freq_s, message, next_fire, disarm_at, fires, session_id`.

Rules:
- Minimum 2 min interval. Default TTL 8h, then auto-disarm with a notice.
- **Bind to the session it was armed on.** If the current session id differs,
  auto-disarm and say so — a heartbeat pointed at a dead session is noise.
  `/new` and `/sessions` disarm explicitly; the tick catches the rest.
- **Never stack behind a busy turn** — if the runner is busy, push `next_fire`
  out 60s.
- **Skip a beat if a watch woke that chat in the last 180s** — it already
  produced a report.

## 15. Quality bar

- **Atomic JSON writes**: write to a temp file then `os.replace`. `sessions` is
  written from multiple daemon threads; a plain `open(w)` + `json.dump` can be
  read mid-truncation.
- **Guard shared mutable state with a lock** — `sessions`, `session_history`
  and the runner registry are touched by concurrent per-chat threads.
- Use the `logging` module with timestamps and levels, not bare `print`.
- Don't blanket-swallow exceptions. Where you must catch broadly (a tick that
  can't be allowed to kill the loop), log the exception — never a bare `pass`.
- No hardcoded usernames, uids, or absolute home paths anywhere. Everything
  personal comes from env vars.

## 16. Config & deployment

`.env` next to `bot.py`:

```
TELEGRAM_BOT_TOKEN=            # from @BotFather
TELEGRAM_ALLOWED_USER_IDS=     # comma-separated; message the bot to learn yours
ASSISTANT_USER_NAME=           # the name Claude calls you in chat
CLAUDE_CODE_OAUTH_TOKEN=       # long-lived token, ~1yr
#CLAUDE_BIN=~/.local/bin/claude
#CLAUDE_MODEL=claude-opus-5
#CLAUDE_WORK_DIR=./workspace
#CLAUDE_TIMEOUT_MIN=0          # 0 = no timeout
#TG_QUIET=1                    # 0 = stream tool narration
#SHOW_COST=0
```

Support a `VA_INSTANCE_DIR` env var so a second bot (own token, own sessions,
own workspace, own watches.db) can run from the same `bot.py`.

**Model picker** — offer the current models, id passed verbatim to `--model`:

```python
MODELS = [
    ("claude-opus-5",              "Opus 5 — most capable"),
    ("claude-fable-5-1",           "Fable 5.1"),
    ("claude-sonnet-5",            "Sonnet 5 — fast & strong"),
    ("claude-haiku-4-5-20251001",  "Haiku 4.5 — fastest & cheapest"),
]
```

**systemd user unit** (`~/.config/systemd/user/`):

```ini
[Unit]
Description=Telegram to Claude Code bridge
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=%h/<dir>
ExecStart=/usr/bin/python3 %h/<dir>/bot.py
Restart=always
RestartSec=5
# Only kill bot.py on restart — leave in-flight claude runs alive
KillMode=process
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin

[Install]
WantedBy=default.target
```

Enable with `systemctl --user enable --now <unit>` and
`loginctl enable-linger $USER` so it survives logout.

Also write a `README.md`: create the bot with @BotFather, put the token in
`.env`, start the unit, message the bot once to get your user id, add it to
`TELEGRAM_ALLOWED_USER_IDS`, restart.

---

## Security note

This runs Claude with `--dangerously-skip-permissions` — full unattended shell
access on the host, as the user running the unit. That is the point (it's a
personal remote-control bot), but it means **the allowlist is the only thing
between a Telegram message and a root-adjacent shell.** Never run it with an
empty allowlist, and don't put the bot in a group chat.
