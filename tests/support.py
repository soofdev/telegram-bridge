"""Shared fixture: an isolated bridge with Telegram stubbed out and the agent
CLI replaced by tests/fake_claude.py (or tests/fake_codex.py)."""

import json
import logging
import os
import signal
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests import ALLOWED_USER, HOME, INSTANCE, ROOT

from agent_bridge import backends, bot

CHAT = ALLOWED_USER  # a private chat's id is the user's id



def _launcher(name, script):
    """The agent binary has to be one executable path, so wrap the fake."""
    path = os.path.join(ROOT, name)
    with open(path, "w") as f:
        f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (
            sys.executable, os.path.join(os.path.dirname(__file__), script)))
    os.chmod(path, 0o700)
    return path


FAKE_BIN = _launcher("claude", "fake_claude.py")
FAKE_CODEX_BIN = _launcher("codex", "fake_codex.py")


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class _ErrorCollector(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _has_table(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def file_mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def private_message(text, user=ALLOWED_USER, chat_type="private", chat_id=None):
    return {"message": {
        "chat": {"id": user if chat_id is None else chat_id, "type": chat_type},
        "from": {"id": user}, "date": time.time(), "text": text,
    }}


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        # The whole point of tests/__init__.py — refuse to run against real state.
        self.assertEqual(bot.INSTANCE_DIR, INSTANCE)
        self.assertEqual(os.path.expanduser("~"), HOME)

        # The daemon swallows most exceptions and logs them; a test that
        # triggers one should fail rather than pass with a traceback.
        errors = _ErrorCollector()
        bot.log.addHandler(errors)
        self.addCleanup(lambda: self.assertEqual(
            [r.getMessage() for r in errors.records], [], "the bridge logged errors"))
        self.addCleanup(bot.log.removeHandler, errors)

        self.calls = []  # every Telegram API call the bridge makes

        def fake_tg(method, **params):
            self.calls.append((method, params))
            return {"ok": True}

        self.scratch = tempfile.mkdtemp(dir=ROOT)
        self.agent = bot.AGENTS["claude"]   # the agent CHAT starts on
        self.codex = bot.AGENTS["codex"]
        for patcher in (
            mock.patch.object(bot, "tg", fake_tg),
            mock.patch.object(self.agent, "bin", FAKE_BIN),
            mock.patch.object(self.codex, "bin", FAKE_CODEX_BIN),
            mock.patch.object(self.codex, "model", ""),
            mock.patch.dict(os.environ, {"FAKE_DIR": self.scratch}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        for agent in bot.AGENTS.values():
            agent.sessions.clear()
            agent.history.clear()
        bot.ACTIVE.clear()
        bot.RUNNERS.clear()
        with bot.db() as conn:
            conn.execute("DELETE FROM watches") if _has_table(conn, "watches") else None
        os.makedirs(bot.INBOX_DIR, exist_ok=True)
        bot.init_db()
        if os.path.exists(bot.AUDIT_LOG):
            os.remove(bot.AUDIT_LOG)
        self.addCleanup(self._reap)

    def _reap(self):
        """Leave no turn or child process behind, even when a test fails."""
        for runner in list(bot.RUNNERS.values()):
            runner.stop()
        path = os.path.join(self.scratch, "childpid")
        if os.path.exists(path):
            try:
                os.kill(int(read(path)), signal.SIGKILL)
            except (ValueError, ProcessLookupError):
                pass

    # -- driving a turn ------------------------------------------------------

    def start_turn(self, mode, prompt="go", session=None):
        os.environ["FAKE_MODE"] = mode
        if session:
            bot.agent_for(CHAT).sessions[str(CHAT)] = session
        runner = bot.get_runner(CHAT)
        runner.submit(prompt)
        return runner

    def run_turn(self, mode, prompt="go", session=None):
        runner = self.start_turn(mode, prompt, session)
        self.wait_idle(runner)
        return runner

    def wait_idle(self, runner, secs=30):
        deadline = time.time() + secs
        while runner.busy and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(runner.busy, "turn did not finish")

    # -- observing it --------------------------------------------------------

    def sent(self):
        """All message text the bridge sent, joined."""
        return "\n".join(str(p.get("text", "")) for m, p in self.calls if m == "sendMessage")

    def methods(self):
        return [m for m, _ in self.calls]

    def invocations(self):
        return read(os.path.join(self.scratch, "calls")).split()

    def child_pid(self, secs=10):
        path = os.path.join(self.scratch, "childpid")
        deadline = time.time() + secs
        while time.time() < deadline:
            if os.path.exists(path):
                text = read(path)
                if text:
                    return int(text)
            time.sleep(0.05)
        self.fail("fake claude never spawned its child")

    def assertDies(self, pid, secs=5):
        deadline = time.time() + secs
        while bot._pid_alive(pid) and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(bot._pid_alive(pid), f"pid {pid} is still running")

    def argv_log(self):
        """The command line of every fake-agent invocation, in order."""
        return [json.loads(line) for line in read(os.path.join(self.scratch, "argv")).splitlines()]

    def audit_records(self):
        return [json.loads(line) for line in read(bot.AUDIT_LOG).splitlines()]


class CodexTestCase(BridgeTestCase):
    """The same bridge, with CHAT switched to the Codex agent."""

    def setUp(self):
        super().setUp()
        bot.ACTIVE[str(CHAT)] = "codex"
        self.agent = self.codex
