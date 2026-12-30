"""Phase 1 tests: a real server and real clients talking over TCP sockets."""

import io
import json
import socket
import threading
import time
import unittest
from unittest import mock

from client.client_net import CollabClient
from common import protocol
from common.logger import Logger
from server import client_handler
from server.server import CollabServer
from tests.helpers import HOST, ServerTestCase, wait_until

class RawClient:
    """A bare socket, for sending things CollabClient never would."""

    def __init__(self, port):
        self.sock = socket.create_connection((HOST, port), 5)
        self.make = protocol.MessageFactory("raw").make
        self.frames = protocol.FrameReader()

    def send(self, msg_type, **fields):
        self.sock.sendall(protocol.encode(self.make(msg_type, **fields)))

    def receive(self):
        """Next message, or None when the server has closed the connection."""
        while (line := self.frames.next_line()) is None:
            data = self.sock.recv(65536)
            if not data:
                return None
            self.frames.feed(data)
        return json.loads(line)

    def receive_type(self, msg_type):
        while (message := self.receive()) is not None:
            if message["type"] == msg_type:
                return message
        raise AssertionError(f"connection closed before {msg_type}")


class ConnectionTest(ServerTestCase):
    def raw(self):
        client = RawClient(self.server.port)
        self.addCleanup(client.sock.close)
        return client

    @staticmethod
    def chats(client):
        return [(d["user"], d["text"]) for kind, d in client.events if kind == "chat"]

    @staticmethod
    def names(client):
        return sorted(u["user"] for u in client.users())

    # ---- the Phase 1 goal ----

    def test_five_clients_all_receive_every_broadcast_in_the_same_order(self):
        clients = [self.join(f"user{i}") for i in range(5)]
        for client in clients:
            self.assertTrue(wait_until(lambda: len(client.users()) == 5))

        def talk(client):
            for n in range(50):
                client.send_chat(f"{client.name} message {n}")
        threads = [threading.Thread(target=talk, args=(c,)) for c in clients]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        for client in clients:
            self.assertTrue(wait_until(lambda: len(self.chats(client)) == 250),
                            f"{client.name} got {len(self.chats(client))} of 250")
        first = self.chats(clients[0])
        self.assertEqual(len(set(first)), 250)
        for client in clients[1:]:
            self.assertEqual(self.chats(client), first)
        self.assertTrue(wait_until(lambda: not any(c._pending for c in clients)))   # all ACKed

    def test_server_log_shows_address_of_each_client(self):
        client = self.join("Riyad")
        local_port = client._link.sock.getsockname()[1]
        self.assertIn(f"Riyad connected from {HOST}:{local_port} (clientId c1, role OWNER)",
                      self.server_log.getvalue())

    # ---- joining ----

    def test_welcome_contents(self):
        self.join("Riyad")
        raw = self.raw()
        raw.send(protocol.HELLO, name="Karim")
        welcome = raw.receive()
        self.assertEqual(welcome["type"], protocol.WELCOME)       # always the first message
        self.assertEqual((welcome["clientId"], welcome["role"], welcome["mode"],
                          welcome["owner"], welcome["files"]),
                         ("c2", "EDITOR", "open", "Riyad", ["main.py"]))
        self.assertEqual([u["user"] for u in welcome["users"]], ["Riyad", "Karim"])
        self.assertTrue(welcome["token"])
        self.assertNotIn("token", json.dumps(welcome["users"]))

    def test_restricted_mode_gives_viewer_role(self):
        server = self.start_server(mode="restricted")
        self.assertEqual(self.join("Riyad", server).role, "OWNER")
        self.assertEqual(self.join("Karim", server).role, "VIEWER")

    def test_duplicate_name_is_refused(self):
        self.join("Riyad")
        with self.assertRaisesRegex(ConnectionError, "NAME_TAKEN"):
            self.join("riyad")
        self.assertEqual(self.join("Karim").role, "EDITOR")

    def test_connecting_to_a_closed_port_fails_cleanly(self):
        with socket.socket() as unused:
            unused.bind((HOST, 0))
            port = unused.getsockname()[1]
        with self.assertRaisesRegex(ConnectionError, "cannot reach"):
            CollabClient(HOST, port, "X", logger=Logger("X", io.StringIO())).connect()

    def test_first_message_must_be_hello(self):
        raw = self.raw()
        raw.send(protocol.CHAT, text="hi")
        self.assertEqual(raw.receive()["code"], "NOT_JOINED")
        self.assertIsNone(raw.receive())

    def test_silent_connection_is_dropped(self):
        with mock.patch.object(client_handler, "HELLO_TIMEOUT", 0.3):
            raw = self.raw()
            self.assertEqual(raw.receive()["code"], "HELLO_TIMEOUT")
            self.assertIsNone(raw.receive())

    # ---- leaving ----

    def test_bye_and_sudden_disconnect_both_announce_user_left(self):
        riyad, karim, rahim = self.join("Riyad"), self.join("Karim"), self.join("Rahim")
        karim.close()
        self.assertTrue(wait_until(lambda: self.names(riyad) == ["Rahim", "Riyad"]))
        self.assertIn("said BYE", self.server_log.getvalue())
        rahim._link.kill("test")                                   # no BYE
        self.assertTrue(wait_until(lambda: self.names(riyad) == ["Riyad"]))

    def test_client_is_told_when_the_server_stops(self):
        client = self.join("Riyad")
        self.server.stop()
        self.assertTrue(wait_until(lambda: any(
            kind == "connection" and d["state"] == "reconnecting" for kind, d in client.events)))

    # ---- bad input must not hurt anyone ----

    def test_bad_messages_get_a_reply_and_the_connection_survives(self):
        raw = self.raw()
        raw.send(protocol.HELLO, name="Raw")
        raw.receive_type(protocol.WELCOME)
        raw.sock.sendall(b"this is not json\n")
        self.assertEqual(raw.receive_type(protocol.ERROR)["code"], "BAD_JSON")
        raw.send("NOPE")
        self.assertEqual(raw.receive_type(protocol.NACK)["reason"], "UNKNOWN_TYPE")
        raw.send(protocol.CHAT)
        self.assertEqual(raw.receive_type(protocol.NACK)["reason"], "BAD_FIELD")
        raw.send(protocol.HELLO, name="Again")
        self.assertEqual(raw.receive_type(protocol.NACK)["reason"], "ALREADY_JOINED")
        raw.send(protocol.CHAT, text="still here")
        self.assertEqual(raw.receive_type(protocol.CHAT)["text"], "still here")

    def test_oversized_line_drops_only_that_client(self):
        good = self.join("Good")
        raw = self.raw()
        raw.send(protocol.HELLO, name="Raw")
        raw.receive_type(protocol.WELCOME)
        raw.sock.sendall(b"x" * (protocol.MAX_LINE + 100_000))
        self.assertEqual(raw.receive_type(protocol.ERROR)["code"], "BAD_FRAME")
        self.assertIsNone(raw.receive())
        good.send_chat("fine")
        self.assertTrue(wait_until(lambda: self.chats(good) == [("Good", "fine")]))
        self.assertTrue(wait_until(lambda: self.names(good) == ["Good"]))

    def test_message_arriving_in_pieces(self):
        raw = self.raw()
        for byte in protocol.encode(raw.make(protocol.HELLO, name="Slow")):
            raw.sock.sendall(bytes([byte]))
        self.assertEqual(raw.receive()["type"], protocol.WELCOME)

    # ---- one slow client ----

    def test_client_that_never_reads_does_not_block_others_and_is_dropped(self):
        with mock.patch.object(client_handler, "SEND_QUEUE_MAX", 50):
            stuck = self.raw()
            stuck.send(protocol.HELLO, name="Stuck")
            stuck.receive_type(protocol.WELCOME)                  # and never reads again
        fast, other = self.join("Fast"), self.join("Other")
        slowest = 0
        for n in range(200):
            start = time.monotonic()
            fast.send_chat("x" * 60_000)
            self.assertTrue(wait_until(lambda: len(self.chats(other)) == n + 1))
            slowest = max(slowest, time.monotonic() - start)
        self.assertLess(slowest, 1.0)
        self.assertTrue(wait_until(lambda: self.names(fast) == ["Fast", "Other"]))
        self.assertIn("send queue is full", self.server_log.getvalue())

    # ---- the listening port ----

    def test_restart_on_same_port_with_clients_connected(self):
        port = self.server.port
        self.join("Riyad")
        self.server.stop()
        restarted = self.start_server(port)
        self.assertEqual(self.join("Karim", restarted).role, "OWNER")

    def test_second_server_on_same_port_is_refused(self):
        second = CollabServer(HOST, self.server.port, logger=Logger("S2", io.StringIO()))
        with self.assertRaises(OSError):
            second.start()


if __name__ == "__main__":
    unittest.main()
