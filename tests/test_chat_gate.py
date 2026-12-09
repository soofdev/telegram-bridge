"""Who may talk to the bot, and where."""

from unittest import mock

from tests import ALLOWED_USER
from tests.support import BridgeTestCase, private_message

from agent_bridge import bot


class ChatGateTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(bot, "get_runner")
        self.get_runner = patcher.start()
        self.addCleanup(patcher.stop)

    def assertNothingRan(self):
        self.get_runner.return_value.submit.assert_not_called()

    def test_allowlisted_user_in_private_chat_runs_a_turn(self):
        bot.handle_update(private_message("hello"))

        self.get_runner.return_value.submit.assert_called_once_with("hello")

    def test_stranger_is_refused(self):
        bot.handle_update(private_message("hello", user=999))

        self.assertNothingRan()
        self.assertIn("Not authorized", self.sent())

    def test_group_is_refused_even_for_the_allowlisted_user(self):
        bot.handle_update(private_message("hello", chat_type="supergroup", chat_id=-100123))

        self.assertNothingRan()
        self.assertEqual(self.methods(), ["sendMessage", "leaveChat"])
        self.assertEqual(self.calls[-1][1]["chat_id"], -100123)

    def test_group_command_is_refused(self):
        bot.handle_update(private_message("/restart", chat_type="group", chat_id=-5))

        self.assertFalse(bot.RESTART_REQUESTED.is_set())
        self.assertIn("leaveChat", self.methods())

    def test_button_press_from_a_group_is_refused(self):
        with mock.patch.object(bot, "start_login") as start_login:
            bot.handle_callback({
                "id": "cq1", "from": {"id": ALLOWED_USER}, "data": "rc",
                "message": {"chat": {"id": -5, "type": "group"}},
            })

        start_login.assert_not_called()
        self.assertEqual(self.calls[0][1]["text"], "Private chats only.")

    def test_button_press_from_a_stranger_is_refused(self):
        with mock.patch.object(bot, "start_login") as start_login:
            bot.handle_callback({
                "id": "cq1", "from": {"id": 999}, "data": "rc",
                "message": {"chat": {"id": 999, "type": "private"}},
            })

        start_login.assert_not_called()
        self.assertEqual(self.calls[0][1]["text"], "Not authorized.")
