"""Stress test: many bots edit one file at random, then all copies are compared.

    python -m scripts.stress --host <server LAN IP> --port 5050 --bots 5 --edits 200

Works against any running server. To stress it from several laptops at once,
give the same --file on each of them.
"""

import argparse
import random
import sys
import threading
import time
import uuid

from client.client_net import CollabClient
from common.logger import Logger, close_console

SETTLE_TIMEOUT = 60          # seconds to wait for all copies to become identical


class _NoOutput:
    """A log stream that drops everything. Used unless --verbose is given."""

    def write(self, text):
        pass

    def flush(self):
        pass


def start_bot(host, port, name, verbose, faults=False):
    stream = None if verbose else _NoOutput()
    bot = CollabClient(host, port, name, logger=Logger(f"CLIENT {name}", stream, quiet_hb=True),
                       debug_faults=faults)
    bot.connect()
    return bot


def open_file(bot, file):
    bot.open_file(file)
    deadline = time.monotonic() + 5
    while not bot.is_open(file):
        if time.monotonic() > deadline:
            raise ConnectionError(f"{file} could not be opened")
        time.sleep(0.01)


def edit_randomly(bot, file, edits, faults):
    done = 0
    while done < edits:
        length = len(bot.get_text(file))
        try:
            if length and random.random() < 0.45:
                pos = random.randrange(length)
                bot.delete(file, pos, random.randint(1, min(5, length - pos)))
            else:
                text = "".join(random.choices("abc xyz\n", k=random.randint(1, 5)))
                bot.insert(file, random.randint(0, length), text)
        except ValueError:
            continue                      # someone deleted that part a moment ago, pick again
        done += 1
        if faults and random.random() < 0.01:
            bot.inject_fault("kill")
        time.sleep(random.uniform(0, 0.01))


def all_copies_match(host, port, bots, file, verbose):
    """Wait for the bots to agree, then compare with a fresh copy from the server.
    Returns the text, or None if the copies stay different."""
    deadline = time.monotonic() + SETTLE_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(0.2)
        if not all(bot.is_settled(file) for bot in bots):
            continue
        texts = {bot.get_text(file) for bot in bots}
        if len(texts) > 1:
            continue
        checker = start_bot(host, port, f"check-{uuid.uuid4().hex[:6]}", verbose)
        try:
            open_file(checker, file)
            if texts == {checker.get_text(file)}:
                return texts.pop()        # otherwise another laptop is still typing
        finally:
            checker.close()
    return None


def run(host, port, bot_count, edits, file=None, faults=False, verbose=False):
    """Returns True if every copy ends up identical."""
    run_id = uuid.uuid4().hex[:4]         # so bots on several laptops have different names
    file = file or f"stress-{run_id}.txt"
    bots = []
    try:
        for number in range(bot_count):
            bots.append(start_bot(host, port, f"bot{number + 1}-{run_id}", verbose, faults))
        if any(bot.role == "VIEWER" for bot in bots):
            print("The bots may not edit. Set the server to open mode first (mode open).")
            return False
        if file not in bots[0].files:
            bots[0].create_file(file)     # refused if another laptop was faster, which is fine
        for bot in bots:
            open_file(bot, file)

        print(f"{bot_count} bots, {edits} edits each, on {file} at {host}:{port} ...")
        start = time.monotonic()
        threads = [threading.Thread(target=edit_randomly, args=(bot, file, edits, faults))
                   for bot in bots]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        text = all_copies_match(host, port, bots, file, verbose)
        seconds = time.monotonic() - start
    finally:
        for bot in bots:
            bot.close()

    if text is None:
        print(f"FAILED: the copies are still different after {SETTLE_TIMEOUT} s")
        return False
    print(f"OK: all {bot_count} copies and the server's are identical "
          f"({len(text)} characters, {bot_count * edits} edits, {seconds:.1f} s)")
    return True


def main():
    parser = argparse.ArgumentParser(description="Stress test for the collaborative editor")
    parser.add_argument("--host", required=True, help="server's LAN IP (the server prints it)")
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--bots", type=int, default=5)
    parser.add_argument("--edits", type=int, default=200, help="edits per bot")
    parser.add_argument("--file", help="file to edit (default: a new one for every run)")
    parser.add_argument("--faults", action="store_true",
                        help="also cut the bots' connections at random")
    parser.add_argument("--verbose", action="store_true", help="show the bots' logs")
    args = parser.parse_args()
    if args.bots < 1 or args.edits < 1:
        parser.error("--bots and --edits must be at least 1")
    try:
        ok = run(args.host, args.port, args.bots, args.edits, args.file, args.faults, args.verbose)
    except ConnectionError as exc:
        print(f"FAILED: {exc}")
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    exit_code = main()
    close_console()
    sys.exit(exit_code)
