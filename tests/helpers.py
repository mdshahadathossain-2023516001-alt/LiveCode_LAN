"""Shared set-up for tests that use a real server and real sockets."""

import io
import threading
import time
import unittest

from client.client_net import CollabClient
from common.logger import Logger
from server.server import CollabServer

HOST = "127.0.0.1"           # tests only


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


class ServerTestCase(unittest.TestCase):
    """Starts a server on a free port. Its log is in self.server_log."""

    def setUp(self):
        self.server_log = io.StringIO()
        self.server = self.start_server()

    def start_server(self, port=0, mode="open", **options):
        server = CollabServer(HOST, port, mode, Logger("SERVER", self.server_log), **options)
        server.start()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.stop)
        return server

    def join(self, name, server=None, open_file=None, **options):
        """A connected client that records its events and its log."""
        log = io.StringIO()
        client = CollabClient(HOST, (server or self.server).port, name,
                              lambda kind, data: client.events.append((kind, data)),
                              Logger(f"CLIENT {name}", log), **options)
        client.events, client.log_text = [], log
        self.addCleanup(client.close)
        client.connect()
        if open_file:
            client.open_file(open_file)
            self.assertTrue(wait_until(lambda: client.is_open(open_file)))
        return client
