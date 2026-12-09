"""Turn lifecycle: /stop, the timeout, crash handling, and the audit log."""

from unittest import mock

from tests.support import CHAT, BridgeTestCase, file_mode

from agent_bridge import bot


class StopTests(BridgeTestCase):
    def test_stop_kills_everything_the_turn_spawned(self):
        runner = self.start_turn("hang")
        child = self.child_pid()
        self.assertTrue(bot._pid_alive(child))

        self.assertTrue(runner.stop())
        self.wait_idle(runner)

        self.assertDies(child)

    def test_kill_tolerates_a_group_that_is_already_gone(self):
        # macOS answers EPERM (not ESRCH) for a group of unreaped zombies.
        proc = mock.Mock(pid=12345)
        proc.poll.return_value = None
        for gone in (ProcessLookupError, PermissionError):
            with mock.patch.object(bot.os, "killpg", side_effect=gone):
                bot._kill_turn(proc)  # must neither raise nor log an error

    def test_stop_with_nothing_running(self):
        self.assertFalse(bot.get_runner(CHAT).stop())

    def test_finished_turn_leaves_its_detached_job_running(self):
        # The wake system depends on this: only an ABORTED turn takes its
        # process group down.
        self.run_turn("ok_detached")

        self.assertIn("done", self.sent())
        self.assertTrue(bot._pid_alive(self.child_pid()))


class TimeoutTests(BridgeTestCase):
    def test_timeout_is_on_by_default(self):
        self.assertEqual(bot.TIMEOUT_MIN, 120)

    def test_timed_out_turn_is_aborted_with_its_children(self):
        with mock.patch.object(bot, "TIMEOUT_MIN", 0.02):  # ~1.2s
            runner = self.start_turn("hang")
            child = self.child_pid()
            self.wait_idle(runner)

        self.assertIn("Timed out", self.sent())
        self.assertDies(child)


class CrashTests(BridgeTestCase):
    def test_crash_after_tools_ran_is_not_rerun(self):
        self.run_turn("crash_acted", session="sid-old")

        self.assertEqual(self.invocations(), ["resume"])
        self.assertIn("did NOT re-run", self.sent())

    def test_crash_after_tools_ran_keeps_the_session(self):
        # So the user can ask what state things were left in.
        self.run_turn("crash_acted")

        self.assertEqual(self.agent.sessions[str(CHAT)], "sid-new")

    def test_stale_session_is_retried_fresh_when_nothing_ran(self):
        self.run_turn("crash_stale", session="sid-gone")

        self.assertEqual(self.invocations(), ["resume", "fresh"])
        self.assertIn("fresh ok", self.sent())
        self.assertEqual(self.agent.sessions[str(CHAT)], "sid-new")
        self.assertIn("sid-gone", self.agent.history[str(CHAT)])

    def test_crash_with_no_session_and_nothing_run_is_reported(self):
        self.run_turn("crash_early")

        self.assertEqual(self.invocations(), ["fresh"])
        self.assertIn("without a result", self.sent())


class AuditLogTests(BridgeTestCase):
    def test_prompt_and_outcome_are_recorded(self):
        self.run_turn("ok", prompt="what time is it")

        start, end = self.audit_records()
        self.assertEqual((start["event"], start["source"], start["prompt"]),
                         ("turn_start", "user", "what time is it"))
        self.assertEqual(start["chat_id"], CHAT)
        self.assertEqual((end["event"], end["outcome"], end["session"]),
                         ("turn_end", "ok", "sid-new"))

    def test_audit_log_is_owner_only(self):
        self.run_turn("ok")

        self.assertEqual(file_mode(bot.AUDIT_LOG), 0o600)

    def test_wakes_and_heartbeats_are_labelled(self):
        self.run_turn("ok", prompt="[automated wake — not a message] a watch fired")
        self.run_turn("ok", prompt="[heartbeat] status?")

        sources = [r["source"] for r in self.audit_records() if r["event"] == "turn_start"]
        self.assertEqual(sources, ["wake", "heartbeat"])

    def test_failed_outcomes_are_recorded(self):
        self.run_turn("crash_acted")
        runner = self.start_turn("hang")
        self.child_pid()
        runner.stop()
        self.wait_idle(runner)

        outcomes = [r["outcome"] for r in self.audit_records() if r["event"] == "turn_end"]
        self.assertEqual(outcomes, ["crashed", "stopped"])
