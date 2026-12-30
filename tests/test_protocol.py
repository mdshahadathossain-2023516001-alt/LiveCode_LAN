"""Unit tests for framing, encoding, validation and the log format."""

import contextlib
import io
import threading
import unittest

from common import protocol
from common.logger import Logger
from common.protocol import FrameReader, MessageFactory, ProtocolError
from tests.helpers import wait_until


def lines(reader):
    result = []
    while (line := reader.next_line()) is not None:
        result.append(line)
    return result


class FramingTest(unittest.TestCase):
    def test_round_trip_with_newlines_and_unicode(self):
        message = MessageFactory("c1").make(protocol.CHAT, text='a\nb\r\n"q" \\ বাংলা 😀')
        data = protocol.encode(message)
        self.assertEqual(data.count(b"\n"), 1)      # only the terminator
        reader = FrameReader()
        reader.feed(data)
        self.assertEqual(protocol.decode(reader.next_line()), message)

    def test_message_split_into_single_bytes(self):
        reader = FrameReader()
        found = []
        for byte in b'{"a":1}\n{"b":2}\n':
            reader.feed(bytes([byte]))
            found += lines(reader)
        self.assertEqual(found, [b'{"a":1}', b'{"b":2}'])

    def test_several_messages_and_a_half_in_one_chunk(self):
        reader = FrameReader()
        reader.feed(b"one\ntwo\nthr")
        self.assertEqual(lines(reader), [b"one", b"two"])
        reader.feed(b"ee\n")
        self.assertEqual(lines(reader), [b"three"])

    def test_line_length_limit(self):
        reader = FrameReader(max_line=10)
        reader.feed(b"x" * 10 + b"\n")
        self.assertEqual(reader.next_line(), b"x" * 10)     # exactly at the limit
        for data in (b"x" * 11, b"x" * 11 + b"\n"):         # with and without terminator
            reader = FrameReader(max_line=10)
            reader.feed(data)
            with self.assertRaises(ProtocolError) as caught:
                reader.next_line()
            self.assertEqual(caught.exception.code, "BAD_FRAME")


class ValidationTest(unittest.TestCase):
    def check(self, message, code):
        with self.assertRaises(ProtocolError) as caught:
            protocol.validate_client_message(message)
        self.assertEqual(caught.exception.code, code)

    def test_decode_rejects_garbage(self):
        for line in (b"", b"hello", b"{", b"\xff\xfe", b"[1,2]", b"5", b"[" * 200_000):
            with self.assertRaises(ProtocolError) as caught:
                protocol.decode(line)
            self.assertEqual(caught.exception.code, "BAD_JSON")

    def test_valid_messages_pass(self):
        make = MessageFactory("c1").make
        protocol.validate_client_message(make(protocol.HELLO, name="Riyad"))
        protocol.validate_client_message(make(protocol.CHAT, text="hi"))
        protocol.validate_client_message(make(protocol.BYE))

    def test_invalid_messages(self):
        self.check({"type": "CHAT", "ts": 1, "text": "x"}, "BAD_FIELD")                 # no msgId
        self.check({"type": "CHAT", "msgId": 5, "ts": 1, "text": "x"}, "BAD_FIELD")
        self.check({"type": "CHAT", "msgId": "a-1", "text": "x"}, "BAD_FIELD")          # no ts
        self.check({"type": "CHAT", "msgId": "a-1", "ts": 1}, "BAD_FIELD")              # no text
        self.check({"type": "CHAT", "msgId": "a-1", "ts": 1, "text": 7}, "BAD_FIELD")
        self.check({"type": "NOPE", "msgId": "a-1", "ts": 1}, "UNKNOWN_TYPE")
        self.check({"type": ["CHAT"], "msgId": "a-1", "ts": 1}, "UNKNOWN_TYPE")
        self.check({"type": "CHAT", "msgId": "a-1", "ts": 1,
                    "text": "x" * (protocol.MAX_TEXT + 1)}, "TOO_LARGE")

    def test_names(self):
        self.assertEqual(protocol.clean_name("  Riyad "), "Riyad")
        for bad in ("", "   ", "a\nb", "x" * 33):
            with self.assertRaises(ProtocolError):
                protocol.clean_name(bad)

    def test_message_ids_are_unique_across_threads(self):
        factory, ids = MessageFactory("c1"), []
        threads = [threading.Thread(
            target=lambda: ids.extend(factory.make("X")["msgId"] for _ in range(500)))
            for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(ids)), 4000)


class LoggerTest(unittest.TestCase):
    def test_format(self):
        out = io.StringIO()
        Logger("CLIENT Riyad", out).log("OP", "hello")
        self.assertRegex(out.getvalue(), r"^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}\] "
                                         r"\[CLIENT Riyad\] \[OP   \] hello\n$")

    def test_paused_console_does_not_block_the_program(self):
        """One click into a Windows console pauses its output. Only the log may wait."""
        resume = threading.Event()

        class PausedConsole(io.StringIO):
            def write(self, text):
                resume.wait(10)
                return super().write(text)

        console = PausedConsole()
        with contextlib.redirect_stdout(console):
            worker = threading.Thread(target=lambda: [Logger("X").log("INFO", str(n))
                                                      for n in range(100)], daemon=True)
            worker.start()
            worker.join(timeout=2)
            blocked = worker.is_alive()
            resume.set()
            worker.join()
            wait_until(lambda: console.getvalue().count("\n") == 100)
        self.assertFalse(blocked, "log() waited for the console")
        numbers = [line.split()[-1] for line in console.getvalue().splitlines()]
        self.assertEqual(numbers, [str(n) for n in range(100)])           # nothing lost, in order

    def test_console_that_cannot_show_a_character(self):
        raw = io.BytesIO()
        console = io.TextIOWrapper(raw, encoding="cp1252")
        Logger("SERVER", console).log("INFO", "নাম")
        self.assertIn(b"\\u09a8", raw.getvalue())


if __name__ == "__main__":
    unittest.main()
