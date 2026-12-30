"""Several real clients edit one file at the same time over real sockets.
Afterwards every copy must be identical to the server's.

20 runs in 4 groups of 5. To save time the groups can run side by side:
    python -m unittest tests.test_convergence.ConvergenceTest.test_runs_01_to_05
"""

import random
import re
import threading
import time
import unittest

from common import protocol
from tests.helpers import ServerTestCase, wait_until

FILE = "main.py"
EDITS_PER_CLIENT = 200


def edit_randomly(client, seed, edits=EDITS_PER_CLIENT):
    """Random inserts and deletes with small random pauses."""
    rng = random.Random(seed)
    done = 0
    while done < edits:
        length = len(client.get_text(FILE))
        try:
            if length and rng.random() < 0.45:
                pos = rng.randrange(length)
                client.delete(FILE, pos, rng.randint(1, min(5, length - pos)))
            else:
                text = "".join(rng.choices("abc XYZ\nক😀", k=rng.randint(1, 5)))
                client.insert(FILE, rng.randint(0, length), text)
        except ValueError:
            continue                      # someone deleted that part a moment ago, pick again
        done += 1
        time.sleep(rng.choice([0, 0, 0.001, 0.003]))


class ConvergenceTest(ServerTestCase):
    def check_all_match(self, clients):
        document = self.server.session.documents[FILE]
        self.assertTrue(wait_until(lambda: all(
            c.is_settled(FILE) and c._docs[FILE].server_version == document.version
            for c in clients), timeout=20), "clients did not settle")
        for client in clients:
            self.assertEqual(client.get_text(FILE), document.text, client.name)
            # A resync would hide a transform bug by copying the server's text.
            self.assertNotIn("Asking for a resync", client.log_text.getvalue())
        self.assertEqual(len(document.history), document.version)

    def runs(self, numbers):
        for number in numbers:
            count = 3 + number % 3        # 3, 4 or 5 clients
            with self.subTest(run=number, clients=count):
                self.server_log.truncate(0)
                self.server = self.start_server()
                clients = [self.join(f"user{i}", open_file=FILE) for i in range(count)]
                threads = [threading.Thread(target=edit_randomly, args=(c, f"{number}-{c.name}"))
                           for c in clients]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.check_all_match(clients)

                counts = [int(n) for n in re.findall(r"transformed (\d+)x",
                                                     self.server_log.getvalue())]
                conflicts = sum(n > 0 for n in counts)
                self.assertGreater(conflicts, 50, "the clients hardly overlapped")
                document = self.server.session.documents[FILE]
                print(f"run {number:2}: {count} clients, {count * EDITS_PER_CLIENT} edits, "
                      f"v{document.version}, {conflicts} edits transformed, all copies identical")
                for client in clients:
                    client.close()
                self.server.stop()

    def test_runs_01_to_05(self):
        self.runs(range(1, 6))

    def test_runs_06_to_10(self):
        self.runs(range(6, 11))

    def test_runs_11_to_15(self):
        self.runs(range(11, 16))

    def test_runs_16_to_20(self):
        self.runs(range(16, 21))


class EditingTest(ServerTestCase):
    def test_edit_shows_locally_at_once_and_reaches_the_others(self):
        a, b = self.join("a", open_file=FILE), self.join("b", open_file=FILE)
        a.insert(FILE, 0, "hello\nworld")
        self.assertEqual(a.get_text(FILE), "hello\nworld")
        self.assertTrue(wait_until(lambda: b.get_text(FILE) == "hello\nworld"))
        b.delete(FILE, 0, 6)
        self.assertTrue(wait_until(lambda: a.get_text(FILE) == "world"))
        changes = [d for kind, d in a.events if kind == "text_changed"]
        self.assertIsNone(changes[0]["ops"])                      # the snapshot
        self.assertEqual((changes[1]["ops"][0]["type"], changes[1]["ops"][0]["user"]),
                         ("DELETE", "b"))
        self.assertIn("main.py v2 DELETE pos=0 len=6 by b (base v1, transformed 0x)",
                      self.server_log.getvalue())

    def test_joining_in_the_middle_of_editing(self):
        early = [self.join(f"early{i}", open_file=FILE) for i in range(3)]
        threads = [threading.Thread(target=edit_randomly, args=(c, c.name)) for c in early]
        for t in threads:
            t.start()
        late = self.join("late", open_file=FILE)
        edit_randomly(late, "late", edits=50)
        for t in threads:
            t.join()
        ConvergenceTest.check_all_match(self, early + [late])

    def test_big_paste_is_split_and_arrives_whole(self):
        a, b = self.join("a", open_file=FILE), self.join("b", open_file=FILE)
        text = "😀line\n" * 25_000                                # 150,000 characters
        a.insert(FILE, 0, text)
        self.assertTrue(wait_until(lambda: b.get_text(FILE) == text))
        self.assertTrue(wait_until(lambda: a.is_settled(FILE)))
        late = self.join("late", open_file=FILE)                  # snapshot longer than 1 MB
        self.assertEqual(late.get_text(FILE), text)

    def test_quick_close_does_not_lose_edits(self):
        a = self.join("a", open_file=FILE)
        for i in range(30):
            a.insert(FILE, 0, "x")
            a.insert(FILE, len(a.get_text(FILE)), "y")
        a.close()
        self.assertEqual(self.server.session.documents[FILE].text, "x" * 30 + "y" * 30)

    def test_refused_edit_is_rolled_back(self):
        a, b = self.join("a", open_file=FILE), self.join("b", open_file=FILE)
        b.insert(FILE, 0, "ok")
        self.assertTrue(wait_until(lambda: a.get_text(FILE) == "ok"))
        a.insert(FILE, 0, "z" * protocol.MAX_DOCUMENT)
        self.assertTrue(wait_until(lambda: ("error" in [k for k, _ in a.events])))
        self.assertTrue(wait_until(lambda: a.is_open(FILE) and a.is_settled(FILE)))
        server_text = self.server.session.documents[FILE].text
        self.assertEqual(a.get_text(FILE), server_text)
        self.assertTrue(server_text.endswith("ok"))
        self.assertTrue(wait_until(lambda: b.get_text(FILE) == server_text))

    def test_editing_needs_an_open_file_and_a_valid_position(self):
        a = self.join("a")
        with self.assertRaisesRegex(ValueError, "not open"):
            a.insert(FILE, 0, "x")
        a.open_file("nope.py")
        self.assertTrue(wait_until(lambda: any(
            k == "error" and d["code"] == "UNKNOWN_FILE" for k, d in a.events)))
        a.open_file(FILE)
        self.assertTrue(wait_until(lambda: a.is_open(FILE)))
        with self.assertRaises(ValueError):
            a.insert(FILE, 5, "x")
        with self.assertRaises(ValueError):
            a.delete(FILE, 0, 1)

    def test_server_checks_edits_itself(self):
        """Bypass the client's own checks. The server must not trust them."""
        a = self.join("a")
        a._send(protocol.INSERT, file=FILE, baseVersion=0, pos=0, text="x")       # not open
        a.open_file(FILE)
        a._send(protocol.INSERT, file=FILE, baseVersion=9, pos=0, text="x")
        a._send(protocol.DELETE, file=FILE, baseVersion=0, pos=0, length=5)
        a._send(protocol.DELETE, file=FILE, baseVersion=0, pos=True, length=1)
        a._send(protocol.INSERT, file=FILE, baseVersion=0, pos=0, text="\ud83d")
        self.assertTrue(wait_until(lambda: len(self.errors(a)) == 5))
        self.assertEqual(self.errors(a), ["NOT_OPEN", "BAD_VERSION", "BAD_RANGE",
                                          "BAD_FIELD", "BAD_FIELD"])
        self.assertEqual(self.server.session.documents[FILE].version, 0)

    @staticmethod
    def errors(client):
        return [d["code"] for kind, d in client.events if kind == "error"]


if __name__ == "__main__":
    unittest.main()
