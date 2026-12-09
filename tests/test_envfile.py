"""The shared .env reader/writer."""

import os
import tempfile
import unittest
from unittest import mock

from tests import ROOT
from tests.support import file_mode

from agent_bridge.envfile import iter_entries, load_env_file, parse_value, write_private


class ParseValueTests(unittest.TestCase):
    def test_plain_value(self):
        self.assertEqual(parse_value(" abc "), "abc")

    def test_inline_comment_is_stripped(self):
        self.assertEqual(parse_value("abc   # from @BotFather"), "abc")

    def test_comment_only_value_is_empty(self):
        # The template ships `KEY=   # hint`; the hint must never become the value.
        self.assertEqual(parse_value("            # from @BotFather"), "")

    def test_quoted_value_keeps_its_hash(self):
        self.assertEqual(parse_value('"a # b"'), "a # b")

    def test_quoted_value_with_trailing_comment(self):
        self.assertEqual(parse_value("'abc' # note"), "abc")

    def test_hash_without_leading_space_is_part_of_the_value(self):
        self.assertEqual(parse_value("abc#def"), "abc#def")


class EnvFileTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(dir=ROOT), ".env")

    def test_iter_entries_skips_comments_and_blanks(self):
        text = "# header\n\nA=1\n#B=2\n  C = three  # why\nnot an assignment\n"
        self.assertEqual(list(iter_entries(text)), [("A", "1"), ("C", "three")])

    def test_load_does_not_override_the_environment(self):
        write_private(self.path, "AB_TEST_SET=file\nAB_TEST_NEW=file\n")
        with mock.patch.dict(os.environ, {"AB_TEST_SET": "shell"}):
            load_env_file(self.path)
            self.assertEqual(os.environ["AB_TEST_SET"], "shell")
            self.assertEqual(os.environ["AB_TEST_NEW"], "file")

    def test_load_missing_file_is_a_no_op(self):
        load_env_file(self.path)

    def test_write_private_creates_owner_only(self):
        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)

        write_private(self.path, "A=1\n")

        self.assertEqual(file_mode(self.path), 0o600)

    def test_write_private_tightens_an_existing_loose_file(self):
        with open(self.path, "w") as f:
            f.write("old\n")
        os.chmod(self.path, 0o644)

        write_private(self.path, b"new\n")

        with open(self.path) as f:
            self.assertEqual(f.read(), "new\n")
        self.assertEqual(file_mode(self.path), 0o600)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), [".env"])
