"""Timestamped console logger shared by server and client.

Line format:
[2026-12-29 16:20:05.123] [SERVER] [INFO ] text

Printing can block: one click into a Windows console pauses its output until a
key is pressed. If the network threads printed for themselves, that click would
freeze the server for everybody. So they only put lines on a queue, and one
separate thread prints them.
"""

import queue
import sys
import threading
import time

_lines = queue.Queue()


def show(line):
    """Print a line on the console, in order with the log. Never blocks."""
    _lines.put(line)


def close_console():
    """Print what is waiting, then stop. Call it as the last thing in a program:
    Python crashes on exit if a background thread is printing at that moment."""
    _lines.put(None)
    _printer.join(timeout=2)


def _print_loop():
    while (line := _lines.get()) is not None:
        try:
            _write(line, sys.stdout)
        except (OSError, ValueError):
            pass                          # the console is gone, there is nobody to tell


def _write(line, stream):
    try:
        print(line, file=stream, flush=True)
    except UnicodeEncodeError:
        # Some Windows consoles can't show every character (e.g. Bangla).
        print(line.encode("ascii", "backslashreplace").decode("ascii"), file=stream, flush=True)


_printer = threading.Thread(target=_print_loop, daemon=True, name="console")
_printer.start()


class Logger:
    def __init__(self, source, stream=None, quiet_hb=False):
        self.source = source              # "SERVER" or "CLIENT <name>"
        self._stream = stream             # None = the console; tests pass a StringIO
        self._stream_lock = threading.Lock()  # lines of different threads must not mix
        self._quiet_hb = quiet_hb         # hide PING/PONG lines; timeouts are WARN, so still shown
        self.on_line = None               # the GUI sets this: called with every line as well.
                                          # It runs in the thread that logs and must not block

    def log(self, tag, text):
        """Tags: INFO CONN OP ACK RETRY SYNC PERM HB WARN ERROR."""
        if tag == "HB" and self._quiet_hb:
            return
        now = time.time()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        millis = int(now * 1000) % 1000
        line = f"[{stamp}.{millis:03d}] [{self.source}] [{tag:<5}] {text}"
        if self._stream is None:
            show(line)
        else:
            with self._stream_lock:
                _write(line, self._stream)
        if self.on_line:
            self.on_line(line)
