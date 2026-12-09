"""The CLI adapters: command lines, event parsing, transcript readers."""

import json
import os
import tempfile
import unittest
from unittest import mock

from tests import ROOT

from agent_bridge import backends

CLAUDE = backends.get("claude")
CODEX = backends.get("codex")


def feed_all(parser, events):
    return [out for ev in events for out in parser.feed(ev)]


class SelectionTests(unittest.TestCase):
    def test_claude_is_the_default(self):
        self.assertIs(backends.get(None), CLAUDE)
        self.assertIs(backends.get(""), CLAUDE)

    def test_name_is_case_insensitive(self):
        self.assertIs(backends.get(" Codex "), CODEX)

    def test_unknown_backend_is_an_error(self):
        with self.assertRaises(ValueError):
            backends.get("gemini")


class ClaudeCommandTests(unittest.TestCase):
    def test_fresh_turn(self):
        self.assertEqual(CLAUDE.command("claude", "hi", "claude-opus-5", None, "SYS"), [
            "claude", "-p", "hi", "--model", "claude-opus-5",
            "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--dangerously-skip-permissions", "--append-system-prompt", "SYS",
        ])

    def test_resumed_turn(self):
        args = CLAUDE.command("claude", "hi", "m", "sid-1", "SYS")
        self.assertEqual(args[-2:], ["--resume", "sid-1"])


class CodexCommandTests(unittest.TestCase):
    def test_fresh_turn(self):
        self.assertEqual(CODEX.command("codex", "hi", "", None, "SYS"), [
            "codex", "exec", "--json", "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check", "-c", 'developer_instructions="SYS"', "--", "hi",
        ])

    def test_resume_puts_session_id_before_the_prompt(self):
        args = CODEX.command("codex", "hi", "", "thread-1", "SYS")
        self.assertEqual(args[:3], ["codex", "exec", "resume"])
        self.assertEqual(args[-3:], ["--", "thread-1", "hi"])

    def test_model_is_only_passed_when_chosen(self):
        self.assertNotIn("-m", CODEX.command("codex", "hi", "", None, "SYS"))
        args = CODEX.command("codex", "hi", "gpt-x", None, "SYS")
        self.assertEqual(args[args.index("-m") + 1], "gpt-x")

    def test_dash_leading_prompt_cannot_become_a_flag(self):
        args = CODEX.command("codex", "--help", "", None, "SYS")
        self.assertLess(args.index("--"), args.index("--help"))

    def test_system_prompt_survives_quotes_and_newlines(self):
        tricky = 'line one\nsay "hi" — ok'
        args = CODEX.command("codex", "hi", "", None, tricky)
        key, _, value = args[args.index("-c") + 1].partition("=")
        self.assertEqual(key, "developer_instructions")
        self.assertEqual(json.loads(value), tricky)


class ClaudeParserTests(unittest.TestCase):
    def test_tool_use_then_result(self):
        parser = CLAUDE.parser()
        out = feed_all(parser, [
            {"type": "system", "subtype": "init", "session_id": "s1"},
            {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "Hel"}}},
            {"type": "assistant", "session_id": "s1", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}},
            {"type": "result", "session_id": "s1", "result": "done", "is_error": False,
             "total_cost_usd": 0.01},
        ])
        self.assertIn(("session", "s1"), out)
        self.assertIn(("text", "Hel"), out)
        self.assertIn(("tool", "Bash", {"command": "ls"}), out)
        self.assertEqual(out[-1], ("done",))
        self.assertEqual(parser.result(), backends.Result("done", False, "s1", 0.01))

    def test_no_result_event_means_no_result(self):
        parser = CLAUDE.parser()
        parser.feed({"type": "system", "subtype": "init", "session_id": "s1"})
        self.assertIsNone(parser.result())


# Shapes captured from Codex CLI 0.162.
def _item(kind, item_id="item_1", event="item.completed", **fields):
    return {"type": event, "item": dict({"id": item_id, "type": kind}, **fields)}


class CodexParserTests(unittest.TestCase):
    def test_the_last_agent_message_is_the_reply(self):
        parser = CODEX.parser()
        out = feed_all(parser, [
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "turn.started"},
            _item("agent_message", "item_0", text="I'll run it.\n"),
            _item("command_execution", event="item.started", command="echo hi"),
            _item("command_execution", command="echo hi", exit_code=0),
            _item("agent_message", "item_2", text="It printed hi."),
            {"type": "turn.completed", "usage": {}},
        ])
        self.assertEqual(out[0], ("session", "t1"))
        self.assertEqual(out[-1], ("done",))
        self.assertEqual(parser.result(), backends.Result("It printed hi.", False, "t1", None))

    def test_a_command_is_one_tool_call_not_two(self):
        out = feed_all(CODEX.parser(), [
            _item("command_execution", event="item.started", command="echo hi"),
            _item("command_execution", command="echo hi", exit_code=0),
        ])
        self.assertEqual(out, [("tool", "Bash", {"command": "echo hi"})])

    def test_file_change_is_reported_as_an_edit(self):
        out = feed_all(CODEX.parser(), [_item("file_change", changes=[{"path": "a.py", "kind": "update"}])])
        self.assertEqual(out, [("tool", "Edit", {"file_path": "a.py"})])

    def test_unknown_item_types_count_as_tool_calls(self):
        # Erring this way means an unrecognised action can never be re-run blindly.
        out = feed_all(CODEX.parser(), [_item("some_future_action")])
        self.assertEqual(out, [("tool", "some_future_action", {})])

    def test_reasoning_and_warnings_are_not_tool_calls(self):
        out = feed_all(CODEX.parser(), [
            _item("reasoning", text="thinking"),
            _item("error", message="This session was recorded with model X"),
        ])
        self.assertEqual(out, [])

    def test_failed_turn_unwraps_the_api_message(self):
        wrapped = json.dumps({"type": "error", "status": 400,
                              "error": {"message": "The 'x' model is not supported."}})
        parser = CODEX.parser()
        out = feed_all(parser, [
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "error", "message": wrapped},
            {"type": "turn.failed", "error": {"message": wrapped}},
        ])
        self.assertEqual(out[-1], ("done",))
        self.assertEqual(parser.result(),
                         backends.Result("The 'x' model is not supported.", True, "t1", None))

    def test_error_event_alone_does_not_end_the_turn(self):
        # Codex reports stream retries as `error` events and then carries on.
        parser = CODEX.parser()
        out = feed_all(parser, [{"type": "error", "message": "Reconnecting... 1/5"}])
        self.assertEqual(out, [])

    def test_error_followed_by_death_is_reported_as_the_error(self):
        parser = CODEX.parser()
        parser.feed({"type": "error", "message": "stream disconnected"})
        self.assertEqual(parser.result().text, "stream disconnected")
        self.assertTrue(parser.result().is_error)

    def test_nothing_at_all_means_no_result(self):
        self.assertIsNone(CODEX.parser().result())


class CodexTranscriptTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(dir=ROOT)
        patcher = mock.patch.dict(os.environ, {"CODEX_HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_rollout(self, sid, lines):
        day = os.path.join(self.home, "sessions", "2026", "10", "09")
        os.makedirs(day, exist_ok=True)
        with open(os.path.join(day, f"rollout-2026-10-09T18-23-46-{sid}.jsonl"), "w") as f:
            f.write("\n".join(json.dumps(line) for line in lines) + "\n")

    @staticmethod
    def user(text, ts="2026-10-09T22:23:52.000Z"):
        return {"timestamp": ts, "type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}

    def test_missing_session_has_no_label_or_usage(self):
        self.assertIsNone(CODEX.session_label("nope"))
        self.assertIsNone(CODEX.session_usage("nope", ""))

    def test_label_is_the_last_thing_the_user_typed(self):
        self.write_rollout("t1", [
            self.user("# AGENTS.md instructions for /x"),
            self.user("fix the login bug please"),
            self.user("[automated wake — not a message] a watch fired"),
        ])
        self.assertTrue(CODEX.session_label("t1").endswith("· fix the login bug please"))

    def test_usage_comes_from_the_last_token_count(self):
        def count(used, cached):
            return {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "last_token_usage": {"input_tokens": used, "cached_input_tokens": cached},
                "model_context_window": 258400}}}

        self.write_rollout("t1", [self.user("hi"), count(100, 0), self.user("more"), count(14714, 14336)])
        self.assertEqual(CODEX.session_usage("t1", ""), {
            "used": 14714, "window": 258400,
            "parts": [("fresh input", 378), ("cached", 14336)], "messages": 2,
        })

    def test_model_list_shows_only_listed_models(self):
        with open(os.path.join(self.home, "models_cache.json"), "w") as f:
            json.dump({"models": [
                {"slug": "gpt-a", "display_name": "GPT-A", "visibility": "list"},
                {"slug": "gpt-hidden", "display_name": "Hidden", "visibility": "hide"},
            ]}, f)
        self.assertEqual(CODEX.models(), [("", "Codex default"), ("gpt-a", "GPT-A")])

    def test_model_list_without_a_cache_still_offers_the_default(self):
        self.assertEqual(CODEX.models(), [("", "Codex default")])
