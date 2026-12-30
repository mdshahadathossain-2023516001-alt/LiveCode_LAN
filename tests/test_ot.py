"""Tests for the transform rules and the documents built on them. No sockets."""

import random
import unittest

from client.client_document import ClientDocument, VersionGap
from common import ot
from common.ot import Delete, Insert
from common.protocol import ProtocolError
from server.document import Document


def apply_all(text, ops):
    for op in ops:
        text = ot.apply(text, op)
    return text


def random_op(rng, text, user):
    if text and rng.random() < 0.45:
        pos = rng.randrange(len(text))
        return Delete(pos, rng.randint(1, min(6, len(text) - pos)), user)
    size = rng.randint(1, 4)
    return Insert(rng.randint(0, len(text)), "".join(rng.choices("abcXYZ\n ", k=size)), user)


class TransformTest(unittest.TestCase):
    def both(self, text, a, b, expected):
        """Apply a and b in both orders. Both must give `expected`."""
        self.assertEqual(apply_all(ot.apply(text, a), ot.transform(b, a)), expected)
        self.assertEqual(apply_all(ot.apply(text, b), ot.transform(a, b)), expected)

    def test_insert_insert(self):
        self.both("abcd", Insert(1, "X", "a"), Insert(3, "YY", "b"), "aXbcYYd")

    def test_insert_insert_same_position_is_ordered_by_user(self):
        self.both("abcd", Insert(2, "X", "Karim"), Insert(2, "Y", "Rahim"), "abXYcd")
        self.both("abcd", Insert(2, "X", "Rahim"), Insert(2, "Y", "Karim"), "abYXcd")

    def test_insert_before_after_and_at_the_edges_of_a_delete(self):
        delete = Delete(2, 3, "b")                                       # "cde"
        self.both("abcdefg", Insert(1, "X", "a"), delete, "aXbfg")
        self.both("abcdefg", Insert(2, "X", "a"), delete, "abXfg")       # at its start
        self.both("abcdefg", Insert(5, "X", "a"), delete, "abXfg")       # at its end
        self.both("abcdefg", Insert(6, "X", "a"), delete, "abfXg")

    def test_insert_inside_a_delete_survives(self):
        self.both("abcdefg", Insert(3, "XY", "a"), Delete(2, 3, "b"), "abXYfg")
        self.assertEqual(len(ot.transform(Delete(2, 3, "b"), Insert(3, "XY", "a"))), 2)

    def test_delete_delete(self):
        self.both("abcdefgh", Delete(0, 2, "a"), Delete(5, 2, "b"), "cdeh")   # apart
        self.both("abcdefgh", Delete(0, 2, "a"), Delete(2, 2, "b"), "efgh")   # touching
        self.both("abcdefgh", Delete(1, 4, "a"), Delete(3, 4, "b"), "ah")     # overlapping
        self.both("abcdefgh", Delete(1, 6, "a"), Delete(3, 2, "b"), "ah")     # one inside other
        self.both("abcdefgh", Delete(2, 3, "a"), Delete(2, 3, "b"), "abfgh")  # identical
        self.assertEqual(ot.transform(Delete(3, 2, "b"), Delete(1, 6, "a")), [])

    def test_every_pair_of_ops_on_a_short_text(self):
        text = "abcde"
        def all_ops(user, letter):
            for pos in range(len(text) + 1):
                yield Insert(pos, letter * 2, user)
                for length in range(1, len(text) - pos + 1):
                    yield Delete(pos, length, user)
        for a in all_ops("a", "X"):
            for b in all_ops("b", "Y"):
                self.assertEqual(apply_all(ot.apply(text, a), ot.transform(b, a)),
                                 apply_all(ot.apply(text, b), ot.transform(a, b)), (a, b))

    def test_random_pairs_converge(self):
        rng = random.Random(1)
        for _ in range(20_000):
            text = "".join(rng.choices("0123456789", k=rng.randint(0, 15)))
            a, b = random_op(rng, text, "a"), random_op(rng, text, "b")
            self.assertEqual(apply_all(ot.apply(text, a), ot.transform(b, a)),
                             apply_all(ot.apply(text, b), ot.transform(a, b)), (text, a, b))

    def test_random_sequences_converge(self):
        rng = random.Random(2)
        for _ in range(3_000):
            text = "".join(rng.choices("0123456789", k=rng.randint(0, 15)))
            sides = []
            for user in "ab":
                ops, current = [], text
                for _ in range(rng.randint(0, 6)):
                    ops.append(random_op(rng, current, user))
                    current = ot.apply(current, ops[-1])
                sides.append((ops, current))
            (a, after_a), (b, after_b) = sides
            a2, b2 = ot.transform_lists(a, b)
            self.assertEqual(apply_all(after_a, b2), apply_all(after_b, a2))

    def test_merge_means_the_same_as_the_two_edits(self):
        rng, merged_count = random.Random(3), 0
        for _ in range(5_000):
            text = "".join(rng.choices("0123456789", k=10))
            first = random_op(rng, text, "a")
            middle = ot.apply(text, first)
            second = random_op(rng, middle, "a")
            merged = ot.merge(first, second)
            if merged:
                merged_count += 1
                self.assertEqual(ot.apply(text, merged), ot.apply(middle, second))
        self.assertGreater(merged_count, 500)


class ServerDocumentTest(unittest.TestCase):
    def setUp(self):
        self.doc = Document("main.py")
        self.doc.commit(Insert(0, "hello", "a"), 0)

    def test_commit_transforms_against_newer_versions(self):
        self.doc.commit(Insert(0, ">> ", "a"), 1)
        ops, transformed = self.doc.commit(Insert(5, "!", "b"), 1)       # b hasn't seen ">> "
        self.assertEqual((self.doc.text, self.doc.version, transformed), (">> hello!", 3, 1))
        self.assertEqual(ops[0].pos, 8)

    def test_split_delete_takes_two_versions(self):
        self.doc.commit(Insert(2, "XX", "a"), 1)
        ops, _ = self.doc.commit(Delete(1, 3, "b"), 1)
        self.assertEqual((self.doc.text, self.doc.version, len(ops)), ("hXXo", 4, 2))
        self.assertEqual(len(self.doc.history), self.doc.version)

    def test_delete_of_already_deleted_text_does_nothing(self):
        self.doc.commit(Delete(0, 5, "a"), 1)
        self.assertEqual(self.doc.commit(Delete(1, 2, "b"), 1), ([], 1))
        self.assertEqual(self.doc.version, 2)

    def test_refused_edits_change_nothing(self):
        for op, base, code in [
                (Insert(0, "x", "a"), 2, "BAD_VERSION"), (Insert(0, "x", "a"), -1, "BAD_VERSION"),
                (Insert(6, "x", "a"), 1, "BAD_RANGE"), (Insert(-1, "x", "a"), 1, "BAD_RANGE"),
                (Insert(0, "", "a"), 1, "BAD_RANGE"), (Delete(4, 2, "a"), 1, "BAD_RANGE"),
                (Delete(0, 0, "a"), 1, "BAD_RANGE"), (Delete(2, -1, "a"), 1, "BAD_RANGE"),
                (Insert(0, "x" * 500_000, "a"), 1, "DOC_FULL")]:
            with self.assertRaises(ProtocolError) as caught:
                self.doc.commit(op, base)
            self.assertEqual(caught.exception.code, code, op)
        self.assertEqual((self.doc.text, self.doc.version), ("hello", 1))


class SimulatedSessionTest(unittest.TestCase):
    """The server and clients with an imaginary network that delays messages at
    random but keeps their order, like TCP. Repeatable, unlike real sockets, and
    delays can be far longer than on a LAN."""

    def simulate(self, seed, cuts=False):
        """With cuts=True, connections break now and then: everything in transit
        is lost and the client catches up from the server's history."""
        rng = random.Random(seed)
        server = Document("f")
        clients = {}
        for user in "abcde"[:rng.randint(2, 5)]:
            clients[user] = ClientDocument("f")
            clients[user].load_snapshot(0, "")
        to_server = {user: [] for user in clients}
        to_client = {user: [] for user in clients}
        edits_left = {user: 40 for user in clients}
        replies = {}                      # msgId -> ACK, like the server's duplicate detection
        next_id = iter(range(1_000_000))

        def send_next(user):
            op = clients[user].next_to_send()
            if op:
                op.op_id = f"{user}-{next(next_id)}"
                message = {"msgId": op.op_id, "op": op, "base": clients[user].server_version}
                to_server[user].append(message)
                clients[user].sent(message)

        def cut(user):
            client = clients[user]
            to_server[user].clear()
            to_client[user].clear()
            client.syncing = True
            for _ in range(rng.randint(0, 3)):                    # typing while offline
                client.local_edit(random_op(rng, client.text, user))
            client.catch_up(server.ops_since(client.server_version))
            if client.inflight_id:
                to_server[user].append(client.inflight_message)

        while True:
            choices = ([("edit", u) for u in clients if edits_left[u]]
                       + [("up", u) for u in clients if to_server[u]]
                       + [("down", u) for u in clients if to_client[u]])
            if not choices:
                break
            action, user = rng.choice(choices)
            client = clients[user]
            if cuts and rng.random() < 0.03:
                cut(user)
                send_next(user)
                continue
            if action == "edit":
                edits_left[user] -= 1
                client.local_edit(random_op(rng, client.text, user))
            elif action == "up":
                message = to_server[user].pop(0)
                msg_id = message["msgId"]
                if msg_id in replies:
                    to_client[user].append(replies[msg_id])
                    continue
                ops, _ = server.commit(message["op"], message["base"])
                replies[msg_id] = ("ack", server.version, len(ops))
                to_client[user].append(("ack", server.version, len(ops)))
                for other in clients:
                    if other != user:
                        first = server.version - len(ops) + 1
                        to_client[other] += [("op", first + i, op) for i, op in enumerate(ops)]
            else:
                kind, version, data = to_client[user].pop(0)
                client.acked(version, data) if kind == "ack" else client.remote_op(version, data)
            send_next(user)

        for user, client in clients.items():
            self.assertTrue(client.settled)
            self.assertEqual((client.text, client.server_version),
                             (server.text, server.version), f"seed {seed}, user {user}")

    def test_all_copies_match(self):
        for seed in range(400):
            self.simulate(seed)

    def test_all_copies_match_with_broken_connections(self):
        for seed in range(400):
            self.simulate(seed, cuts=True)

    def test_missed_operation_is_noticed(self):
        client = ClientDocument("f")
        client.load_snapshot(3, "abc")
        with self.assertRaises(VersionGap):
            client.remote_op(5, Insert(0, "x", "b"))
        client.local_edit(Insert(0, "y", "a"))
        client.sent({"msgId": "id"})
        with self.assertRaises(VersionGap):
            client.acked(5, 1)


if __name__ == "__main__":
    unittest.main()
