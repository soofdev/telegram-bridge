#!/usr/bin/env python3
"""
bot.py — Telegram ⇄ coding-agent bridge (Claude Code or OpenAI Codex).

One Telegram message = one agent CLI subprocess (`claude -p` / `codex exec`);
continuity by resuming the session. The CLI specifics live in backends.py.
Python 3 stdlib only. See README.md for setup.
"""

import html as html_mod
import json
import logging
import os
import platform
import random
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

BIN_DIR = os.path.dirname(os.path.abspath(sys.executable))
INSTANCE_DIR = os.path.abspath(
    os.path.expanduser(os.environ.get("VA_INSTANCE_DIR", "~/.agent-bridge"))
)
os.makedirs(INSTANCE_DIR, exist_ok=True)
os.environ["VA_INSTANCE_DIR"] = INSTANCE_DIR


from agent_bridge import backends
from agent_bridge.envfile import load_env_file as _load_env_file
from agent_bridge.envfile import write_private as _write_private


_load_env_file(os.path.join(INSTANCE_DIR, ".env"))

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ALLOWED = {
    int(x)
    for x in os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").replace(" ", "").split(",")
    if x.strip().lstrip("-").isdigit()
}
USER_NAME = os.environ.get("ASSISTANT_USER_NAME", "the user")
# The agent a chat starts on; /agent, /claude and /codex switch it per chat.
DEFAULT_BACKEND = backends.get(os.environ.get("AGENT_BACKEND")).name   # claude (default) | codex
CLAUDE_BIN = os.path.expanduser(os.environ.get("CLAUDE_BIN", "claude"))  # login flow only
WORK_DIR = os.path.abspath(
    os.path.expanduser(
        os.environ.get("CLAUDE_WORK_DIR", os.path.join(INSTANCE_DIR, "workspace"))
    )
)
INBOX_DIR = os.path.join(WORK_DIR, "inbox")
TIMEOUT_MIN = int(os.environ.get("CLAUDE_TIMEOUT_MIN") or 120)  # 0 = no timeout
TG_QUIET = os.environ.get("TG_QUIET", "1") != "0"
SHOW_COST = os.environ.get("SHOW_COST", "0") == "1"
STATUS_UNIT_PREFIXES = [
    p.strip()
    for p in os.environ.get("VA_STATUS_UNIT_PREFIXES", "").split(",")
    if p.strip()
]

API = f"https://api.telegram.org/bot{TOKEN}"
FILE_API = f"https://api.telegram.org/file/bot{TOKEN}"

ACTIVE_FILE = os.path.join(INSTANCE_DIR, ".agents.json")
DB_PATH = os.path.join(INSTANCE_DIR, "watches.db")
AUDIT_LOG = os.path.join(INSTANCE_DIR, "log", "audit.log")

HAIKU = "claude-haiku-4-5-20251001"   # cheap model for Claude token probes

ACKS = [
    "On it.",
    "Let me check.",
    "One sec...",
    "Looking into that.",
    "Got it — give me a moment.",
]

MSG_MAX = 3500
STALE_SECS = 600
DEFAULT_WATCH_EXPIRE_H = 8
HB_MIN_FREQ = 120
HB_DEFAULT_FREQ = 1200
HB_DEFAULT_TTL = 8 * 3600
HB_DEFAULT_MESSAGE = (
    "[heartbeat] Mechanical status check. Is anything running, finished, failed "
    "or stalled since the last check? Answer in ONE short line unless something "
    "changed — then give details."
)

def _system_prompt(backend):
    return f"""You are chatting with {USER_NAME} on Telegram through a bridge that runs each of
your turns as a one-shot `{backend.oneshot}` process. Reply like a human coworker:
short, clear, conversational. Hard facts about this bridge — work WITH them:
1. Only your FINAL message of a turn is delivered to Telegram; mid-turn text
is dropped. Put everything {USER_NAME} needs in your last message.
2. When your turn ends, your process EXITS and harness background tasks are
KILLED. Foreground wait loops (sleep/until/while) only make you unresponsive.
{backend.detach_help}
3. NEVER promise to follow up, monitor, or report back without registering a
watch in the same turn. An unwatched promise is never kept — nothing else
re-invokes you.
4. A message starting with [automated wake] comes from the bridge, not
{USER_NAME}: check the actual results and report immediately.
5. A message starting with [heartbeat] is a mechanical timer: answer in ONE
short line unless something finished, failed or stalled since the last check
— then give details.
To send {USER_NAME} a file or image, include [[send:/absolute/path]] in your
final message and the bridge uploads it to Telegram."""

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("bridge")

# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------

STATE_LOCK = threading.Lock()


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception:
        log.exception("failed to read %s", path)
        return default


def _save_json(path, obj):
    """Atomic write: temp file + os.replace (concurrent daemon threads write these)."""
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


class Agent:
    """One backend plus this instance's state for it: its binary, the chosen
    model, and each chat's current session and recent-session history."""

    def __init__(self, backend):
        self.backend = backend
        self.name = backend.name
        self.label = backend.label
        self.bin = os.path.expanduser(os.environ.get(backend.bin_env) or backend.bin_default)
        self.system_prompt = _system_prompt(backend)
        # Session ids and model names mean nothing to another backend, so each
        # keeps its own state files (Claude's keep the original names).
        sfx = backend.state_suffix
        self.sessions_file = os.path.join(INSTANCE_DIR, f".sessions{sfx}.json")
        self.history_file = os.path.join(INSTANCE_DIR, f".sessions_history{sfx}.json")
        self.model_file = os.path.join(INSTANCE_DIR, f".model{sfx}")
        self.sessions = _load_json(self.sessions_file, {})   # str(chat_id) -> session_id
        self.history = _load_json(self.history_file, {})     # str(chat_id) -> [session_id,...]
        self.model = os.environ.get(backend.model_env) or backend.model_default
        try:
            with open(self.model_file, encoding="utf-8") as f:
                self.model = f.read().strip() or self.model
        except FileNotFoundError:
            pass
        except Exception:
            log.exception("could not read %s", self.model_file)

    def model_name(self):
        """Model for display — a backend may run its own configured default."""
        return self.model or "default"

    def installed(self):
        return shutil.which(self.bin) is not None


AGENTS = {b.name: Agent(b) for b in backends.BACKENDS.values()}
ACTIVE = _load_json(ACTIVE_FILE, {})   # str(chat_id) -> backend name; absent = DEFAULT_BACKEND


def agent_for(chat_id):
    """The agent this chat is currently talking to."""
    return AGENTS.get(ACTIVE.get(str(chat_id))) or AGENTS[DEFAULT_BACKEND]


RUNNERS = {}                   # chat_id -> ChatRunner
LAST_WAKE = {}                 # chat_id -> ts of last fired watch (heartbeat skip)
PENDING_AUTH = {}              # chat_id -> login flow state
STATUS_UNITS = {}              # chat_id -> [unit names] (for status buttons)
SESS_PICK = {}                 # chat_id -> (agent name, [session ids]) for /sessions buttons
RESTART_REQUESTED = threading.Event()


def archive_session(agent, chat_key, sid):
    """Push a session id to the front of history, cap at 5."""
    if not sid:
        return
    with STATE_LOCK:
        h = agent.history.setdefault(chat_key, [])
        if sid in h:
            h.remove(sid)
        h.insert(0, sid)
        del h[5:]
        _save_json(agent.history_file, agent.history)


AUDIT_LOCK = threading.Lock()


def audit(event, chat_id, **fields):
    """Append one JSON line to the owner-only audit log: every prompt that
    reaches the agent and how the turn ended. Never raises."""
    rec = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "event": event,
        "chat_id": chat_id,
        **fields,
    }
    try:
        with AUDIT_LOCK:
            fd = os.open(AUDIT_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        log.exception("audit write failed")


# ---------------------------------------------------------------------------
# Telegram client (all of it)
# ---------------------------------------------------------------------------


def tg(method, **params):
    """POST to the Bot API. Returns parsed JSON, or {"ok": False} on any error."""
    poll = params.get("timeout", 0) if method == "getUpdates" else 0
    data = {}
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, (dict, list)):
            v = json.dumps(v)
        data[k] = v
    try:
        req = urllib.request.Request(
            f"{API}/{method}", urllib.parse.urlencode(data).encode()
        )
        with urllib.request.urlopen(req, timeout=(poll or 0) + 20) as r:
            return json.load(r)
    except Exception as e:
        log.warning("tg %s failed: %s", method, e)
        return {"ok": False, "description": str(e)}


def tg_upload(method, chat_id, field, path, caption=None):
    """Multipart upload for sendPhoto / sendDocument."""
    boundary = uuid.uuid4().hex
    parts = []

    def add_field(name, value):
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode()
        )

    add_field("chat_id", chat_id)
    if caption:
        add_field("caption", caption[:1000])
    fname = os.path.basename(path)
    with open(path, "rb") as f:
        blob = f.read()
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
            f'filename="{fname}"\r\nContent-Type: application/octet-stream\r\n\r\n'
        ).encode()
        + blob
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    try:
        req = urllib.request.Request(
            f"{API}/{method}",
            body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except Exception as e:
        log.warning("tg upload %s failed: %s", method, e)
        return {"ok": False, "description": str(e)}


# ---------------------------------------------------------------------------
# Markdown -> Telegram HTML
# ---------------------------------------------------------------------------


def _esc(s):
    return html_mod.escape(s, quote=False)


def _inline_md(seg):
    """Convert inline markdown in an already-fence-free segment. Always balanced:
    every tag comes from a paired-regex substitution on escaped text."""
    seg = _esc(seg)
    seg = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", seg)
    seg = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", seg, flags=re.S)
    seg = re.sub(r"__(.+?)__", r"<b>\1</b>", seg, flags=re.S)
    seg = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<i>\1</i>", seg)
    seg = re.sub(r"(?<![\w_])_([^_\n]+)_(?![\w_])", r"<i>\1</i>", seg)
    seg = re.sub(r"~~(.+?)~~", r"<s>\1</s>", seg, flags=re.S)
    seg = re.sub(
        r"\[([^\]]+)\]\((https?://[^\s)]+)\)", r'<a href="\2">\1</a>', seg
    )
    # Headers / hr / bullets: Telegram has no block tags for them — plain text.
    seg = re.sub(r"(?m)^#{1,6}\s+(.+?)\s*$", r"<b>\1</b>", seg)
    seg = re.sub(r"(?m)^\s*(?:[-*_]\s*){3,}$", "———", seg)
    seg = re.sub(r"(?m)^(\s*)[*+]\s+", r"\1- ", seg)
    return seg


def md_to_html(text):
    """Markdown -> Telegram-safe HTML. Only allowed tags; always well-formed."""
    out, pos = [], 0
    for m in re.finditer(r"```[a-zA-Z0-9_+\-.]*\n?(.*?)(?:```|\Z)", text, re.S):
        out.append(_inline_md(text[pos : m.start()]))
        code = m.group(1).rstrip("\n")
        if code:
            out.append(f"<pre>{_esc(code)}</pre>")
        pos = m.end()
    out.append(_inline_md(text[pos:]))
    return "".join(out)


def chunk_text(text, limit=MSG_MAX):
    """Split on paragraphs, then lines, then hard characters as a last resort."""
    chunks = []
    for para_block in _split_on(text, "\n\n", limit):
        if len(para_block) <= limit:
            chunks.append(para_block)
            continue
        for line_block in _split_on(para_block, "\n", limit):
            if len(line_block) <= limit:
                chunks.append(line_block)
            else:
                chunks.extend(
                    line_block[i : i + limit] for i in range(0, len(line_block), limit)
                )
    return [c for c in chunks if c.strip()]


def _split_on(text, sep, limit):
    parts, cur = [], ""
    for piece in text.split(sep):
        candidate = f"{cur}{sep}{piece}" if cur else piece
        if len(candidate) <= limit:
            cur = candidate
        else:
            if cur:
                parts.append(cur)
            cur = piece
    if cur:
        parts.append(cur)
    return parts or [""]


def send_text(chat_id, text, reply_markup=None):
    """Chunk, convert to HTML, send. If Telegram rejects the HTML, resend the
    chunk as plain text — a converter bug must never brick the channel."""
    if not text.strip():
        return
    chunks = chunk_text(text)
    for i, chunk in enumerate(chunks):
        markup = reply_markup if i == len(chunks) - 1 else None
        resp = tg(
            "sendMessage",
            chat_id=chat_id,
            text=md_to_html(chunk),
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=markup,
        )
        if not resp.get("ok"):
            tg(
                "sendMessage",
                chat_id=chat_id,
                text=chunk,
                disable_web_page_preview=True,
                reply_markup=markup,
            )


SEND_TAG = re.compile(r"\[\[send:([^\]\n]+)\]\]")
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def deliver(chat_id, text):
    """Final egress: extract [[send:...]] file tags, upload them, send the text."""
    files = []

    def _collect(m):
        files.append(m.group(1).strip())
        return ""

    text = SEND_TAG.sub(_collect, text).strip()
    for path in files:
        path = os.path.expanduser(path)
        if not os.path.isfile(path):
            send_text(chat_id, f"(couldn't send `{path}` — file not found)")
            continue
        ext = os.path.splitext(path)[1].lower()
        method, field = (
            ("sendPhoto", "photo") if ext in IMAGE_EXTS else ("sendDocument", "document")
        )
        resp = tg_upload(method, chat_id, field, path)
        if not resp.get("ok") and method == "sendPhoto":
            resp = tg_upload("sendDocument", chat_id, "document", path)
        if not resp.get("ok"):
            send_text(chat_id, f"(failed to upload `{path}`)")
    if text:
        send_text(chat_id, text)


# ---------------------------------------------------------------------------
# watches.db — the wake system + heartbeats
# ---------------------------------------------------------------------------


def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS watches(
                 id INTEGER PRIMARY KEY AUTOINCREMENT,
                 chat_id INTEGER NOT NULL,
                 kind TEXT NOT NULL,
                 target TEXT,
                 note TEXT,
                 created_at REAL,
                 fire_at REAL,
                 expires_at REAL,
                 status TEXT DEFAULT 'pending',
                 fired_at REAL,
                 agent TEXT)"""
        )
        # Databases from before per-chat agent switching lack the column.
        if "agent" not in [r[1] for r in conn.execute("PRAGMA table_info(watches)")]:
            conn.execute("ALTER TABLE watches ADD COLUMN agent TEXT")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS heartbeats(
                 chat_id INTEGER PRIMARY KEY,
                 armed INTEGER DEFAULT 0,
                 freq_s INTEGER,
                 message TEXT,
                 next_fire REAL,
                 disarm_at REAL,
                 fires INTEGER DEFAULT 0,
                 session_id TEXT)"""
        )


def add_watch(chat_id, kind, target, note, fire_at=None,
              expire_hours=DEFAULT_WATCH_EXPIRE_H, agent=None):
    now = time.time()
    with db() as conn:
        conn.execute(
            "INSERT INTO watches(chat_id, kind, target, note, created_at, fire_at,"
            " expires_at, status, agent) VALUES(?,?,?,?,?,?,?, 'pending', ?)",
            (chat_id, kind, str(target), note, now, fire_at,
             (fire_at or now) + expire_hours * 3600, agent),
        )


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def watches_tick():
    try:
        now = time.time()
        with db() as conn:
            rows = conn.execute(
                "SELECT id, chat_id, kind, target, note, created_at, fire_at,"
                " expires_at, agent FROM watches WHERE status='pending'"
            ).fetchall()
        for wid, chat_id, kind, target, note, created_at, fire_at, expires_at, owner in rows:
            happened = None
            if kind == "pid":
                if not _pid_alive(int(target)):
                    happened = f"pid {target} has exited"
            elif kind == "file":
                if os.path.exists(target):
                    happened = f"the file {target} now exists"
            elif kind == "at":
                if now >= (fire_at or 0):
                    happened = "the scheduled time arrived"
            expired = expires_at and now > expires_at
            if not happened and expired:
                hrs = (now - created_at) / 3600
                happened = (
                    f"EXPIRED after {hrs:.1f}h without the awaited event — the job "
                    "may be stuck or dead; investigate whether it is still running"
                )
            if not happened:
                continue
            # Conditional claim so a parallel firing can't double-send.
            with db() as conn:
                cur = conn.execute(
                    "UPDATE watches SET status=?, fired_at=? WHERE id=? AND status='pending'",
                    ("expired" if expired else "fired", now, wid),
                )
                if cur.rowcount == 0:
                    continue
            LAST_WAKE[chat_id] = now
            age_min = int((now - (created_at or now)) / 60)
            prompt = (
                f"[automated wake — not a message from {USER_NAME}] A watch you "
                f"registered fired: {note} — {happened} (registered {age_min} min "
                f"ago). Check the actual results/output now and send {USER_NAME} a "
                "short factual report. If follow-up background work is needed, "
                "launch it and register a new watch."
            )
            log.info("watch %s fired for chat %s: %s", wid, chat_id, note)
            # Wake the agent that set the watch, even if the chat has since
            # switched to the other one — only it has the context.
            get_runner(chat_id).submit(prompt, announce=False, agent=owner)
    except Exception:
        log.exception("watches_tick failed")


def hb_get(chat_id):
    with db() as conn:
        return conn.execute(
            "SELECT armed, freq_s, message, next_fire, disarm_at, fires, session_id"
            " FROM heartbeats WHERE chat_id=?",
            (chat_id,),
        ).fetchone()


def hb_set(chat_id, **cols):
    keys = ["armed", "freq_s", "message", "next_fire", "disarm_at", "fires", "session_id"]
    row = hb_get(chat_id)
    vals = dict(zip(keys, row)) if row else {
        "armed": 0, "freq_s": HB_DEFAULT_FREQ, "message": HB_DEFAULT_MESSAGE,
        "next_fire": 0, "disarm_at": 0, "fires": 0, "session_id": "",
    }
    vals.update(cols)
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO heartbeats(chat_id, armed, freq_s, message,"
            " next_fire, disarm_at, fires, session_id) VALUES(?,?,?,?,?,?,?,?)",
            (chat_id, vals["armed"], vals["freq_s"], vals["message"],
             vals["next_fire"], vals["disarm_at"], vals["fires"], vals["session_id"]),
        )


def hb_disarm(chat_id, notify=None):
    row = hb_get(chat_id)
    if row and row[0]:
        hb_set(chat_id, armed=0)
        if notify:
            send_text(chat_id, notify)
        return True
    return False


def heartbeats_tick():
    try:
        now = time.time()
        with db() as conn:
            rows = conn.execute(
                "SELECT chat_id, freq_s, message, next_fire, disarm_at, fires,"
                " session_id FROM heartbeats WHERE armed=1 AND next_fire<=?",
                (now,),
            ).fetchall()
        for chat_id, freq_s, message, next_fire, disarm_at, fires, hb_sid in rows:
            if disarm_at and now > disarm_at:
                hb_disarm(chat_id, "💤 Heartbeat TTL reached — disarmed.")
                continue
            cur_sid = agent_for(chat_id).sessions.get(str(chat_id))
            if hb_sid and cur_sid and hb_sid != cur_sid:
                # Bound session is gone — a heartbeat pointed at a dead session is noise.
                hb_disarm(
                    chat_id,
                    "💤 Heartbeat disarmed — the session it was armed on is no "
                    "longer active.",
                )
                continue
            runner = get_runner(chat_id)
            if runner.busy:
                hb_set(chat_id, next_fire=now + 60)  # never stack behind a busy turn
                continue
            if now - LAST_WAKE.get(chat_id, 0) < 180:
                hb_set(chat_id, next_fire=now + freq_s)  # a watch just reported
                continue
            updates = {"next_fire": now + freq_s, "fires": fires + 1}
            if not hb_sid and cur_sid:
                updates["session_id"] = cur_sid  # bind on first fire if armed pre-session
            hb_set(chat_id, **updates)
            log.info("heartbeat fired for chat %s", chat_id)
            runner.submit(message or HB_DEFAULT_MESSAGE, announce=False)
    except Exception:
        log.exception("heartbeats_tick failed")


# ---------------------------------------------------------------------------
# Stream reading
# ---------------------------------------------------------------------------


def narrate_tool(name, tool_input):
    tool_input = tool_input or {}
    if name == "Bash":
        cmd = (tool_input.get("command") or "").strip().replace("\n", " ")
        return f"Running a command: {cmd[:120]}…" if len(cmd) > 120 else f"Running a command: {cmd}"
    if name == "Read":
        return f"Reading {tool_input.get('file_path', '')}"
    if name in ("Write", "Edit"):
        return f"Editing {tool_input.get('file_path', '')}"
    return f"Using {name}..."


class StreamSink:
    """Buffers streamed text/tool narration; flushes on a ~2s throttle.
    In QUIET mode nothing is emitted mid-stream."""

    def __init__(self, chat_id):
        self.chat_id = chat_id
        self.buf = []
        self.last_flush = time.time()
        self.seen_tools = set()

    def text(self, s):
        if TG_QUIET or not s:
            return
        self.buf.append(s)
        if time.time() - self.last_flush >= 2:
            self.flush()

    def tool(self, name, tool_input):
        if TG_QUIET:
            return
        label = narrate_tool(name, tool_input)
        if label in self.seen_tools:  # de-duplicate identical labels within a turn
            return
        self.seen_tools.add(label)
        self.flush()
        send_text(self.chat_id, f"🔧 {label}")

    def flush(self):
        if self.buf:
            send_text(self.chat_id, "".join(self.buf))
            self.buf = []
        self.last_flush = time.time()


# ---------------------------------------------------------------------------
# The turn: one claude -p subprocess
# ---------------------------------------------------------------------------

LIMIT_RE = re.compile(
    r"limit[^.]*?resets?\s*(?:at\s*)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.I
)
HIT_LIMIT_RE = re.compile(r"^you.?ve hit your\b", re.I)
AUTH_ERR_RE = re.compile(r"401|unauthorized|expired|authenticate|oauth.*(revoked|invalid)", re.I)


def _kill_turn(proc, sig=signal.SIGTERM):
    """Signal the turn's whole process group. claude runs in its own session
    (start_new_session), so the group is claude plus everything it spawned
    this turn — killing only claude would leave its commands running."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        # Already gone. macOS reports EPERM, not ESRCH, for a group whose
        # members have all exited but aren't reaped yet.
        pass
    except Exception:
        log.exception("could not signal process group %s", proc.pid)


def _remember_session(agent, chat_id, new_sid):
    chat_key = str(chat_id)
    with STATE_LOCK:
        old = agent.sessions.get(chat_key)
        agent.sessions[chat_key] = new_sid
        _save_json(agent.sessions_file, agent.sessions)
    if old and old != new_sid:
        # --resume silently failed and forked a fresh session; keep the old
        # id reachable via /sessions.
        log.warning("chat %s: session forked %s -> %s", chat_id, old, new_sid)
        archive_session(agent, chat_key, old)


def run_turn(agent, chat_id, prompt, stop_ev, runner, allow_auth_retry=True,
             allow_session_retry=True):
    """Run one agent turn and deliver its reply. Returns the outcome for the
    audit log: ok / stopped / timeout / crashed / usage_limit / auth_error /
    error."""
    chat_key = str(chat_id)
    with STATE_LOCK:
        sid = agent.sessions.get(chat_key)
    args = agent.backend.command(agent.bin, prompt, agent.model, sid, agent.system_prompt)

    agent_env = os.environ.copy()
    agent_env["VA_BOT_TOKEN"] = TOKEN          # sub-agents can reply to the right bot
    agent_env["VA_CHAT_ID"] = str(chat_id)     # va-watch learns its destination
    agent_env["VA_AGENT"] = agent.name         # ...and which agent to wake
    agent_env["VA_INSTANCE_DIR"] = INSTANCE_DIR
    # Make va-watch resolvable even if the install's bin dir isn't on PATH.
    if not shutil.which("va-watch", path=agent_env.get("PATH")):
        agent_env["PATH"] = BIN_DIR + os.pathsep + agent_env.get("PATH", "")

    log.info("chat %s: starting %s turn (model=%s resume=%s)",
             chat_id, agent.backend.name, agent.model_name(), sid or "-")
    # stdin is closed: both CLIs read extra input from a piped stdin otherwise.
    proc = subprocess.Popen(
        args, cwd=WORK_DIR, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, bufsize=1, start_new_session=True,
        env=agent_env,
    )
    runner.proc = proc

    sink = StreamSink(chat_id)
    parser = agent.backend.parser()
    acted = False      # a tool ran — the turn may have changed things
    aborted = False
    seen_sid = None
    started = time.time()
    timeout_s = TIMEOUT_MIN * 60 if TIMEOUT_MIN else None

    try:
        while True:
            if stop_ev.is_set():
                aborted = True
                _kill_turn(proc)
                return "stopped"
            if timeout_s and time.time() - started > timeout_s:
                aborted = True
                _kill_turn(proc)
                send_text(
                    chat_id,
                    f"⏱️ Timed out after {TIMEOUT_MIN} min. Turn aborted, along with "
                    "anything it was still running. (`CLAUDE_TIMEOUT_MIN` sets the limit.)",
                )
                return "timeout"
            ready, _, _ = select.select([proc.stdout], [], [], 1.0)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            line = proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            finished = False
            for kind, *data in parser.feed(ev):
                if kind == "session":
                    seen_sid = data[0]
                elif kind == "text":
                    sink.text(data[0])
                elif kind == "tool":
                    acted = True
                    sink.tool(*data)
                elif kind == "done":
                    finished = True
            if finished:
                break
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=15)
        except Exception:
            # An aborted turn takes its whole group down; a finished one must
            # leave the detached jobs it launched alive.
            if aborted:
                _kill_turn(proc, signal.SIGKILL)
            else:
                proc.kill()
        runner.proc = None

    if stop_ev.is_set():
        return "stopped"

    # --- No terminal event: the process died on us -------------------------
    result = parser.result()
    if result is None:
        if acted:
            # It died mid-work. Re-running the prompt could repeat commands
            # that already ran — never do that automatically. Keep the session
            # so the transcript of what happened stays reachable.
            log.warning("chat %s: %s exited %s mid-turn; not re-running",
                        chat_id, agent.backend.name, proc.returncode)
            if seen_sid:
                _remember_session(agent, chat_id, seen_sid)
            send_text(
                chat_id,
                f"⚠️ {agent.label} exited (code {proc.returncode}) partway through, after "
                "it had already run tools. I did NOT re-run your request — ask me "
                "what state things are in before trying again.",
            )
            return "crashed"
        if sid and allow_session_retry:
            # Nothing ran (typically a stale --resume id), so a retry in a
            # fresh session can't repeat anything.
            log.warning("chat %s: no result event, dropping session %s and retrying", chat_id, sid)
            archive_session(agent, chat_key, sid)
            with STATE_LOCK:
                agent.sessions.pop(chat_key, None)
                _save_json(agent.sessions_file, agent.sessions)
            return run_turn(agent, chat_id, prompt, stop_ev, runner,
                            allow_auth_retry=allow_auth_retry, allow_session_retry=False)
        send_text(chat_id, f"⚠️ {agent.label} exited (code {proc.returncode}) without a result.")
        return "crashed"

    # --- Persist the session id -------------------------------------------
    if result.session_id:
        _remember_session(agent, chat_id, result.session_id)

    text, is_error = result.text, result.is_error
    low = text.lower()

    # --- Usage/session limit (error, or delivered as a *normal* result) ----
    if (is_error and "limit" in low) or (not is_error and HIT_LIMIT_RE.match(text.strip())):
        m = LIMIT_RE.search(low)
        if m:
            hour = int(m.group(1)) % 12
            minute = int(m.group(2) or 0)
            if (m.group(3) or "").lower() == "pm":
                hour += 12
            now = datetime.now()
            reset = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if reset <= now:
                reset += timedelta(days=1)
            fire_at = reset.timestamp() + 300  # shortly after the reset
            add_watch(chat_id, "at", "",
                      "usage limit reset — check in and resume the interrupted work",
                      fire_at=fire_at, agent=agent.name)
            send_text(
                chat_id,
                f"⏳ Hit the usage limit. I'll automatically resume around "
                f"{datetime.fromtimestamp(fire_at).strftime('%H:%M')}.",
            )
            return "usage_limit"
        send_text(chat_id, f"⏳ Hit the usage limit:\n{text}")
        return "usage_limit"

    # --- Auth failure: refresh once, then offer Reconnect -------------------
    if is_error and AUTH_ERR_RE.search(low):
        if not agent.backend.supports_login:
            send_text(chat_id, f"🔒 {agent.label} authentication failed:\n{text}\n\n{agent.backend.login_hint}")
            return "auth_error"
        if allow_auth_retry:
            log.warning("chat %s: auth error, forcing a token refresh", chat_id)
            try:
                subprocess.run(
                    [CLAUDE_BIN, "-p", "ok", "--model", HAIKU],
                    cwd=WORK_DIR, capture_output=True, timeout=120,
                )
            except Exception:
                log.exception("token refresh probe failed")
            return run_turn(agent, chat_id, prompt, stop_ev, runner,
                            allow_auth_retry=False,
                            allow_session_retry=allow_session_retry)
        send_text(
            chat_id,
            f"🔒 Claude authentication failed:\n{text}",
            reply_markup={"inline_keyboard": [[{"text": "🔄 Reconnect", "callback_data": "rc"}]]},
        )
        return "auth_error"

    # --- Non-zero exit with a session id: drop it and retry once ------------
    # Only if no tool ran — otherwise the retry could repeat what already happened.
    if (agent.backend.retry_fresh_on_error and proc.returncode not in (0, None) and is_error
            and sid and allow_session_retry and not acted):
        log.warning("chat %s: exit %s with session %s — dropping and retrying",
                    chat_id, proc.returncode, sid)
        archive_session(agent, chat_key, sid)
        with STATE_LOCK:
            agent.sessions.pop(chat_key, None)
            _save_json(agent.sessions_file, agent.sessions)
        return run_turn(agent, chat_id, prompt, stop_ev, runner,
                        allow_auth_retry=allow_auth_retry, allow_session_retry=False)

    if is_error:
        send_text(chat_id, f"⚠️ {text or f'{agent.label} returned an error.'}")
        return "error"

    # --- Success -------------------------------------------------------------
    if agent is not agent_for(chat_id) and text:
        # A wake answered by the agent this chat has since switched away from.
        text = f"**{agent.label}:** {text}"
    if TG_QUIET:
        deliver(chat_id, text or "(empty reply)")
    else:
        sink.flush()
        # Text already streamed; still honour [[send:...]] tags.
        leftover = "".join(m.group(0) for m in SEND_TAG.finditer(text))
        if leftover:
            deliver(chat_id, leftover)
        elif not sink.seen_tools and not text:
            send_text(chat_id, "(empty reply)")
    if SHOW_COST and result.cost is not None:
        send_text(chat_id, f"💸 ${result.cost:.4f}")
    return "ok"


# ---------------------------------------------------------------------------
# Per-chat queue
# ---------------------------------------------------------------------------


class ChatRunner:
    def __init__(self, chat_id):
        self.chat_id = chat_id
        self.lock = threading.Lock()
        self.queue = []
        self.busy = False
        self.proc = None
        self.stop_ev = threading.Event()

    def submit(self, text, announce=True, agent=None):
        """Queue a turn. `agent` pins it to a backend by name; by default it
        runs on whichever agent the chat is on when the turn starts."""
        with self.lock:
            if self.busy:
                self.queue.append((text, announce, agent))
                if announce:
                    send_text(self.chat_id, "Noted — I'll pick that up right after this.")
                return
            self.busy = True
        if announce:
            send_text(self.chat_id, random.choice(ACKS))
        threading.Thread(target=self._run, args=(text, agent), daemon=True).start()

    def _run(self, text, agent_name=None):
        agent = AGENTS.get(agent_name) or agent_for(self.chat_id)
        self.stop_ev.clear()
        typing_stop = threading.Event()
        threading.Thread(
            target=self._typing_loop, args=(typing_stop,), daemon=True
        ).start()
        if text.startswith("[automated wake"):
            source = "wake"
        elif text.startswith("[heartbeat]"):
            source = "heartbeat"
        else:
            source = "user"
        started = time.time()
        outcome = "exception"
        audit("turn_start", self.chat_id, source=source, backend=agent.name, model=agent.model_name(),
              session=agent.sessions.get(str(self.chat_id)), prompt=text)
        try:
            outcome = run_turn(agent, self.chat_id, text, self.stop_ev, self)
        except Exception:
            log.exception("turn crashed for chat %s", self.chat_id)
            send_text(self.chat_id, "⚠️ Something went wrong running that turn.")
        finally:
            audit("turn_end", self.chat_id, outcome=outcome,
                  seconds=round(time.time() - started, 1),
                  session=agent.sessions.get(str(self.chat_id)))
            typing_stop.set()
            self._finish_turn()

    def _typing_loop(self, stop):
        tg("sendChatAction", chat_id=self.chat_id, action="typing")
        while not stop.wait(4):
            tg("sendChatAction", chat_id=self.chat_id, action="typing")

    def _finish_turn(self):
        nxt = None
        with self.lock:
            self.busy = False
            if self.queue:
                nxt = self.queue.pop(0)
        if nxt:
            self.submit(nxt[0], announce=False, agent=nxt[2])

    def stop(self):
        """Terminate the running turn and everything it spawned. Returns True
        if something was running."""
        with self.lock:
            was_busy = self.busy
            self.queue.clear()
        self.stop_ev.set()
        p = self.proc
        if p:
            _kill_turn(p)
        return was_busy


def get_runner(chat_id):
    with STATE_LOCK:
        r = RUNNERS.get(chat_id)
        if r is None:
            r = RUNNERS[chat_id] = ChatRunner(chat_id)
        return r


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------

ATTACHMENT_KINDS = [
    ("photo", "photo"),
    ("document", "document"),
    ("voice", "voice message"),
    ("audio", "audio file"),
    ("video", "video"),
    ("video_note", "video note"),
    ("sticker", "sticker"),
]


def download_attachments(msg):
    """Save incoming media to workspace/inbox; return prompt notes."""
    notes = []
    for key, label in ATTACHMENT_KINDS:
        if key not in msg:
            continue
        obj = msg[key]
        if key == "photo":  # array of sizes — pick the largest
            obj = max(obj, key=lambda p: p.get("file_size", 0))
        info = tg("getFile", file_id=obj.get("file_id"))
        if not info.get("ok"):
            notes.append(f"[user sent a {label}, but the download failed]")
            continue
        remote = info["result"]["file_path"]
        name = obj.get("file_name") or os.path.basename(remote)
        name = re.sub(r"[^\w.\-]", "_", name)
        dest = os.path.join(INBOX_DIR, f"{int(time.time())}_{name}")
        try:
            with urllib.request.urlopen(f"{FILE_API}/{remote}", timeout=120) as r, \
                    open(dest, "wb") as out:
                out.write(r.read())
            notes.append(f"[user sent a {label}, saved at {dest}]")
        except Exception:
            log.exception("attachment download failed")
            notes.append(f"[user sent a {label}, but the download failed]")
    return notes


# ---------------------------------------------------------------------------
# OAuth reconnect (pty-driven `claude /login`)
# ---------------------------------------------------------------------------

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*(?:\x07|\x1b\\)|\r")
OAT_RE = re.compile(r"sk-ant-oat01-[A-Za-z0-9_\-]+")
URL_RE = re.compile(r"https://[^\s\x1b\"'<>]+")


def _pty_read(fd, seconds, until=None):
    """Read from a pty fd for up to `seconds`, optionally stopping when a regex hits."""
    out = ""
    deadline = time.time() + seconds
    while time.time() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.5)
        if not ready:
            if until and until.search(out):
                break
            continue
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        out += chunk.decode("utf-8", errors="replace")
        if until and until.search(ANSI_RE.sub("", out)):
            # keep reading briefly in case more arrives
            time.sleep(0.5)
            try:
                while select.select([fd], [], [], 0.2)[0]:
                    more = os.read(fd, 4096)
                    if not more:
                        break
                    out += more.decode("utf-8", errors="replace")
            except OSError:
                pass
            break
    return ANSI_RE.sub("", out)


def start_login(chat_id):
    import pty

    _cleanup_login(chat_id)
    pid, fd = pty.fork()
    if pid == 0:  # child
        # NEVER let logout/login see the old token — `claude auth logout`
        # revokes whatever token it finds in the environment.
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_OAUTH_TOKEN"}
        try:
            os.execvpe(CLAUDE_BIN, [CLAUDE_BIN, "/login"], env)
        finally:
            os._exit(127)
    out = _pty_read(fd, 30, until=URL_RE)
    m = URL_RE.search(out)
    if not m:
        _kill_login(pid, fd)
        send_text(chat_id, "⚠️ Couldn't get an auth URL out of `claude /login`. Try again or log in on the host.")
        return
    PENDING_AUTH[chat_id] = {"pid": pid, "fd": fd, "stage": "await_code", "ts": time.time()}
    send_text(
        chat_id,
        f"🔑 Open this URL, authorize, then paste the code back here as your next message:\n\n{m.group(0)}",
    )


def feed_auth_code(chat_id, code):
    st = PENDING_AUTH.get(chat_id)
    if not st:
        return False
    fd, pid = st["fd"], st["pid"]
    try:
        os.write(fd, (code.strip() + "\r").encode())
    except OSError:
        _cleanup_login(chat_id)
        send_text(chat_id, "⚠️ Login process died. Run /reconnect again.")
        return True
    out = _pty_read(fd, 90, until=OAT_RE)
    _cleanup_login(chat_id)
    m = OAT_RE.search(out)
    if not m:
        # /login may complete without printing a long-lived token; check creds file.
        creds = _read_credentials_token()
        if creds:
            m = OAT_RE.search(creds)
    if not m:
        low = out.lower()
        if "logged in" in low or "login successful" in low or "success" in low:
            send_text(chat_id, "✅ Logged in (short-lived credentials). /restart to pick it up.")
        else:
            send_text(chat_id, "⚠️ Couldn't extract a token from the login output. Try /reconnect again.")
        return True
    token = m.group(0)
    send_text(chat_id, "Got a token — verifying…")
    if not verify_token(token):
        send_text(chat_id, "⚠️ The new token failed verification. Not installed.")
        return True
    install_token(token)
    send_text(chat_id, "✅ New token verified and saved to the bridge's .env. /restart to make sure everything picks it up.")
    return True


def _read_credentials_token():
    for p in ("~/.claude/.credentials.json", "~/.claude/credentials.json"):
        p = os.path.expanduser(p)
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    return f.read()
            except Exception:
                pass
    return None


def _kill_login(pid, fd):
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.kill(pid, 15)
    except OSError:
        pass


def _cleanup_login(chat_id):
    st = PENDING_AUTH.pop(chat_id, None)
    if st:
        _kill_login(st["pid"], st["fd"])


def verify_token(token):
    """Verify in a throwaway CLAUDE_CONFIG_DIR so the real ~/.claude is
    neither read nor written during verification."""
    tmp = tempfile.mkdtemp(prefix="va-verify-")
    env = os.environ.copy()
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    env["CLAUDE_CONFIG_DIR"] = tmp
    try:
        r = subprocess.run(
            [CLAUDE_BIN, "-p", "reply with exactly: TOKEN_OK", "--model", HAIKU],
            capture_output=True, text=True, timeout=120, env=env, cwd=WORK_DIR,
        )
        return "TOKEN_OK" in (r.stdout or "")
    except Exception:
        log.exception("token verification failed")
        return False


def _backup(path):
    """Keep ONE owner-only copy at <path>.bak — these files hold secrets, so
    backups must not be world-readable or pile up."""
    if os.path.isfile(path):
        try:
            with open(path, "rb") as f:
                data = f.read()
            _write_private(f"{path}.bak", data)
        except Exception:
            log.exception("backup of %s failed", path)


def install_token(token):
    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = token
    # Delete the short-lived credentials file that would shadow the token.
    for p in ("~/.claude/.credentials.json", "~/.claude/credentials.json"):
        p = os.path.expanduser(p)
        if os.path.isfile(p):
            _backup(p)
            try:
                os.remove(p)
            except OSError:
                log.exception("could not remove %s", p)
    # The instance .env is the only place the token is stored. It is NOT
    # written to shell rc files: that would hand it to every shell and
    # everything launched from one.
    path = os.path.join(INSTANCE_DIR, ".env")
    if not os.path.isfile(path):
        return
    _backup(path)
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
        done = False
        for i, ln in enumerate(lines):
            if re.match(r"\s*#?\s*CLAUDE_CODE_OAUTH_TOKEN\s*=", ln):
                lines[i] = f"CLAUDE_CODE_OAUTH_TOKEN={token}"
                done = True
                break
        if not done:
            lines.append(f"CLAUDE_CODE_OAUTH_TOKEN={token}")
        _write_private(path, "\n".join(lines) + "\n")
    except Exception:
        log.exception("could not update %s", path)


def disconnect(chat_id):
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_OAUTH_TOKEN"}
    try:
        r = subprocess.run(
            [CLAUDE_BIN, "auth", "logout"],
            capture_output=True, text=True, timeout=60, env=env,
        )
        send_text(chat_id, f"Logged out.\n{(r.stdout or r.stderr or '').strip()[:500]}")
    except Exception as e:
        send_text(chat_id, f"⚠️ Logout failed: {e}")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

COMMANDS_META = [
    ("start", "Help"),
    ("help", "Help"),
    ("new", "Start a fresh session"),
    ("stop", "Stop the running turn"),
    ("cancel", "Stop the running turn"),
    ("status", "Dashboard: units, sub-agents, watches, heartbeats"),
    ("agent", "Switch agent: " + " / ".join(a.label for a in AGENTS.values())),
    ("model", "Pick the model"),
    ("context", "Context window usage"),
    ("sessions", "Switch between recent sessions"),
    ("summarize", "Summarize the conversation"),
    ("id", "Show your Telegram user id"),
    ("hb_arm", "Arm heartbeat: /hb_arm 20m 8h"),
    ("hb_disarm", "Disarm heartbeat"),
    ("hb_freq", "Set heartbeat interval"),
    ("hb_message", "View/set heartbeat prompt"),
    ("hb", "Heartbeat status"),
    ("restart", "Restart the bridge"),
]
COMMANDS_META += [(a.name, f"Switch to {a.label}") for a in AGENTS.values()]
COMMANDS_META += [("reconnect", "Re-auth Claude (OAuth)"), ("disconnect", "Log Claude out")]
# Telegram command -> the agent whose skill it is.
SKILL_OWNER = {cmd: a for a in AGENTS.values() for cmd in a.backend.skills}
COMMANDS_META += [(cmd, f"Run the {a.backend.skills[cmd]} skill ({a.label})")
                  for cmd, a in SKILL_OWNER.items()]


def parse_duration(s):
    """'20m' / '8h' / '90s' / '1d' / bare number = minutes. Returns seconds or None."""
    m = re.fullmatch(r"(\d+)\s*([smhd]?)", (s or "").strip().lower())
    if not m:
        return None
    mult = {"": 60, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    return int(m.group(1)) * mult


def fmt_dur(secs):
    secs = int(secs)
    if secs % 3600 == 0:
        return f"{secs // 3600}h"
    if secs % 60 == 0:
        return f"{secs // 60}m"
    return f"{secs}s"


def cmd_help(chat_id):
    agent = agent_for(chat_id)
    skills = agent.backend.skills
    others = [a.label for a in AGENTS.values() if a is not agent]
    send_text(
        chat_id,
        f"🤖 {agent.backend.product} bridge on `{platform.node()}`\n"
        f"Model: `{agent.model_name()}`\n\n"
        f"Send me anything and {agent.label} runs it on the box with full tool access. "
        "Photos/files land in the workspace inbox.\n\n"
        f"/agent — switch to {' / '.join(others)}\n"
        "/new — fresh session · /stop — abort turn\n"
        "/status — dashboard · /model — pick model\n"
        "/context — window usage · /sessions — switch session\n"
        "/summarize — recap · /hb_arm 20m 8h — heartbeat\n"
        + ("/reconnect — re-auth · " if agent.backend.supports_login else "")
        + "/restart — restart bridge"
        + ("\nSkills: " + " ".join(f"/{k}" for k in skills) if skills else ""),
    )


def cmd_agent(chat_id):
    current = agent_for(chat_id)
    rows = [[{"text": f"{'✅ ' if a is current else ''}{a.label} · {a.model_name()}",
              "callback_data": f"ag:{a.name}"}] for a in AGENTS.values()]
    send_text(chat_id, "Which agent should answer here?", reply_markup={"inline_keyboard": rows})


def switch_agent(chat_id, name):
    """Point this chat at another agent. Each keeps its own conversation, so
    switching back picks up where that agent left off. Returns True if the
    chat is on `name` afterwards."""
    agent = AGENTS[name]
    if agent is agent_for(chat_id):
        send_text(chat_id, f"Already talking to {agent.label}.")
        return True
    if not agent.installed():
        send_text(chat_id, f"⚠️ {agent.label} isn't installed on this host "
                           f"(no `{agent.bin}` on the PATH). Staying on "
                           f"{agent_for(chat_id).label}.")
        return False
    with STATE_LOCK:
        ACTIVE[str(chat_id)] = name
        _save_json(ACTIVE_FILE, ACTIVE)
    hb_disarm(chat_id, "💤 Heartbeat auto-disarmed (switched agent).")
    resumed = ("continuing its earlier conversation here"
               if agent.sessions.get(str(chat_id)) else "starting a fresh conversation")
    note = " The turn already running finishes on the previous agent." \
        if get_runner(chat_id).busy else ""
    send_text(chat_id, f"🔀 Now talking to **{agent.label}** (`{agent.model_name()}`), "
                       f"{resumed}.{note}")
    return True


def cmd_new(chat_id):
    agent = agent_for(chat_id)
    chat_key = str(chat_id)
    with STATE_LOCK:
        old = agent.sessions.pop(chat_key, None)
        _save_json(agent.sessions_file, agent.sessions)
    if old:
        archive_session(agent, chat_key, old)
    hb_disarm(chat_id, "💤 Heartbeat auto-disarmed (new session).")
    send_text(chat_id, "🆕 Fresh session. What are we doing?")


def cmd_status(chat_id):
    text, markup = build_status(chat_id)
    send_text(chat_id, text, reply_markup=markup)


def _run_out(args, timeout=15):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.stdout or ""
    except Exception as e:
        log.warning("command %s failed: %s", args[0], e)
        return ""


def build_status(chat_id):
    agent = agent_for(chat_id)
    lines = [f"📊 *Status* — `{platform.node()}` · {agent.label} · model `{agent.model_name()}`", ""]
    units = []
    out = _run_out(["systemctl", "--user", "list-units", "--type=service",
                    "--state=running", "--no-legend", "--plain"])
    for ln in out.splitlines():
        unit = ln.split()[0] if ln.split() else ""
        if not unit.endswith(".service"):
            continue
        if STATUS_UNIT_PREFIXES and not any(unit.startswith(p) for p in STATUS_UNIT_PREFIXES):
            continue
        units.append(unit)
    lines.append(f"*Units running:* {len(units)}")
    lines.extend(f"  · `{u}`" for u in units[:10])

    agents = []
    for ln in _run_out(["pgrep", "-af", "claude"]).splitlines():
        if " -p " in f" {ln} " and "bot.py" not in ln:
            agents.append(ln)
    lines.append(f"*Detached claude sub-agents:* {len(agents)}")
    for a in agents[:5]:
        hint = re.sub(r"^\d+\s+", "", a)[:70]
        lines.append(f"  · `{hint}`")

    with db() as conn:
        pending = conn.execute(
            "SELECT kind, target, note FROM watches WHERE status='pending' AND chat_id=?",
            (chat_id,),
        ).fetchall()
    lines.append(f"*Pending watches:* {len(pending)}")
    for k, t, n in pending[:8]:
        lines.append(f"  · {k} `{t}` — {n[:50]}")

    row = hb_get(chat_id)
    if row and row[0]:
        nxt = max(0, int(row[3] - time.time()))
        lines.append(f"*Heartbeat:* armed, every {fmt_dur(row[1])}, next in {nxt // 60}m, fired {row[5]}×")
    else:
        lines.append("*Heartbeat:* disarmed")

    STATUS_UNITS[chat_id] = units
    buttons = []
    for i, u in enumerate(units[:6]):
        short = u.replace(".service", "")[:22]
        buttons.append([
            {"text": f"⏹ {short}", "callback_data": f"st:s:{i}"},
            {"text": f"📄 {short}", "callback_data": f"st:l:{i}"},
        ])
    buttons.append([
        {"text": "🔄 Refresh", "callback_data": "st:r"},
        {"text": "🧹 Clean finished", "callback_data": "st:c"},
    ])
    return "\n".join(lines), {"inline_keyboard": buttons}


def cmd_model(chat_id):
    agent = agent_for(chat_id)
    rows = []
    for i, (mid, label) in enumerate(agent.backend.models()):
        mark = "✅ " if mid == agent.model else ""
        # The agent's name rides along so a stale button can't set one
        # agent's model on the other.
        rows.append([{"text": f"{mark}{label}", "callback_data": f"m:{agent.name}:{i}"}])
    send_text(chat_id, f"Pick a model for {agent.label}:", reply_markup={"inline_keyboard": rows})


def cmd_context(chat_id):
    agent = agent_for(chat_id)
    sid = agent.sessions.get(str(chat_id))
    if not sid:
        send_text(chat_id, "No active session — nothing in context yet.")
        return
    usage = agent.backend.session_usage(sid, agent.model)
    if not usage:
        send_text(chat_id, "Couldn't find usage data for this session.")
        return
    used, window = usage["used"], usage["window"]
    pct = min(1.0, used / window)
    bar = "█" * round(pct * 20) + "░" * (20 - round(pct * 20))
    msg = (
        f"🧠 *Context* `{bar}` {pct * 100:.0f}%\n"
        f"{used:,} / {window:,} tokens\n"
        + "".join(f"  {name}: {n:,}\n" for name, n in usage["parts"])
        + f"Messages: {usage['messages']} · session `{sid[:8]}…`"
    )
    if pct > 0.8:
        msg += "\n\n⚠️ Over 80% — consider /new or /summarize."
    send_text(chat_id, msg)


def cmd_sessions(chat_id):
    agent = agent_for(chat_id)
    chat_key = str(chat_id)
    cur = agent.sessions.get(chat_key)
    with STATE_LOCK:
        hist = list(agent.history.get(chat_key, []))
    candidates = ([cur] if cur else []) + [s for s in hist if s != cur]
    rows, ids, pruned = [], [], False
    for sid in candidates:
        label = agent.backend.session_label(sid)
        if label is None:  # JSONL gone — prune
            if sid in hist:
                pruned = True
                hist.remove(sid)
            continue
        mark = "✅ " if sid == cur else ""
        ids.append(sid)
        rows.append([{"text": f"{mark}{label}", "callback_data": f"sess:{len(ids) - 1}"}])
        if len(ids) >= 5:
            break
    if pruned:
        with STATE_LOCK:
            agent.history[chat_key] = hist
            _save_json(agent.history_file, agent.history)
    if not rows:
        send_text(chat_id, "No sessions yet.")
        return
    SESS_PICK[chat_id] = (agent.name, ids)
    send_text(chat_id, f"Recent {agent.label} sessions:", reply_markup={"inline_keyboard": rows})


def switch_session(agent, chat_id, sid):
    chat_key = str(chat_id)
    # Remove the chosen id from history FIRST, then archive the current one —
    # the other order can evict the very entry we're switching to at the cap.
    with STATE_LOCK:
        h = agent.history.setdefault(chat_key, [])
        if sid in h:
            h.remove(sid)
        _save_json(agent.history_file, agent.history)
        cur = agent.sessions.get(chat_key)
    if cur and cur != sid:
        archive_session(agent, chat_key, cur)
    with STATE_LOCK:
        agent.sessions[chat_key] = sid
        _save_json(agent.sessions_file, agent.sessions)
    hb_disarm(chat_id, "💤 Heartbeat auto-disarmed (switched session).")
    send_text(chat_id, f"↩️ Switched to session `{sid[:8]}…` — {agent.backend.session_label(sid) or ''}")


def cmd_hb_arm(chat_id, args):
    parts = args.split()
    freq = parse_duration(parts[0]) if parts else HB_DEFAULT_FREQ
    ttl = parse_duration(parts[1]) if len(parts) > 1 else HB_DEFAULT_TTL
    if freq is None or ttl is None:
        send_text(chat_id, "Usage: /hb_arm [freq] [ttl] — e.g. `/hb_arm 20m 8h`")
        return
    freq = max(HB_MIN_FREQ, freq)
    now = time.time()
    hb_set(chat_id, armed=1, freq_s=freq, next_fire=now + freq,
           disarm_at=now + ttl, fires=0, session_id=agent_for(chat_id).sessions.get(str(chat_id)) or "")
    send_text(chat_id, f"💓 Heartbeat armed: every {fmt_dur(freq)} for {fmt_dur(ttl)}.")


def cmd_hb_status(chat_id):
    row = hb_get(chat_id)
    if not row or not row[0]:
        send_text(chat_id, "💤 Heartbeat disarmed. Arm with `/hb_arm 20m 8h`.")
        return
    armed, freq_s, message, next_fire, disarm_at, fires, hb_sid = row
    send_text(
        chat_id,
        f"💓 Armed — every {fmt_dur(freq_s)}\n"
        f"Next in {max(0, int(next_fire - time.time())) // 60}m · fired {fires}×\n"
        f"Auto-disarms {datetime.fromtimestamp(disarm_at).strftime('%b %d %H:%M') if disarm_at else 'never'}\n"
        f"Session: `{(hb_sid or 'unbound')[:8]}`",
    )


def handle_command(chat_id, text):
    cmd, _, args = text.partition(" ")
    cmd = cmd[1:].split("@")[0].lower()
    args = args.strip()
    runner = get_runner(chat_id)
    agent = agent_for(chat_id)

    if cmd in ("start", "help"):
        cmd_help(chat_id)
    elif cmd == "new":
        cmd_new(chat_id)
    elif cmd in ("stop", "cancel"):
        send_text(chat_id, "Stopped. What's next?" if runner.stop() else "Nothing running.")
    elif cmd == "status":
        cmd_status(chat_id)
    elif cmd == "agent":
        cmd_agent(chat_id)
    elif cmd in AGENTS:
        # "/codex" switches; "/codex fix the build" switches and sends.
        if switch_agent(chat_id, cmd) and args:
            runner.submit(args)
    elif cmd == "model":
        cmd_model(chat_id)
    elif cmd == "context":
        cmd_context(chat_id)
    elif cmd == "sessions":
        cmd_sessions(chat_id)
    elif cmd == "summarize":
        runner.submit(
            f"Summarize this conversation so far for {USER_NAME}: current state of "
            "any ongoing work, open threads, and decisions made. Keep it tight. "
            "Then compact your context if you can."
        )
    elif cmd == "id":
        send_text(chat_id, f"Your chat id here: `{chat_id}`")
    elif cmd == "hb_arm":
        cmd_hb_arm(chat_id, args)
    elif cmd == "hb_disarm":
        send_text(chat_id, "💤 Disarmed." if hb_disarm(chat_id) else "Heartbeat wasn't armed.")
    elif cmd == "hb_freq":
        freq = parse_duration(args)
        if freq is None:
            send_text(chat_id, "Usage: /hb_freq 20m")
        else:
            freq = max(HB_MIN_FREQ, freq)
            hb_set(chat_id, freq_s=freq, next_fire=time.time() + freq)
            send_text(chat_id, f"💓 Interval set to {fmt_dur(freq)}.")
    elif cmd == "hb_message":
        if args:
            hb_set(chat_id, message=f"[heartbeat] {args}" if not args.startswith("[heartbeat]") else args)
            send_text(chat_id, "💓 Heartbeat prompt updated.")
        else:
            row = hb_get(chat_id)
            send_text(chat_id, f"Current heartbeat prompt:\n\n{(row[2] if row else HB_DEFAULT_MESSAGE)}")
    elif cmd == "hb":
        cmd_hb_status(chat_id)
    elif cmd in ("reconnect", "disconnect") and not agent.backend.supports_login:
        send_text(chat_id, f"/{cmd} is for Claude's login — switch with /claude first. "
                           f"{agent.backend.login_hint}")
    elif cmd == "reconnect":
        start_login(chat_id)
    elif cmd == "disconnect":
        disconnect(chat_id)
    elif cmd == "restart":
        send_text(chat_id, "♻️ Restarting…")
        RESTART_REQUESTED.set()
    elif cmd in agent.backend.skills:
        runner.submit(f"/{agent.backend.skills[cmd]} {args}".strip())
    elif cmd in SKILL_OWNER:
        owner = SKILL_OWNER[cmd]
        send_text(chat_id, f"/{cmd} is a {owner.label} skill — switch with /{owner.name} first.")
    else:
        send_text(chat_id, f"Unknown command /{cmd}. Try /help.")


# ---------------------------------------------------------------------------
# Callback queries (inline buttons)
# ---------------------------------------------------------------------------


def handle_callback(cq):
    cq_id = cq.get("id")
    uid = (cq.get("from") or {}).get("id")
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    data = cq.get("data", "")
    if uid not in ALLOWED or chat_id is None:
        tg("answerCallbackQuery", callback_query_id=cq_id, text="Not authorized.")
        return
    if (msg.get("chat") or {}).get("type") != "private":
        tg("answerCallbackQuery", callback_query_id=cq_id, text="Private chats only.")
        return
    try:
        if data.startswith("m:"):
            _, name, idx = data.split(":")
            agent = AGENTS[name]
            agent.model = agent.backend.models()[int(idx)][0]
            try:
                with open(agent.model_file, "w", encoding="utf-8") as f:
                    f.write(agent.model)
            except Exception:
                log.exception("could not persist model choice")
            tg("answerCallbackQuery", callback_query_id=cq_id, text=f"Model: {agent.model_name()}")
            send_text(chat_id, f"🧠 {agent.label} model set to `{agent.model_name()}`.")
        elif data.startswith("ag:"):
            tg("answerCallbackQuery", callback_query_id=cq_id)
            switch_agent(chat_id, data[3:])
        elif data.startswith("sess:"):
            name, ids = SESS_PICK.get(chat_id, (None, []))
            idx = int(data[5:])
            if idx < len(ids):
                switch_session(AGENTS[name], chat_id, ids[idx])
            tg("answerCallbackQuery", callback_query_id=cq_id)
        elif data == "rc":
            tg("answerCallbackQuery", callback_query_id=cq_id)
            start_login(chat_id)
        elif data == "st:r":
            text, markup = build_status(chat_id)
            tg("editMessageText", chat_id=chat_id, message_id=msg.get("message_id"),
               text=md_to_html(text), parse_mode="HTML", reply_markup=markup)
            tg("answerCallbackQuery", callback_query_id=cq_id, text="Refreshed.")
        elif data == "st:c":
            _run_out(["systemctl", "--user", "reset-failed"])
            tg("answerCallbackQuery", callback_query_id=cq_id, text="Cleaned.")
        elif data.startswith("st:s:") or data.startswith("st:l:"):
            idx = int(data[5:])
            units = STATUS_UNITS.get(chat_id, [])
            if idx >= len(units):
                tg("answerCallbackQuery", callback_query_id=cq_id, text="Stale view — refresh.")
                return
            unit = units[idx]
            if data.startswith("st:s:"):
                _run_out(["systemctl", "--user", "stop", unit])
                tg("answerCallbackQuery", callback_query_id=cq_id, text=f"Stopped {unit}")
                send_text(chat_id, f"⏹ Stopped `{unit}`.")
            else:
                out = _run_out(["journalctl", "--user", "-u", unit, "-n", "20",
                                "--no-pager", "-o", "cat"]) or "(no logs)"
                tg("answerCallbackQuery", callback_query_id=cq_id)
                send_text(chat_id, f"📄 `{unit}`:\n```\n{out.strip()[-3000:]}\n```")
        else:
            tg("answerCallbackQuery", callback_query_id=cq_id)
    except Exception:
        log.exception("callback handling failed")
        tg("answerCallbackQuery", callback_query_id=cq_id, text="Error.")


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def handle_update(upd):
    if "callback_query" in upd:
        handle_callback(upd["callback_query"])
        return
    msg = upd.get("message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    uid = (msg.get("from") or {}).get("id")
    text = msg.get("text") or msg.get("caption") or ""

    if msg["chat"].get("type") != "private":
        # In a group, Claude's replies and uploaded files would go to every
        # member. Refuse regardless of who is asking, and get out.
        log.warning("refusing non-private chat %s (%s); leaving", chat_id,
                    msg["chat"].get("type"))
        tg("sendMessage", chat_id=chat_id,
           text="This bot only works in a private chat. Leaving.")
        tg("leaveChat", chat_id=chat_id)
        return

    if not ALLOWED:
        # Bootstrap path: tell the user their id so they can allowlist it.
        send_text(
            chat_id,
            f"👋 The allowlist is empty. Your Telegram user id is `{uid}`.\n"
            "Add it to `TELEGRAM_ALLOWED_USER_IDS` in `.env` and restart the "
            "bridge. Until then I won't run anything.",
        )
        return
    if uid not in ALLOWED:
        send_text(chat_id, f"Not authorized (your id: {uid})")
        return
    # Drop stale backlog after downtime — don't replay old requests.
    if time.time() - msg.get("date", time.time()) > STALE_SECS:
        log.info("dropping stale message from chat %s", chat_id)
        return

    # A pending /reconnect eats the next non-slash message as the auth code.
    if chat_id in PENDING_AUTH and text and not text.startswith("/"):
        feed_auth_code(chat_id, text)
        return

    if text.startswith("/"):
        handle_command(chat_id, text)
        return

    notes = download_attachments(msg)
    prompt = "\n".join(filter(None, [text.strip(), *notes]))
    if not prompt:
        return
    get_runner(chat_id).submit(prompt)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def commit_offset_and_exit(offset):
    """Commit the update offset before exiting — otherwise Telegram redelivers
    /restart on respawn and we restart-loop."""
    for _ in range(3):
        r = tg("getUpdates", offset=offset, timeout=0, limit=1)
        if r.get("ok"):
            break
        time.sleep(1)
    log.info("offset committed; exiting for restart")
    os._exit(0)


def main():
    if not TOKEN:
        log.error(
            "TELEGRAM_BOT_TOKEN is not set — fill in %s",
            os.path.join(INSTANCE_DIR, ".env"),
        )
        sys.exit(1)
    os.makedirs(INBOX_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(AUDIT_LOG), exist_ok=True)
    init_db()
    tg("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS_META])
    log.info(
        "bridge up: instance=%s workspace=%s default_agent=%s models=%s allowed=%s quiet=%s",
        INSTANCE_DIR, WORK_DIR, DEFAULT_BACKEND,
        {a.name: a.model_name() for a in AGENTS.values()}, sorted(ALLOWED) or "EMPTY(bootstrap)", TG_QUIET,
    )

    offset = None
    while True:
        # Tick BEFORE polling: if Telegram is down, wake-ups must still fire
        # instead of starving behind the failure.
        watches_tick()
        heartbeats_tick()
        resp = tg("getUpdates", timeout=50, offset=offset)
        if not resp.get("ok"):
            time.sleep(3)
            continue
        for upd in resp.get("result", []):
            offset = upd["update_id"] + 1
            try:
                handle_update(upd)
            except Exception:
                log.exception("update handling failed")
        if RESTART_REQUESTED.is_set():
            commit_offset_and_exit(offset)


if __name__ == "__main__":
    main()
