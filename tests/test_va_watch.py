"""The va-watch CLI the agent uses to schedule its own wake-ups."""

import contextlib
import io
import os
import re
import signal
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from tests import ROOT

from agent_bridge import va_watch


class VaWatchTests(unittest.TestCase):
    def setUp(self):
        self.instance = tempfile.mkdtemp(dir=ROOT)
        patcher = mock.patch.dict(os.environ, {"VA_INSTANCE_DIR": self.instance, "VA_CHAT_ID": "42"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = va_watch.main(list(argv))
        return code, out.getvalue()

    def watches(self):
        conn = sqlite3.connect(os.path.join(self.instance, "watches.db"))
        try:
            return conn.execute("SELECT chat_id, kind, target, note, status FROM watches").fetchall()
        finally:
            conn.close()

    def started_pid(self, output):
        pid = int(re.search(r"started pid (\d+)", output).group(1))
        self.addCleanup(self._kill, pid)
        return pid

    @staticmethod
    def _kill(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_timer_watch(self):
        code, _ = self.run_cli("in", "15", "check the deploy")

        self.assertEqual(code, 0)
        self.assertEqual(self.watches(), [(42, "at", "", "check the deploy", "pending")])

    def test_watch_records_the_agent_that_set_it(self):
        with mock.patch.dict(os.environ, {"VA_AGENT": "codex"}):
            self.run_cli("in", "15", "check the deploy")

        conn = sqlite3.connect(os.path.join(self.instance, "watches.db"))
        try:
            self.assertEqual(conn.execute("SELECT agent FROM watches").fetchall(), [("codex",)])
        finally:
            conn.close()

    def test_refuses_without_a_destination_chat(self):
        del os.environ["VA_CHAT_ID"]
        with self.assertRaises(SystemExit):
            self.run_cli("in", "15", "check the deploy")

    def test_refuses_a_pid_that_is_already_dead(self):
        with self.assertRaises(SystemExit):
            self.run_cli("pid", "999999", "gone")
        self.assertEqual(self.watches(), [])

    def test_run_starts_the_job_and_watches_its_pid(self):
        code, out = self.run_cli("run", "the build", "--", "sleep", "30")
        pid = self.started_pid(out)

        self.assertEqual(code, 0)
        self.assertEqual(self.watches(), [(42, "pid", str(pid), "the build", "pending")])

    def test_run_puts_the_job_in_its_own_session(self):
        # That is what lets it outlive an agent that kills its process group.
        _, out = self.run_cli("run", "the build", "--", "sleep", "30")

        self.assertNotEqual(os.getsid(self.started_pid(out)), os.getsid(0))

    def test_run_logs_output_and_accepts_a_shell_line(self):
        _, out = self.run_cli("run", "greeting", "echo hello && echo oops >&2")
        log_path = re.search(r"output goes to (\S+)", out).group(1)
        self.started_pid(out)

        deadline = time.time() + 5
        while time.time() < deadline and os.path.getsize(log_path) < 11:
            time.sleep(0.05)
        with open(log_path) as f:
            self.assertEqual(f.read(), "hello\noops\n")
        self.assertTrue(log_path.startswith(os.path.join(self.instance, "log", "jobs")))

    def test_run_needs_a_command(self):
        for argv in (["run", "note only"], ["run", "note", "--"]):
            with self.assertRaises(SystemExit):
                self.run_cli(*argv)

    def test_run_reports_a_command_that_cannot_start(self):
        with self.assertRaises(SystemExit):
            self.run_cli("run", "typo", "--", "/no/such/binary", "x")
        self.assertEqual(self.watches(), [])
        self.assertEqual(os.listdir(os.path.join(self.instance, "log", "jobs")), [])
