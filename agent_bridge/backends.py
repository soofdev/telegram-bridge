"""Agent backends — the only place that knows a specific coding-agent CLI.

The bridge runs one CLI process per turn. A backend supplies the command line
for that process, turns the CLI's JSON event stream into the few events the
bridge cares about, and knows where the CLI keeps its session transcripts.

Normalized events, as returned by a parser's feed():
  ("session", id)        the session/thread id for this conversation
  ("text", s)            assistant text (streamed out when TG_QUIET=0)
  ("tool", name, input)  a tool call — the turn may have changed something
  ("done",)              the terminal event arrived; stop reading
"""

import glob
import json
import logging
import os
import re
from collections import namedtuple
from datetime import datetime

log = logging.getLogger("bridge")

# What a finished turn produced. `cost` is USD or None.
Result = namedtuple("Result", "text is_error session_id cost")

WAKE_HELP = """\
   va-watch pid <pid> "<what it is>"        -> wakes you when the pid exits
   va-watch file <path> "<what it is>"      -> wakes you when the file appears
   va-watch in <minutes> "<what to check>"  -> wakes you after a delay"""


def _tail_lines(path, max_bytes=512 * 1024):
    """Last max_bytes of a file, decoded, split into whole lines."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
            f.readline()  # drop the partial line
        return f.read().decode("utf-8", errors="replace").splitlines()


def _label(path, user_message):
    """'Aug 06 07:15 · last thing you said' for a session transcript.

    `user_message(obj)` returns (text, iso_timestamp) for a line that is a
    user message, else None. Reads only the last 512KB: tool-result turns can
    bury the last real user message hundreds of KB deep.
    """
    stamp, snippet = None, ""
    try:
        for line in reversed(_tail_lines(path)):
            try:
                found = user_message(json.loads(line))
            except Exception:
                continue
            if not found:
                continue
            text, ts = found
            text = (text or "").strip()
            # Skip what the bridge or the CLI injected rather than the user typed.
            if not text or text.startswith(("[automated wake", "[heartbeat]", "<", "# AGENTS.md")):
                continue
            snippet = text
            if ts:
                try:
                    stamp = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
                except Exception:
                    stamp = None
            break
    except Exception:
        log.exception("failed to label session file %s", path)
    if stamp is None:
        stamp = datetime.fromtimestamp(os.path.getmtime(path))
    snippet = re.sub(r"\s+", " ", snippet)[:40] or "(no user message)"
    return f"{stamp.strftime('%b %d %H:%M')} · {snippet}"


def _text_blocks(content, block_type):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("type") == block_type
        )
    return ""


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------


class _ClaudeParser:
    def __init__(self):
        self._result = None

    def feed(self, ev):
        out = []
        if ev.get("session_id"):
            out.append(("session", ev["session_id"]))
        etype = ev.get("type")
        if etype == "stream_event":
            inner = ev.get("event") or {}
            delta = inner.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                out.append(("text", delta["text"]))
            cb = inner.get("content_block") or {}
            if inner.get("type") == "content_block_start" and cb.get("type") == "tool_use":
                out.append(("tool", cb.get("name", "?"), cb.get("input")))
        elif etype == "assistant":
            for block in ((ev.get("message") or {}).get("content") or []):
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    out.append(("tool", block.get("name", "?"), block.get("input")))
        elif etype == "result":
            text = ev.get("result")
            if not isinstance(text, str):
                text = json.dumps(text) if text is not None else ""
            self._result = Result(text, bool(ev.get("is_error")), ev.get("session_id"),
                                  ev.get("total_cost_usd"))
            out.append(("done",))
        return out

    def result(self):
        return self._result


class ClaudeBackend:
    name = "claude"
    label = "Claude"
    product = "Claude Code"
    oneshot = "claude -p"
    bin_env, bin_default = "CLAUDE_BIN", "claude"
    model_env, model_default = "CLAUDE_MODEL", "claude-opus-5"
    state_suffix = ""            # keeps the original state file names
    supports_login = True        # /reconnect and /disconnect drive `claude /login`
    retry_fresh_on_error = True  # an errored --resume is retried in a new session
    login_hint = ""
    # Telegram commands can't contain hyphens; map to the real skill names.
    skills = {
        "code_review": "code-review",
        "security_review": "security-review",
        "simplify": "simplify",
        "verify": "verify",
        "run": "run",
        "review": "review",
        "schedule": "schedule",
        "loop": "loop",
    }
    detach_help = (
        "For any work >30s: launch it detached (`nohup ... > /path/log 2>&1 &`),\n"
        "capture the real worker pid ($!), then register a watch so the bridge wakes\n"
        "you when it's done:\n" + WAKE_HELP
    )

    def models(self):
        return [
            ("claude-opus-5-5", "Opus 5.5 — most capable"),
            ("claude-fable-5-1", "Fable 5.1"),
            ("claude-sonnet-5-5", "Sonnet 5.5 — fast & strong"),
            ("claude-haiku-5-5", "Haiku 5.5 — fastest & cheapest"),
            ("claude-opus-5", "Opus 5 — previous generation"),
        ]

    def command(self, binary, prompt, model, session_id, system_prompt):
        args = [
            binary, "-p", prompt,
            "--model", model,
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--dangerously-skip-permissions",
            "--append-system-prompt", system_prompt,
        ]
        if session_id:
            args += ["--resume", session_id]
        return args

    def parser(self):
        return _ClaudeParser()

    # -- transcripts: ~/.claude/projects/**/<sid>.jsonl ----------------------

    def find_session_file(self, sid):
        """The cwd-escaping rule for project dirs is non-trivial — search instead."""
        root = os.path.expanduser("~/.claude/projects")
        if not os.path.isdir(root) or not sid:
            return None
        for d in os.listdir(root):
            path = os.path.join(root, d, f"{sid}.jsonl")
            if os.path.isfile(path):
                return path
        return None

    def session_label(self, sid):
        """Label for the /sessions picker — or None if the transcript is gone."""
        path = self.find_session_file(sid)
        if not path:
            return None

        def user_message(obj):
            if obj.get("type") != "user":
                return None
            content = (obj.get("message") or {}).get("content")
            return _text_blocks(content, "text"), obj.get("timestamp")

        return _label(path, user_message)

    def session_usage(self, sid, model):
        """Context-window usage for /context, or None if there is no data."""
        path = self.find_session_file(sid)
        if not path:
            return None
        usage, count = None, 0
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("type") in ("user", "assistant"):
                    count += 1
                u = (obj.get("message") or {}).get("usage")
                if u:
                    usage = u
        if not usage:
            return None
        parts = [
            ("input", usage.get("input_tokens", 0)),
            ("cache write", usage.get("cache_creation_input_tokens", 0)),
            ("cache read", usage.get("cache_read_input_tokens", 0)),
        ]
        return {
            "used": sum(n for _, n in parts),
            "window": 1_000_000 if "[1m]" in model else 200_000,
            "parts": parts,
            "messages": count,
        }


# ---------------------------------------------------------------------------
# OpenAI Codex
# ---------------------------------------------------------------------------

# Item types that are narration or bookkeeping. Anything else an item stream
# carries (commands, file changes, MCP calls, web searches, types added later)
# is treated as a tool call, so an unknown action can never be re-run blindly.
_CODEX_PASSIVE_ITEMS = {"agent_message", "reasoning", "error", "todo_list", "plan_update"}


def _codex_error(message):
    """Codex wraps API errors as a JSON string; dig the human message out."""
    try:
        inner = json.loads(message)
        return inner["error"]["message"]
    except Exception:
        return message or ""


class _CodexParser:
    def __init__(self):
        self._sid = None
        self._last_text = ""
        self._error = None
        self._result = None
        self._seen_items = set()

    def feed(self, ev):
        out = []
        etype = ev.get("type")
        if etype == "thread.started":
            self._sid = ev.get("thread_id")
            if self._sid:
                out.append(("session", self._sid))
        elif etype in ("item.started", "item.completed"):
            item = ev.get("item") or {}
            kind = item.get("type")
            if kind == "agent_message":
                if etype == "item.completed" and item.get("text"):
                    # Codex sends whole messages, several per turn; the last
                    # one before turn.completed is the reply.
                    self._last_text = item["text"]
                    out.append(("text", item["text"].rstrip() + "\n\n"))
            elif kind not in _CODEX_PASSIVE_ITEMS and item.get("id") not in self._seen_items:
                self._seen_items.add(item.get("id"))
                if kind == "command_execution":
                    out.append(("tool", "Bash", {"command": item.get("command", "")}))
                elif kind == "file_change":
                    changes = item.get("changes") or [{}]
                    out.append(("tool", "Edit", {"file_path": changes[0].get("path", "")}))
                else:
                    out.append(("tool", kind or "?", {}))
        elif etype == "turn.completed":
            self._result = Result(self._last_text, False, self._sid, None)
            out.append(("done",))
        elif etype == "turn.failed":
            message = _codex_error((ev.get("error") or {}).get("message")) or self._error
            self._result = Result(message or "", True, self._sid, None)
            out.append(("done",))
        elif etype == "error":
            # Not terminal by itself — Codex also reports retries this way.
            self._error = _codex_error(ev.get("message"))
        return out

    def result(self):
        if self._result is None and self._error:
            return Result(self._error, True, self._sid, None)
        return self._result


class CodexBackend:
    name = "codex"
    label = "Codex"
    product = "OpenAI Codex"
    oneshot = "codex exec"
    bin_env, bin_default = "CODEX_BIN", "codex"
    model_env, model_default = "CODEX_MODEL", ""   # "" = whatever Codex is configured for
    state_suffix = ".codex"      # sessions/model kept apart from a Claude instance's
    supports_login = False
    retry_fresh_on_error = False  # a failed turn is not a broken session
    login_hint = "Log in on the host with `codex login` (or set `CODEX_API_KEY` in `.env`)."
    skills = {}
    detach_help = (
        "For any work >30s: start it with `va-watch run`, which detaches the job,\n"
        "logs its output and registers the wake-up in one step. Do NOT use a plain\n"
        "`nohup ... &` — that job is killed the moment your turn ends.\n"
        '   va-watch run "<what it is>" -- <command ...>  -> starts it detached, prints\n'
        "                                                  its pid and log file, wakes\n"
        "                                                  you when it exits\n"
        "Other wake-ups:\n" + WAKE_HELP
    )

    def _home(self):
        return os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")

    def models(self):
        """The models Codex itself offers, from its local cache."""
        models = [("", "Codex default")]
        try:
            with open(os.path.join(self._home(), "models_cache.json"), encoding="utf-8") as f:
                data = json.load(f)
            for m in data.get("models", []) if isinstance(data, dict) else data:
                if m.get("visibility") == "list" and m.get("slug"):
                    models.append((m["slug"], m.get("display_name") or m["slug"]))
        except FileNotFoundError:
            pass
        except Exception:
            log.exception("could not read the Codex model list")
        return models

    def command(self, binary, prompt, model, session_id, system_prompt):
        args = [binary, "exec"]
        if session_id:
            args.append("resume")
        args += [
            "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            # No system-prompt flag; a JSON string is a valid TOML string.
            "-c", "developer_instructions=" + json.dumps(system_prompt),
        ]
        if model:
            args += ["-m", model]
        # `--` so a message that starts with a dash is never read as a flag.
        args.append("--")
        if session_id:
            args.append(session_id)
        args.append(prompt)
        return args

    def parser(self):
        return _CodexParser()

    # -- transcripts: $CODEX_HOME/sessions/YYYY/MM/DD/rollout-<ts>-<sid>.jsonl --

    def find_session_file(self, sid):
        if not sid:
            return None
        hits = glob.glob(os.path.join(
            glob.escape(self._home()), "sessions", "*", "*", "*",
            f"rollout-*-{glob.escape(sid)}.jsonl"))
        return hits[0] if hits else None

    def session_label(self, sid):
        path = self.find_session_file(sid)
        if not path:
            return None

        def user_message(obj):
            payload = obj.get("payload") or {}
            if obj.get("type") != "response_item" or payload.get("type") != "message" \
                    or payload.get("role") != "user":
                return None
            return _text_blocks(payload.get("content"), "input_text"), obj.get("timestamp")

        return _label(path, user_message)

    def session_usage(self, sid, model):
        path = self.find_session_file(sid)
        if not path:
            return None
        info, count = None, 0
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                payload = obj.get("payload") or {}
                if payload.get("type") == "message" and payload.get("role") in ("user", "assistant"):
                    count += 1
                elif payload.get("type") == "token_count" and payload.get("info"):
                    info = payload["info"]
        last = (info or {}).get("last_token_usage")
        if not last or not info.get("model_context_window"):
            return None
        cached = last.get("cached_input_tokens", 0)
        return {
            "used": last.get("input_tokens", 0),   # already includes the cached part
            "window": info["model_context_window"],
            "parts": [("fresh input", last.get("input_tokens", 0) - cached), ("cached", cached)],
            "messages": count,
        }


BACKENDS = {b.name: b for b in (ClaudeBackend(), CodexBackend())}


def get(name):
    """Backend for an AGENT_BACKEND value; raises ValueError on an unknown one."""
    key = (name or "claude").strip().lower()
    if key not in BACKENDS:
        raise ValueError(
            f"AGENT_BACKEND={name!r} is not supported — use one of: {', '.join(sorted(BACKENDS))}")
    return BACKENDS[key]
