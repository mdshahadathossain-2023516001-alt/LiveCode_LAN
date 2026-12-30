"""Server entry point: command line, listening socket, accept loop.

    python -m server.server --host 0.0.0.0 --port 5050 --mode open --heartbeat 5 --timeout 15
"""

import argparse
import socket
import sys
import threading
import time

from common.logger import Logger, close_console
from server.client_handler import ClientHandler
from server.session import Session


class CollabServer:
    def __init__(self, host, port, mode="open", logger=None,
                 heartbeat=5, timeout=15, grace=60, debug_drop_acks=0, owner=None):
        self.host = host
        self.port = port                  # 0 = let the OS pick (used by tests)
        self.log = logger or Logger("SERVER")
        self.session = Session(mode, self.log, heartbeat, timeout, grace, debug_drop_acks,
                               owner)
        self._listener = None
        self._stopping = threading.Event()
        self._handlers = set()            # every open connection, joined or not
        self._handlers_lock = threading.Lock()
        self._accept_done = threading.Event()   # set when serve_forever has left accept()
        self._accept_done.set()                 # not serving yet

    def start(self):
        """Bind and listen. Raises OSError if the port is in use."""
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if sys.platform != "win32":
            # Lets us restart while old connections are still in TIME_WAIT.
            # Windows allows that anyway. There, SO_REUSEADDR would instead let
            # a second server take the same port, and clients would be split.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((self.host, self.port))
            listener.listen()
        except OSError:
            listener.close()
            raise
        listener.settimeout(0.5)          # so Ctrl+C and stop() are noticed
        self._listener = listener
        self.port = listener.getsockname()[1]
        self.log.log("INFO", f"listening on {self.host}:{self.port} "
                             f"(TCP, mode {self.session.mode})")

    def serve_forever(self):
        """Accept loop. Each connection gets its own ClientHandler thread."""
        threading.Thread(target=self._monitor, daemon=True, name="heartbeat-monitor").start()
        self._accept_done.clear()
        try:
            self._accept_loop()
        finally:
            self._accept_done.set()

    def _accept_loop(self):
        while not self._stopping.is_set():
            try:
                sock, address = self._listener.accept()
            except socket.timeout:
                continue
            except OSError as exc:
                if not self._stopping.is_set():
                    self.log.log("ERROR", f"accept failed: {exc}")
                continue
            self.log.log("CONN", f"TCP connection from {address[0]}:{address[1]}")
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # send small messages at once
            handler = ClientHandler(sock, address, self.session, self.log, self._forget)
            with self._handlers_lock:
                self._handlers.add(handler)
            handler.start()

    def _monitor(self):
        """Every second, drop clients that went silent and forget old identities.

        A laptop that loses its Wi-Fi can't tell us, and TCP alone may not
        notice for many minutes. That is what the heartbeat is for.
        """
        timeout = self.session.timeout
        while not self._stopping.wait(min(1, timeout / 4)):
            now = time.monotonic()
            with self._handlers_lock:
                handlers = list(self._handlers)
            for handler in handlers:
                if handler.user and now - handler.last_seen > timeout:
                    self.log.log("WARN", f"{handler.user.name} heartbeat timeout, dropped")
                    handler.abort(f"nothing received for {timeout:g} s")
            self.session.forget_expired()

    def stop(self):
        self._stopping.set()
        # Wait until the accept thread has left accept() (at most one 0.5 s
        # timeout). Closing the socket while another thread is inside accept()
        # does not stop it listening on Linux, so an immediate restart on the
        # same port would fail with "address already in use".
        self._accept_done.wait(timeout=2)
        self._listener.close()
        with self._handlers_lock:
            handlers = list(self._handlers)
        for handler in handlers:
            handler.abort("server is shutting down")
        for handler in handlers:
            handler.join(timeout=3)
        self.log.log("INFO", "server stopped")

    def _forget(self, handler):
        with self._handlers_lock:
            self._handlers.discard(handler)


def lan_addresses():
    """IPv4 addresses other laptops can use, best guess first."""
    addresses = []
    # "Connecting" a UDP socket sends nothing. It only makes the OS choose the
    # outgoing interface, whose address we then read.
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        addresses.append(probe.getsockname()[0])
    except OSError:
        pass                              # no default route, e.g. an isolated switch
    finally:
        probe.close()
    try:
        addresses += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    # Skip loopback (127.*) and self-assigned (169.254.*) addresses, and repeats.
    usable = [ip for ip in addresses if not ip.startswith(("127.", "169.254."))]
    return list(dict.fromkeys(usable))


def main():
    parser = argparse.ArgumentParser(description="Collaborative editor server")
    parser.add_argument("--host", default="0.0.0.0", help="address to bind (default: all interfaces)")
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--mode", choices=["open", "restricted"], default="open")
    parser.add_argument("--owner", metavar="NAME",
                        help="this user becomes the owner (default: whoever joins first)")
    parser.add_argument("--heartbeat", type=float, default=5, metavar="SECONDS",
                        help="how often clients send PING")
    parser.add_argument("--timeout", type=float, default=15, metavar="SECONDS",
                        help="drop clients that were silent this long")
    parser.add_argument("--quiet-hb", action="store_true", help="don't log every PING")
    parser.add_argument("--debug-faults", type=int, nargs="?", const=5, default=0, metavar="N",
                        help="for the demo: lose the ACK of every Nth edit (5 if N is left out)")
    args = parser.parse_args()
    if not 0 < args.heartbeat < args.timeout:
        parser.error("--timeout must be longer than --heartbeat, and both above 0")

    server = CollabServer(args.host, args.port, args.mode, Logger("SERVER", quiet_hb=args.quiet_hb),
                          args.heartbeat, args.timeout, debug_drop_acks=args.debug_faults,
                          owner=args.owner)
    try:
        server.start()
    except (OSError, OverflowError) as exc:
        server.log.log("ERROR", f"cannot listen on {args.host}:{args.port}: {exc}")
        return 1

    addresses = lan_addresses()
    for ip in addresses:
        server.log.log("INFO", f"clients can join with: --host {ip} --port {server.port}")
    if not addresses:
        server.log.log("WARN", "no LAN address found, is Wi-Fi connected?")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.stop()
    return 0


if __name__ == "__main__":
    exit_code = main()
    close_console()
    sys.exit(exit_code)
