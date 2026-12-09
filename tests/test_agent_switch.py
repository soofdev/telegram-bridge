"""One chat, two agents: /agent, /claude and /codex."""

import json
import sqlite3
import time
from unittest import mock

from tests import ALLOWED_USER
from tests.support import CHAT, BridgeTestCase

from agent_bridge import bot


def press(data):
    bot.handle_callback({
        "id": "cq1", "from": {"id": ALLOWED_USER}, "data": data,
        "message": {"chat": {"id": CHAT, "type": "private"}, "message_id": 1},
    })


class SwitchTests(BridgeTestCase):
    def binaries_run(self):
        """Which fake CLI each turn used: fake codex is always called with `exec`."""
        return ["codex" if argv[0] == "exec" else "claude" for argv in self.argv_log()]

    def test_a_chat_starts_on_the_default_agent(self):
        self.assertIs(bot.agent_for(CHAT), self.agent)

    def test_codex_command_switches_the_chat(self):
        bot.handle_command(CHAT, "/codex")

        self.assertIs(bot.agent_for(CHAT), self.codex)
        self.assertIn("Now talking to", self.sent())
        with open(bot.ACTIVE_FILE) as f:  # survives a restart
            self.assertEqual(json.load(f), {str(CHAT): "codex"})

    def test_turns_go_to_the_active_agent(self):
        bot.handle_command(CHAT, "/codex")
        self.run_turn("ok")

        self.assertEqual(self.binaries_run(), ["codex"])
        self.assertIn("final answer", self.sent())

    def test_each_agent_keeps_its_own_conversation(self):
        self.run_turn("ok")                      # Claude starts a session
        bot.handle_command(CHAT, "/codex")
        self.run_turn("ok")                      # Codex starts its own thread
        bot.handle_command(CHAT, "/claude")
        self.run_turn("ok")                      # back on Claude: resumes, not fresh

        self.assertEqual(self.invocations(), ["fresh", "fresh", "resume"])
        self.assertEqual(self.agent.sessions[str(CHAT)], "sid-new")
        self.assertEqual(self.codex.sessions[str(CHAT)], "thread-new")

    def test_switch_command_with_text_also_sends_it(self):
        with mock.patch.dict("os.environ", {"FAKE_MODE": "ok"}):
            bot.handle_command(CHAT, "/codex fix the build")
            self.wait_idle(bot.get_runner(CHAT))

        self.assertEqual(self.argv_log()[0][-1], "fix the build")

    def test_switching_to_the_current_agent_is_a_no_op(self):
        bot.handle_command(CHAT, "/claude")

        self.assertIn("Already talking to Claude", self.sent())

    def test_refuses_an_agent_that_is_not_installed(self):
        with mock.patch.object(self.codex, "bin", "/no/such/codex"):
            bot.handle_command(CHAT, "/codex and do something")

        self.assertIs(bot.agent_for(CHAT), self.agent)
        self.assertIn("isn't installed", self.sent())
        self.assertFalse(bot.get_runner(CHAT).busy)

    def test_agent_picker_marks_the_current_one_and_switches(self):
        bot.handle_command(CHAT, "/agent")
        buttons = [row[0] for row in self.calls[-1][1]["reply_markup"]["inline_keyboard"]]
        self.assertEqual([b["callback_data"] for b in buttons], ["ag:claude", "ag:codex"])
        self.assertTrue(buttons[0]["text"].startswith("✅ Claude"))

        press("ag:codex")
        self.assertIs(bot.agent_for(CHAT), self.codex)

    def test_model_button_only_changes_its_own_agent(self):
        with mock.patch.object(self.agent, "model", self.agent.model):
            press("m:claude:1")
            self.assertEqual(self.agent.model, self.agent.backend.models()[1][0])
            self.assertEqual(self.codex.model, "")

    def test_claude_skill_on_codex_points_back_to_claude(self):
        bot.handle_command(CHAT, "/codex")
        bot.handle_command(CHAT, "/simplify")

        self.assertIn("Claude skill", self.sent())
        self.assertFalse(bot.get_runner(CHAT).busy)

    def test_sessions_picker_cannot_cross_agents(self):
        # A /sessions list made on Claude, pressed after switching to Codex,
        # must still switch Claude's session — never hand its id to Codex.
        bot.SESS_PICK[CHAT] = ("claude", ["sid-old"])
        bot.handle_command(CHAT, "/codex")
        with mock.patch.object(self.agent.backend, "session_label", return_value="label"):
            press("sess:0")

        self.assertEqual(self.agent.sessions[str(CHAT)], "sid-old")
        self.assertNotIn(str(CHAT), self.codex.sessions)


class WakeRoutingTests(BridgeTestCase):
    def test_watch_wakes_the_agent_that_set_it(self):
        # Set by Codex; the chat has since gone back to Claude.
        bot.add_watch(CHAT, "at", "", "the build", fire_at=time.time() - 1, agent="codex")
        with mock.patch.dict("os.environ", {"FAKE_MODE": "ok"}):
            bot.watches_tick()
            self.wait_idle(bot.get_runner(CHAT))

        self.assertEqual(self.argv_log()[0][0], "exec")           # Codex ran it
        self.assertIn("Codex:", self.sent())                      # and the reply says so
        self.assertIs(bot.agent_for(CHAT), self.agent)            # chat stays on Claude

    def test_watch_without_an_owner_uses_the_active_agent(self):
        bot.add_watch(CHAT, "at", "", "old-style watch", fire_at=time.time() - 1)
        with mock.patch.dict("os.environ", {"FAKE_MODE": "ok"}):
            bot.watches_tick()
            self.wait_idle(bot.get_runner(CHAT))

        self.assertIn("hello", self.sent())      # fake claude's reply
        self.assertNotIn("Claude:", self.sent())

    def test_each_turn_tells_va_watch_which_agent_it_is(self):
        self.run_turn("ok")
        bot.handle_command(CHAT, "/codex")
        self.run_turn("ok")

        with open(self.scratch + "/va_agent") as f:
            self.assertEqual(f.read().split(), ["claude", "codex"])

    def test_old_database_gains_the_agent_column(self):
        path = self.scratch + "/old.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE watches(id INTEGER PRIMARY KEY, chat_id INTEGER, kind TEXT,"
                     " target TEXT, note TEXT, created_at REAL, fire_at REAL, expires_at REAL,"
                     " status TEXT, fired_at REAL)")
        conn.commit()
        conn.close()
        with mock.patch.object(bot, "DB_PATH", path):
            bot.init_db()
            bot.init_db()   # idempotent
            with bot.db() as conn:
                columns = [r[1] for r in conn.execute("PRAGMA table_info(watches)")]
        self.assertIn("agent", columns)
