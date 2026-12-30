"""The stress script itself must work, and must be able to report a failure."""

import contextlib
import io
import unittest
from unittest import mock

from scripts import stress
from tests.helpers import HOST, ServerTestCase


class StressScriptTest(ServerTestCase):
    def run_stress(self, **options):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            ok = stress.run(HOST, self.server.port, **options)
        return ok, output.getvalue()

    def test_success(self):
        ok, output = self.run_stress(bot_count=4, edits=40)
        self.assertTrue(ok, output)
        self.assertIn("OK: all 4 copies and the server's are identical", output)

    def test_with_broken_connections(self):
        with mock.patch.object(stress.random, "random", side_effect=lambda: 0.005):
            ok, output = self.run_stress(bot_count=2, edits=5, faults=True)   # a cut after every edit
        self.assertTrue(ok, output)
        self.assertIn("restored", self.server_log.getvalue())

    def test_different_copies_are_reported(self):
        original = stress.CollabClient.get_text
        def wrong_copy(client, file):
            return original(client, file) + ("?" if client.name.startswith("bot2") else "")
        with mock.patch.object(stress, "SETTLE_TIMEOUT", 1), \
                mock.patch.object(stress, "edit_randomly"), \
                mock.patch.object(stress.CollabClient, "get_text", wrong_copy):
            ok, output = self.run_stress(bot_count=3, edits=1)
        self.assertFalse(ok)
        self.assertIn("FAILED", output)

    def test_viewers_are_told_to_change_the_mode(self):
        self.join("Owner").set_mode("restricted")
        self.server.session.mode = "restricted"
        ok, output = self.run_stress(bot_count=2, edits=1)
        self.assertFalse(ok)
        self.assertIn("mode open", output)


if __name__ == "__main__":
    unittest.main()
