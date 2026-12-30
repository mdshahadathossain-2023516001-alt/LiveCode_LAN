"""Phase 3 tests: lost ACKs, missed operations, silent clients, reconnects.

Timers are much shorter than the defaults, so the tests don't take minutes.
"""

import io
import random
import socket
import threading
import time
import unittest
from unittest import mock

from client.client_net import CollabClient
from common import protocol
from common.logger import Logger
from server import document
from tests.helpers import HOST, ServerTestCase, wait_until

FILE = "main.py"
FAST = {"ack_timeout": 0.3, "reconnect_delay": 0.1, "debug_faults": True}


class ReliabilityTestCase(ServerTestCase):
    options = {}                          # for the server

    def setUp(self):
        self.server_log = io.StringIO()
        self.server = self.start_server(**self.options)

    @property
    def document(self):
        return self.server.session.documents[FILE]

    def client(self, name, **options):
        return self.join(name, open_file=FILE, **{**FAST, **options})

    def assertLogged(self, client_or_server, text):
        log = self.server_log if client_or_server is self.server else client_or_server.log_text
        self.assertTrue(wait_until(lambda: text in log.getvalue()),
                        f"{text!r} not in log:\n{log.getvalue()[-3000:]}")

    def assertNotLogged(self, client, text):
        self.assertNotIn(text, client.log_text.getvalue())

    def assertAllMatch(self, clients, timeout=20):
        def matched():
            try:
                return all(c.connected and c.is_settled(FILE)
                           and c._docs[FILE].server_version == self.document.version
                           for c in clients)
            except ValueError:
                return False              # not open again yet
        self.assertTrue(wait_until(matched, timeout), "clients did not settle:\n" + "\n".join(
            c.log_text.getvalue()[-1500:] for c in clients))
        for client in clients:
            self.assertEqual(client.get_text(FILE), self.document.text, client.name)

    @staticmethod
    def states(client):
        return [d["state"] for kind, d in client.events if kind == "connection"]

    @staticmethod
    def names(client):
        return sorted(u["user"] for u in client.users())


class LostAckTest(ReliabilityTestCase):
    options = {"debug_drop_acks": 1}      # every first ACK of an edit is lost

    def test_lost_ack_is_retransmitted_and_applied_once(self):
        a = self.client("a")
        a.insert(FILE, 0, "hello")
        self.assertAllMatch([a])
        self.assertEqual((self.document.text, self.document.version), ("hello", 1))
        self.assertLogged(a, "no ACK for c1-3 in 0.3 s, sending it again (1/3)")
        self.assertLogged(self.server, "duplicate c1-3 from a ignored, sending the same ACK again")
        self.assertEqual(self.states(a), ["connected"])           # no reconnect needed

    def test_lost_acks_with_several_users_typing_lose_nothing(self):
        clients = [self.client(f"user{i}") for i in range(3)]
        for n in range(8):
            for c in clients:
                c.insert(FILE, 0, f"<{c.name}-{n}>")
                time.sleep(0.01)
        self.assertAllMatch(clients)
        for n in range(8):
            for c in clients:
                self.assertEqual(self.document.text.count(f"<{c.name}-{n}>"), 1)
                self.assertNotLogged(c, "dropped, replaced")


class RetransmitTest(ReliabilityTestCase):
    def test_no_answer_at_all_leads_to_a_reconnect(self):
        a = self.client("a")
        user = self.server.session.users["c1"]
        with user.lock:                   # the server can't process anything from this user
            a.insert(FILE, 0, "hello")
            self.assertLogged(a, "sending it again (3/3)")
            self.assertLogged(a, "connection lost: no ACK for c1-3 after 3 retries")
        self.assertAllMatch([a])
        self.assertEqual((self.document.text, self.document.version), ("hello", 1))

    def test_refused_message_gets_the_same_refusal_again(self):
        a = self.client("a")
        message = a._send(protocol.DELETE, file=FILE, baseVersion=0, pos=0, length=9)
        self.assertLogged(a, "refused: BAD_RANGE")
        a._transmit(message)
        self.assertLogged(self.server, "sending the same NACK again")

    def test_only_the_last_replies_are_remembered(self):
        with mock.patch("server.session.REPLIES_KEPT", 5):
            a = self.client("a")
            for n in range(20):
                a.send_chat("x")
            self.assertTrue(wait_until(lambda: not a._pending))
            self.assertEqual(len(self.server.session.users["c1"]._replies), 5)


class MissedOperationTest(ReliabilityTestCase):
    def test_skipped_op_is_noticed_and_resynced(self):
        a, b = self.client("a"), self.client("b")
        b.inject_fault("skip-op")
        a.insert(FILE, 0, "one ")
        self.assertLogged(b, "debug fault: ignoring main.py v1")
        self.assertEqual(b.get_text(FILE), "")
        a.insert(FILE, 4, "two")
        self.assertLogged(b, "missed an operation (have v0, got v2). Asking for a resync")
        self.assertLogged(self.server, "b asked for a resync of main.py")
        self.assertAllMatch([a, b])
        self.assertEqual(b.get_text(FILE), "one two")

    def test_own_typing_survives_the_resync(self):
        a, b = self.client("a"), self.client("b")
        b.inject_fault("skip-op")
        a.insert(FILE, 0, "one ")
        self.assertLogged(b, "debug fault: ignoring")
        for n in range(5):
            b.insert(FILE, 0, f"<{n}>")
        self.assertAllMatch([a, b])
        self.assertEqual(b.get_text(FILE), "one <4><3><2><1><0>")   # same position: a before b
        self.assertNotLogged(b, "dropped, replaced")

    def test_faults_are_off_by_default(self):
        a = self.client("a", debug_faults=False)
        with self.assertRaisesRegex(ValueError, "faults are off"):
            a.inject_fault("kill")


class HeartbeatTest(ReliabilityTestCase):
    options = {"heartbeat": 0.2, "timeout": 0.8}

    def test_client_that_stops_pinging_is_dropped(self):
        a, b = self.client("a"), self.client("b", reconnect_delay=60)
        time.sleep(1.2)                   # longer than the timeout: pings keep both alive
        self.assertEqual(self.names(a), ["a", "b"])
        self.assertLogged(a, "PONG (rtt ")
        b.inject_fault("stop-ping")
        self.assertTrue(wait_until(lambda: self.names(a) == ["a"]))
        self.assertLogged(self.server, "b heartbeat timeout, dropped")
        self.assertEqual(self.states(a), ["connected"])

    def test_client_notices_a_silent_server(self):
        listener = socket.create_server((HOST, 0))
        self.addCleanup(listener.close)

        def silent_server():
            sock, _ = listener.accept()
            self.addCleanup(sock.close)
            sock.sendall(protocol.encode(protocol.MessageFactory("s").make(
                protocol.WELCOME, clientId="c1", token="t", role="OWNER", mode="open", owner="a",
                users=[], files=[], serverId="x", resumed=False, heartbeat=0.1, timeout=0.4)))
        threading.Thread(target=silent_server, daemon=True).start()
        log = io.StringIO()
        client = CollabClient(HOST, listener.getsockname()[1], "a", logger=Logger("a", log),
                              reconnect_delay=60)
        self.addCleanup(client.close)
        client.connect()
        self.assertTrue(wait_until(lambda: client.state == "reconnecting"))
        self.assertIn("heartbeat timeout, no PONG", log.getvalue())

    def test_quiet_hb_hides_only_heartbeat_lines(self):
        out = io.StringIO()
        log = Logger("X", out, quiet_hb=True)
        log.log("HB", "PING")
        log.log("WARN", "heartbeat timeout")
        self.assertNotIn("PING", out.getvalue())
        self.assertIn("heartbeat timeout", out.getvalue())


class ReconnectTest(ReliabilityTestCase):
    options = {"grace": 1.5}

    def test_killed_socket_gets_identity_and_text_back(self):
        a, b = self.client("a"), self.client("b")
        a.insert(FILE, 0, "hello")
        self.assertAllMatch([a, b])
        before = (a.client_id, a.token, a.role)
        a.inject_fault("kill")
        self.assertTrue(wait_until(lambda: self.names(b) == ["b"]))
        self.assertTrue(wait_until(lambda: self.names(b) == ["a", "b"]))
        self.assertAllMatch([a, b])
        self.assertEqual((a.client_id, a.token, a.role), before)
        self.assertEqual((a.role, b.owner), ("OWNER", "a"))
        self.assertEqual(self.states(a), ["connected", "reconnecting", "connected"])
        self.assertLogged(self.server, "(clientId c1, role OWNER restored)")

    def test_typing_while_offline_is_merged(self):
        a, b = self.client("a", reconnect_delay=0.5), self.client("b")
        b.insert(FILE, 0, "middle")
        self.assertAllMatch([a, b])
        a.inject_fault("kill")
        self.assertTrue(wait_until(lambda: a.state == "reconnecting"))
        a.insert(FILE, 0, "A-")
        a.insert(FILE, 8, "-A")
        b.insert(FILE, 6, "-B")
        b.delete(FILE, 0, 3)
        self.assertAllMatch([a, b])
        self.assertEqual(self.document.text, "A-dle-A-B")

    def test_expired_identity_joins_as_new_and_keeps_offline_typing(self):
        a, b = self.client("a", reconnect_delay=2.2), self.client("b")
        a.inject_fault("kill")
        self.assertTrue(wait_until(lambda: a.state == "reconnecting"))
        a.insert(FILE, 0, "offline")
        self.assertLogged(self.server, "a (c1) did not reconnect within 1.5 s, removed")
        self.assertAllMatch([a, b])
        self.assertEqual((a.client_id, self.document.text), ("c3", "offline"))

    def test_name_is_reserved_only_during_the_grace_period(self):
        a = self.client("a", reconnect_delay=60)
        a.inject_fault("kill")
        self.assertLogged(self.server, "name and role kept for 1.5 s")
        with self.assertRaisesRegex(ConnectionError, "reserved"):
            self.join("a")
        self.assertLogged(self.server, "removed")
        self.assertEqual(self.join("a").client_id, "c2")

    def test_bye_frees_the_name_at_once(self):
        self.client("a").close()
        self.assertLogged(self.server, "said BYE")
        self.assertEqual(self.join("a").client_id, "c2")

    def test_reconnect_before_the_server_noticed_the_loss(self):
        a, b = self.client("a"), self.client("b")
        old = self.server.session.users["c1"].handler
        second = self.connect_with_token(a.token)
        self.addCleanup(second.close)
        self.assertLogged(self.server, "old connection")
        self.assertFalse(old.is_alive() and old._sock.fileno() != -1)
        self.assertNotLogged(b, "a left")

    def connect_with_token(self, token):
        sock = socket.create_connection((HOST, self.server.port), 5)
        sock.sendall(protocol.encode(protocol.MessageFactory("x").make(
            protocol.HELLO, name="a", token=token)))
        reader = protocol.FrameReader()
        while (line := reader.next_line()) is None:
            reader.feed(sock.recv(65536))
        welcome = protocol.decode(line)
        self.assertEqual((welcome["clientId"], welcome["resumed"]), ("c1", True))
        return sock

    def test_too_long_offline_drops_edits_with_a_warning(self):
        a, b = self.client("a", reconnect_delay=0.6), self.client("b")
        with mock.patch.object(document, "HISTORY_MAX", 3):
            a.inject_fault("kill")
            self.assertTrue(wait_until(lambda: a.state == "reconnecting"))
            a.insert(FILE, 0, "lost")
            for n in range(6):
                b.insert(FILE, 0, str(n))
                self.assertTrue(wait_until(lambda: b.is_settled(FILE)))
            self.assertAllMatch([a, b])
        self.assertEqual(a.get_text(FILE), "543210")
        self.assertLogged(a, "1 unconfirmed local edit(s) dropped")

    def test_server_restart(self):
        a = self.client("a", reconnect_delay=0.3)
        a.insert(FILE, 0, "old server")
        self.assertAllMatch([a])
        port = self.server.port
        self.server.stop()
        self.server = self.start_server(port)
        self.assertTrue(wait_until(lambda: a.connected and a._server_id == self.server.session.server_id))
        self.assertAllMatch([a])
        self.assertEqual(a.get_text(FILE), "")                    # the new server is the authority
        a.insert(FILE, 0, "works")
        self.assertAllMatch([a])

    def test_backoff_doubles_and_close_interrupts_it(self):
        a = self.client("a", reconnect_delay=0.05)
        self.server.stop()
        self.assertLogged(a, "reconnecting in 0.05 s")
        self.assertLogged(a, "reconnecting in 0.1 s")
        start = time.monotonic()
        a.close()
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(a.state, "closed")

    def test_chat_sent_while_offline_arrives_once(self):
        a, b = self.client("a"), self.client("b")
        a.inject_fault("kill")
        self.assertTrue(wait_until(lambda: a.state == "reconnecting"))
        a.send_chat("hi")
        self.assertTrue(wait_until(lambda: a.connected and not a._pending))
        time.sleep(0.1)
        self.assertEqual([d["text"] for kind, d in b.events if kind == "chat"], ["hi"])


class ChaosTest(ReliabilityTestCase):
    """Connections are cut at random, ACKs get lost and operations are skipped,
    all while four users type. Every token must end up in the text exactly once."""
    options = {"debug_drop_acks": 7}

    def chaos(self, seed):
        clients = [self.client(f"user{i}") for i in range(4)]

        def work(client):
            rng = random.Random(f"{seed}-{client.name}")
            for n in range(80):
                client.insert(FILE, rng.randint(0, len(client.get_text(FILE))), f"<{client.name}:{n}>")
                if rng.random() < 0.06:
                    client.inject_fault(rng.choice(["kill", "kill", "skip-op"]))
                time.sleep(rng.choice([0, 0.005, 0.02]))
        threads = [threading.Thread(target=work, args=(c,)) for c in clients]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # A skipped last operation is only noticed when another one follows.
        for c in clients:
            c._skip_ops = 0
        self.assertTrue(wait_until(lambda: all(c.connected and c.is_settled(FILE) for c in clients), 20))
        for c in clients:
            c.insert(FILE, 0, ".")
        self.assertAllMatch(clients)

        # Another user may type inside a token, so count characters, not tokens.
        expected = "." * 4 + "".join(f"<{c.name}:{n}>" for c in clients for n in range(80))
        # (Not assertEqual: printing the difference of such long lists takes minutes.)
        self.assertTrue(sorted(self.document.text) == sorted(expected),
                        f"typing was lost or applied twice: {len(self.document.text)} "
                        f"characters instead of {len(expected)}")
        log = self.server_log.getvalue()
        self.assertGreater(log.count("restored"), 0)   # how many depends on the timing
        self.assertGreater(log.count("duplicate"), 0)
        for c in clients:
            self.assertNotLogged(c, "[ERROR]")
            self.assertNotLogged(c, "dropped, replaced")

    def test_chaos_1(self):
        self.chaos(1)

    def test_chaos_2(self):
        self.chaos(2)

    def test_chaos_3(self):
        self.chaos(3)


if __name__ == "__main__":
    unittest.main()
