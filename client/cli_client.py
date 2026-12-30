"""Headless test client: type commands in the terminal.

    python -m client.cli_client --host <server LAN IP> --port 5050 --name Riyad
"""

import argparse
import sys
import time

from client.client_net import FAULTS, CollabClient
from common.logger import Logger, close_console, show

HELP = """commands:
  open <file>           open a file (main.py exists from the start)
  ins <pos> <text>      insert text, \\n means a new line
  del <pos> <length>    delete characters
  show                  print the open file
  cur <pos>             tell the others where your cursor is
  new <file> | files    create a file, list the files
  req                   as a viewer: ask the owner for edit rights
  grant | deny | revoke <user>       owner only
  mode open | restricted             owner only: role of users who join later
  say <text> | users | help | quit
  fault <kind>          only with --debug-faults: skip-op, stop-ping or kill"""


def run_command(client, command, rest, current_file):
    """Run one command. Returns the name of the open file."""
    if command == "open" and rest:
        client.open_file(rest)
        deadline = time.monotonic() + 3
        while not client.is_open(rest) and time.monotonic() < deadline:
            time.sleep(0.02)
        return rest if client.is_open(rest) else current_file
    if command == "ins":
        pos, _, text = rest.partition(" ")
        client.insert(current_file, int(pos), text.replace("\\n", "\n"))
    elif command == "del":
        pos, _, length = rest.partition(" ")
        client.delete(current_file, int(pos), int(length))
    elif command == "show":
        show(f"--- {current_file} ---\n{client.get_text(current_file)}\n---")
    elif command == "cur" and current_file:
        client.move_cursor(current_file, int(rest))
    elif command == "new" and rest:
        client.create_file(rest)
    elif command == "files":
        show("  " + ", ".join(client.files))
    elif command == "req":
        client.request_edit()
    elif command == "grant" and rest:
        client.grant(rest)
    elif command == "deny" and rest:
        client.deny(rest)
    elif command == "revoke" and rest:
        client.revoke(rest)
    elif command == "mode" and rest:
        client.set_mode(rest)
    elif command == "say" and rest:
        client.send_chat(rest)
    elif command == "fault":
        client.inject_fault(rest)
    elif command == "users":
        for user in client.users():
            show(f"  {user['user']} ({user['role']})")
    elif command:
        show(HELP)
    return current_file


def on_event(kind, data):
    """The client logs everything else already."""
    if kind == "cursor":
        show(f"  {data['user']} is at position {data['pos']} in {data['file']}")


def main():
    parser = argparse.ArgumentParser(description="Collaborative editor test client")
    parser.add_argument("--host", required=True, help="server's LAN IP (the server prints it)")
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--name", required=True)
    parser.add_argument("--quiet-hb", action="store_true", help="don't log every PONG")
    parser.add_argument("--debug-faults", action="store_true",
                        help=f"for the demo: allow the fault command ({', '.join(FAULTS)})")
    args = parser.parse_args()

    client = CollabClient(args.host, args.port, args.name, on_event,
                          logger=Logger(f"CLIENT {args.name}", quiet_hb=args.quiet_hb),
                          debug_faults=args.debug_faults)
    try:
        client.connect()
    except ConnectionError as exc:
        show(f"Could not join: {exc}")
        return 1

    show(HELP)
    current_file = None
    try:
        for line in sys.stdin:
            command, _, rest = line.strip("\r\n").partition(" ")
            if command == "quit":
                break
            if client.state == "lost":
                show("Not connected any more. Start the client again to rejoin.")
                return 1
            try:
                current_file = run_command(client, command, rest, current_file)
            except (ValueError, PermissionError) as exc:  # bad position, file not open, viewer...
                show(f"Can't do that: {exc}")
    except KeyboardInterrupt:
        pass
    client.close()
    return 0


if __name__ == "__main__":
    exit_code = main()
    close_console()
    sys.exit(exit_code)
