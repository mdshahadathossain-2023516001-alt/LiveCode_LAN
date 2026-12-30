# LAN Collaborative Code Editor

CSE-3101 Computer Networks lab project. 3–5 people on different laptops edit the
same files at the same time over Wi-Fi or LAN. One server holds the official copy
of every file. It uses plain TCP sockets and threads from the Python standard
library, with no frameworks and nothing to install except Python.

There is an editor window (Tkinter) and a command-line client. Both use the same
networking code, `client/client_net.py`, and can be in one session together.

| # | Requirement | Where to look |
|---|---|---|
| R1 | Real TCP sockets, no frameworks | `server/server.py`, `client/client_net.py` |
| R2 | Real network, configurable IP and port | `--host` and `--port` on every program |
| R3 | 3–5+ clients at once, non-blocking | `server/client_handler.py`: a reader and a writer thread per client |
| R4 | Application-level protocol | `common/protocol.py`, [Protocol](#protocol) |
| R5 | Reliability and control | [Reliability](#reliability), [Conflict handling](#conflict-handling) |
| R6 | Timestamped logs on both sides | `common/logger.py` |

## Run it

You need Python 3.10 or newer on every laptop. Check with `python --version`. If
Windows doesn't find `python`, use `py` instead in all commands.

Copy this folder to every laptop, open a terminal **inside the `collab-editor`
folder** and run everything from there.

**1. Start the server on one laptop**

```
python -m server.server --port 5050 --quiet-hb
```

It prints the address the others need:

```
[...] [SERVER] [INFO ] clients can join with: --host 192.168.0.105 --port 5050
```

**2. Join from each laptop**, with the server's address and your own name. The
server laptop can join too, in a second terminal.

```
python -m gui.app --host 192.168.0.105 --port 5050 --name Riyad --quiet-hb
```

Without `--host` and `--name` the window asks for them. The terminal shows the network
log, and the window does too with *View > Show network log* (the last 200 lines).

**3. Edit together.**

- **Files** are on the left. The menu *File* adds a file from your computer, or saves a
  copy of the shared one to it (Ctrl+S).
- **People** are on the right, in the color of their cursor. The first one to join is the
  owner and can stop or allow editing for each person, with the buttons or a right-click on
  the name. Who may only read sees a grey page with the label *Read only*.
- **New text from others** is highlighted in their color for about a second.
- **The status bar** shows the connection, the version of the file, your role, and the
  round-trip time (rtt) of the last `PING`. The first one comes after 5 seconds.
- **Undo** (Ctrl+Z) only takes back your own changes, never those of others.
- **The bar at the top** appears when the connection is lost or someone asks to edit. You
  can keep typing without a connection. It is sent when you are back.

Stop the server with Ctrl+C. **Files are kept in its memory only, so save a copy first.**

### Command-line client

It shows the protocol at work without the window:

```
python -m client.cli_client --host 192.168.0.105 --port 5050 --name Riyad --quiet-hb
```

Type `open main.py` on every client, then for example `ins 0 hello` on one and `show` on another.

| Command | Meaning |
|---|---|
| `open <file>` | open a file; `main.py` exists from the start |
| `ins <pos> <text>` | insert text at a position (0 = start), `\n` means a new line |
| `del <pos> <length>` | delete characters |
| `show` | print the open file |
| `cur <pos>` | show the others where your cursor is |
| `new <file>`, `files` | create a file, list the files |
| `users`, `say <text>` | who is online, send a chat message |
| `req` | viewer: ask the owner for edit rights |
| `grant <user>`, `deny <user>`, `revoke <user>` | owner only |
| `mode open`, `mode restricted` | owner only: role of users who join later |
| `fault <kind>` | only with `--debug-faults`: `kill`, `skip-op` or `stop-ping` |
| `quit` | leave |

### If a client can't connect

1. **Same network?** Both laptops must be on the same Wi-Fi, not a guest network.
2. **Right address?** Use the one the server prints now. It can change every day.
3. **Firewall.** The first time, Windows asks whether Python may use the network:
   choose *Allow*, also for public networks. If you chose *Cancel* earlier, Windows
   created rules that block Python. Open *Windows Defender Firewall with Advanced
   Security → Inbound Rules* and delete the red entries for Python. You can also
   allow the port, in PowerShell started as administrator on the server laptop:

   ```powershell
   New-NetFirewallRule -DisplayName "Collab editor" -Direction Inbound -Protocol TCP -LocalPort 5050 -Action Allow
   ```

   Or set the Wi-Fi to *Private* in *Settings → Network & internet → Wi-Fi →
   Properties* and allow Python for private networks.
4. **Test it** from the client laptop. `TcpTestSucceeded` should be `True`:

   ```powershell
   Test-NetConnection 192.168.0.105 -Port 5050
   ```
5. **Still nothing?** Some campus and café networks don't let laptops talk to each
   other. Turn on a phone hotspot and connect all laptops to it.

### Server options

| Option | Default | Meaning |
|---|---|---|
| `--host` | `0.0.0.0` | address to listen on, `0.0.0.0` = all network interfaces |
| `--port` | `5050` | TCP port |
| `--mode` | `open` | `open`: new users can edit. `restricted`: they can only read |
| `--owner NAME` | first to join | who becomes the owner |
| `--heartbeat` | `5` | seconds between `PING`s |
| `--timeout` | `15` | seconds of silence before a client is dropped |
| `--quiet-hb` | off | hide `PING`/`PONG` lines (clients have this too) |
| `--debug-faults [N]` | off | lose the `ACK` of every Nth edit on purpose (5th without N) |

## Demo checklist

Start the server with a shorter timeout, so step 4 fits into 10 seconds:

```
python -m server.server --port 5050 --timeout 8 --quiet-hb --debug-faults
```

Start the clients with the faults enabled. In the window they are in the menu *Faults
(demo)*, in the command-line client they are commands:

```
python -m gui.app --host 192.168.0.105 --port 5050 --name Karim --quiet-hb --debug-faults
python -m client.cli_client --host 192.168.0.105 --port 5050 --name Karim --quiet-hb --debug-faults
```

The steps give the commands. In the window, type and click instead.

1. **Join from 3–4 laptops** (R1, R2, R3). The server log shows every IP address.
2. **Type at the same spot at the same time** (R3, R5): everybody types
   `ins 0 <own name>` and presses Enter on "three, two, one". `show` prints the same
   text everywhere. Look for `transformed 1x` or more in the server log.
3. **Lost ACK** (R5): keep inserting until the server logs `ACK ... dropped on
   purpose`. Three seconds later the client sends the edit again, and the server
   logs `duplicate ... ignored`.
4. **Pull a laptop's Wi-Fi for 10 seconds** (R5): the server logs
   `heartbeat timeout, dropped`, the client reconnects by itself and logs
   `caught up`. What was typed meanwhile is kept. Without touching the Wi-Fi:
   `fault kill`, `fault stop-ping`.
5. **Missed operation** (R5): `fault skip-op` on one client, then two edits from
   another. The first client logs `missed an operation` and `caught up`.
6. **Permissions** (R5): the owner types `mode restricted`. A new user joins and can't
   edit, types `req`, and the owner types `grant <name>`.
7. **Point at the timestamps** on both sides throughout (R6). In the window, open
   *View > Show network log* for this.

In the classic Windows console, clicking into the window starts selecting text and
**pauses the log**. The programs keep working; press Esc and the log catches up.

## Protocol

TCP. Each message is one line of UTF-8 JSON ending in `\n`:

```json
{"type": "INSERT", "msgId": "c1-17", "ts": 1767000000.123, "file": "main.py", "baseVersion": 41, "pos": 120, "text": "hello"}
```

TCP is a stream of bytes, so one `recv()` can return half a message or several. The
receiver collects bytes and cuts them at `\n`. JSON writes a newline inside code as
`\n` (two characters), so a real newline byte only ever ends a message.

`msgId` is unique per sender, `ts` is the sender's clock. A client line over 1 MB ends
the connection, one text may have 64K characters and one file 500,000.

### Client → server

| type | fields | meaning | answer |
|---|---|---|---|
| `HELLO` | `name`, `token?` | join; with `token`: reconnect | `WELCOME` or `ERROR` |
| `OPEN_FILE` | `file`, `sinceVersion?` | subscribe to a file | `ACK`, `SNAPSHOT` |
| `SYNC_REQ` | `file`, `sinceVersion?` | our copy is out of step, send it again | `ACK`, `SNAPSHOT` |
| `CREATE_FILE` | `file` | create an empty file (editors) | `ACK`, `FILE_CREATED` |
| `INSERT` | `file`, `baseVersion`, `pos`, `text` | insert text (editors) | `ACK` |
| `DELETE` | `file`, `baseVersion`, `pos`, `length` | delete a range (editors) | `ACK` |
| `CURSOR` | `file`, `pos` | cursor position | none |
| `REQUEST_EDIT` | – | viewer asks for edit rights | `ACK` |
| `GRANT`, `DENY`, `REVOKE` | `user` | owner only | `ACK` |
| `MODE` | `mode` | `open` or `restricted`, owner only | `ACK` |
| `CHAT` | `text` | message to everyone | `ACK` |
| `PING` | – | heartbeat | `PONG` |
| `BYE` | – | leave for good | none |

Every `ACK` can also be a `NACK`.

### Server → client

| type | fields | meaning |
|---|---|---|
| `WELCOME` | `clientId`, `token`, `role`, `mode`, `owner`, `users[]`, `files[]`, `serverId`, `resumed`, `heartbeat`, `timeout` | join accepted |
| `SNAPSHOT` | `file`, `version`, `content`, `missed` | the whole file; `missed` = operations since `sinceVersion`, or `null` |
| `ACK` | `ackOf`, for edits also `file`, `version`, `opId`, `ops[]` | accepted; `ops` = the edit as it was applied |
| `NACK` | `ackOf`, `reason`, `detail` | refused |
| `OP` | `file`, `version`, `op` (`type`, `pos`, `text` or `length`, `user`, `opId`) | someone's edit, to be applied |
| `CURSOR` | `file`, `user`, `pos` | someone's cursor |
| `USER_JOINED` | `clientId`, `user`, `role` | |
| `USER_LEFT` | `user`, `role` | |
| `ROLE` | `user`, `role` | role changed |
| `MODE` | `mode` | mode changed |
| `EDIT_REQUEST` | `user` | to the owner: this viewer wants to edit |
| `EDIT_DENIED` | – | to the viewer: the owner said no |
| `FILE_CREATED` | `file`, `user` | |
| `CHAT` | `user`, `text` | |
| `PONG` | `ackOf` | |
| `ERROR` | `code`, `detail` | not about one particular message |

`NACK` reasons: `NOT_ALLOWED`, `NOT_OPEN`, `UNKNOWN_FILE`, `BAD_RANGE`, `BAD_VERSION`,
`DOC_FULL`, `BAD_NAME`, `FILE_EXISTS`, `TOO_MANY_FILES`, `UNKNOWN_USER`, `NO_REQUEST`,
`ALREADY_EDITOR`, `ALREADY_JOINED`, `BAD_FIELD`, `TOO_LARGE`, `UNKNOWN_TYPE`.
`ERROR` codes: `BAD_JSON`, `BAD_FRAME`, `BAD_NAME`, `NAME_TAKEN`, `NOT_JOINED`,
`HELLO_TIMEOUT`, and `BAD_FIELD`, `UNKNOWN_TYPE` or `TOO_LARGE` for a message without a
usable `msgId` or sent before joining.

## Conflict handling

Operational Transformation (`common/ot.py`). Every file has a version number, and every
applied edit raises it by one.

A client applies its own edit at once and sends it with `baseVersion`, the version it was
made on. If others were faster, the server adjusts the edit to everything that happened
since then:

> The text is `abcd`. A inserts `X` at 1, B deletes the `d` at 3, both at version 5.
> A's edit arrives first: version 6 is `aXbcd`. B meant the `d`, which is at 4 now, so
> the server deletes at 4. Everybody ends with `aXbc`.

- The server applies edits one at a time per file, under that file's lock. This gives one
  order for everybody.
- A client sends one edit at a time and collects further typing until the `ACK`. Edits
  from others are adjusted to what it hasn't sent yet.
- **Same position:** the user whose name sorts first goes first.
- **Insert inside a range that someone deletes:** the delete is split in two, around the
  inserted text. The typing survives, and the edit takes two versions.
- **Two deletes that overlap:** the common part is deleted only once.

## Reliability

TCP already delivers bytes in order while a connection lasts. These mechanisms cover what
TCP doesn't: lost connections, silent peers and requests whose answer never came.

| Mechanism | How | Log tag |
|---|---|---|
| Acknowledgement and retransmission | no answer in 3 s: send again, up to 3 times, then reconnect | `ACK`, `RETRY` |
| Duplicate detection | the server remembers its last 1000 answers per user. A repeated `msgId` gets the same answer and is not applied again | `RETRY` |
| Gap detection | an operation with an unexpected version number triggers `SYNC_REQ` | `SYNC` |
| Heartbeat | `PING` every 5 s, both sides give up after 15 s of silence | `HB`, `WARN` |
| Reconnect | after 1, 2, 4, 8 ... 30 s, with the `token`. The server keeps name and role for 60 s | `CONN`, `RETRY` |
| Recovery | `SNAPSHOT` includes the missed operations, so typing done while offline is kept | `SYNC` |
| Access control | the server checks the role on every message | `PERM` |
| Slow clients | every client has its own queue and writer thread; one that lets 1000 messages pile up is dropped | `CONN` |

Offline typing is lost, with a warning in the log, only if the server was restarted or if
the client missed more than 5000 operations or 200,000 characters.

**Roles.** The first user is `OWNER`. Others are `EDITOR` in open mode and `VIEWER` in
restricted mode. Changing the mode doesn't change the role of anyone who is here already.
When the owner quits, or is gone for 60 s, the longest-connected editor takes over (a
viewer, if there is no editor).

**Known limits.** After a crash, a name stays reserved for up to 60 s; `quit` frees it at
once. There are no passwords and no encryption, so use it on networks you trust.

## Tests

All 139 tests, two to three minutes. A few windows open for a moment:

```
python -m unittest
```

| Module | Checks |
|---|---|
| `tests.test_protocol` | framing, validation, log format |
| `tests.test_connection` | joining, broadcast, bad input, slow clients |
| `tests.test_ot` | transform rules, 800 simulated sessions |
| `tests.test_convergence` | 3–5 real clients, 200 random edits each, 20 runs |
| `tests.test_reliability` | lost ACKs, gaps, silence, reconnects, random faults |
| `tests.test_permissions` | roles, requests, modes, hand-over, files, cursors |
| `tests.test_stress` | the stress script |
| `tests.test_gui` | real windows and a real server: random edits, undo, cursors, roles, log panel |

Run one with for example `python -m unittest -v tests.test_ot`.

**Stress test** against a running server, from any laptop. Bots edit a new file at random,
then all copies are compared with the server's:

```
python -m scripts.stress --host 192.168.0.105 --port 5050 --bots 5 --edits 200
```

Add `--faults` to cut the bots' connections at random. To run it from several laptops at
the same time, add the same `--file shared.txt` on each.

## Project structure

```
common/protocol.py          message types, framing, validation
common/ot.py                edits and transform rules
common/logger.py            timestamped log
server/server.py            command line, accept loop, heartbeat monitor
server/client_handler.py    reader and writer thread for one client
server/session.py           users, roles, mode, reconnects, committing edits
server/document.py          text, version and history of one file
client/client_net.py        networking core, used by both clients
client/client_document.py   the client's copy of a file and its unsent edits
client/cli_client.py        command-line client
gui/app.py                  the window: joining, files, people, chat, messages
gui/editor.py               text of one file, line numbers, cursors of the others
gui/log_panel.py            the network log in the window
gui/undo.py                 undo that leaves the changes of others alone
gui/highlight.py            colors for Python code
scripts/stress.py           stress test
```

**Threads on the server:** the accept loop (main thread), the heartbeat monitor, a
reader and a writer per client, and one that prints the log, so a paused console can't
hold up the network. **Locks** are always taken in this order, which rules out
deadlocks: user (one message at a time per user), session (users, roles, mode), document
(text, version, history).

## How the window works

**Threads.** Tkinter may only be used from the main thread, but network events arrive on
other threads. Those only put events on a `queue.Queue`. The main thread empties it every
25 ms (`_poll` in `gui/app.py`). Log lines take the same way: the logger calls `on_line`
for each one, and that puts it on the queue.

**A key press.** The editor gives every change to the networking core first and shows it
only if the core accepts it. That's why a viewer can't type, and why the window always
shows what the core has.

**Two copies of the text.** The networking core applies an edit from someone else at once,
the window up to 25 ms later. A key pressed in between has a position in the *older* text.
So the core remembers which operations the window hasn't shown yet (`unseen` in
`client/client_document.py`) and transforms the key press against them. These are the same
rules that the server uses for two concurrent edits.

**Undo.** For each of our own edits the window keeps the opposite edit, and transforms it
against everything the others do afterwards.
