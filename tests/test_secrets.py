"""Where /reconnect puts the OAuth token, and with what permissions."""

import os

from tests import HOME
from tests.support import BridgeTestCase, file_mode

from agent_bridge import bot
from agent_bridge.envfile import write_private

ENV = os.path.join(bot.INSTANCE_DIR, ".env")
CREDS = os.path.join(HOME, ".claude", ".credentials.json")


class InstallTokenTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        write_private(ENV, "TELEGRAM_BOT_TOKEN=test-token\n#CLAUDE_CODE_OAUTH_TOKEN=\n")
        with open(CREDS, "w") as f:
            f.write("{}")
        self.zshrc = os.path.join(HOME, ".zshrc")
        with open(self.zshrc, "w") as f:
            f.write("# mine\n")
        old_umask = os.umask(0o022)  # the permissive default the bug relied on
        self.addCleanup(os.umask, old_umask)
        self.addCleanup(self._clean_home)

    def _clean_home(self):
        for d in (bot.INSTANCE_DIR, os.path.dirname(CREDS), HOME):
            for name in os.listdir(d):
                path = os.path.join(d, name)
                if os.path.isfile(path) and (name.startswith(".env") or ".bak" in name
                                             or name in (".zshrc", ".bashrc")
                                             or name.startswith(".credentials")):
                    os.remove(path)

    def test_env_gets_the_token_and_stays_owner_only(self):
        bot.install_token("sk-ant-oat01-NEW")

        with open(ENV) as f:
            self.assertIn("CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-NEW\n", f.read())
        self.assertEqual(file_mode(ENV), 0o600)

    def test_backups_are_owner_only(self):
        bot.install_token("sk-ant-oat01-NEW")

        self.assertEqual(file_mode(ENV + ".bak"), 0o600)
        self.assertEqual(file_mode(CREDS + ".bak"), 0o600)

    def test_backups_do_not_pile_up(self):
        bot.install_token("sk-ant-oat01-ONE")
        bot.install_token("sk-ant-oat01-TWO")

        backups = [n for n in os.listdir(bot.INSTANCE_DIR) if ".bak" in n]
        self.assertEqual(backups, [".env.bak"])
        with open(ENV + ".bak") as f:  # the previous version, not the first
            self.assertIn("sk-ant-oat01-ONE", f.read())

    def test_token_is_not_written_to_shell_rc_files(self):
        bot.install_token("sk-ant-oat01-NEW")

        with open(self.zshrc) as f:
            self.assertEqual(f.read(), "# mine\n")
        self.assertFalse(os.path.exists(os.path.join(HOME, ".bashrc")))

    def test_shadowing_credentials_file_is_removed(self):
        bot.install_token("sk-ant-oat01-NEW")

        self.assertFalse(os.path.exists(CREDS))
