"""Turns on the Codex backend, against tests/fake_codex.py."""

from tests.support import CHAT, CodexTestCase

from agent_bridge import bot


class CodexTurnTests(CodexTestCase):
    def test_reply_is_delivered_and_the_thread_remembered(self):
        self.run_turn("ok")

        self.assertIn("final answer", self.sent())
        self.assertNotIn("I'll check.", self.sent())  # quiet mode: final message only
        self.assertEqual(self.agent.sessions[str(CHAT)], "thread-new")

    def test_next_turn_resumes_that_thread(self):
        self.run_turn("ok", prompt="first")
        self.run_turn("ok", prompt="second")

        fresh, resumed = self.argv_log()
        self.assertEqual(fresh[:1] + fresh[-1:], ["exec", "first"])
        self.assertEqual(resumed[:2] + resumed[-3:], ["exec", "resume", "--", "thread-new", "second"])

    def test_stale_thread_is_retried_fresh(self):
        self.run_turn("crash_stale", session="thread-gone")

        self.assertEqual(self.invocations(), ["resume", "fresh"])
        self.assertIn("final answer", self.sent())
        self.assertIn("thread-gone", self.agent.history[str(CHAT)])

    def test_failed_turn_is_reported_not_retried(self):
        # Unlike Claude, a Codex error is not a broken session: keep it.
        self.run_turn("failed", session="thread-old")

        self.assertEqual(self.invocations(), ["resume"])
        self.assertIn("model is not supported", self.sent())
        self.assertEqual(self.agent.sessions[str(CHAT)], "thread-new")

    def test_crash_after_a_command_is_not_rerun(self):
        self.run_turn("crash_acted", session="thread-old")

        self.assertEqual(self.invocations(), ["resume"])
        self.assertIn("Codex exited", self.sent())
        self.assertIn("did NOT re-run", self.sent())

    def test_auth_failure_points_at_codex_login(self):
        self.run_turn("auth")

        self.assertIn("codex login", self.sent())
        self.assertEqual(self.invocations(), ["fresh"])  # no Claude-style refresh-and-retry
        self.assertFalse(any(p.get("reply_markup") for _, p in self.calls))

    def test_audit_log_names_the_backend(self):
        self.run_turn("ok")

        self.assertEqual(self.audit_records()[0]["backend"], "codex")


class CodexCommandTests(CodexTestCase):
    def test_reconnect_is_declined_with_a_hint(self):
        for cmd in ("/reconnect", "/disconnect"):
            self.calls.clear()
            bot.handle_command(CHAT, cmd)
            self.assertIn("codex login", self.sent())

    def test_model_picker_lists_codex_models(self):
        bot.cmd_model(CHAT)

        buttons = self.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(buttons[0][0]["text"], "✅ Codex default")
        self.assertEqual(buttons[0][0]["callback_data"], "m:codex:0")
