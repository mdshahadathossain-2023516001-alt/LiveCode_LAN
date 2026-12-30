"""The collaborative editor window.

    python -m gui.app
    python -m gui.app --host <server LAN IP> --port 5050 --name Riyad

Tkinter may only be used from the main thread, but the network core reports
events from its own threads. So those only put events on a queue, and the main
thread empties it every few milliseconds (_poll).
"""

import argparse
import ctypes
import gc
import pathlib
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from client.client_net import FAULTS, CollabClient
from common import protocol
from common.logger import Logger, close_console
from gui.editor import Editor, code_font
from gui.log_panel import LogPanel

POLL_MS = 25
STATUS_MS = 250
MESSAGE_MS = 6000            # how long a short message stays

# Dark enough for white text on them. The clientId decides, so a person has the
# same color on every laptop.
USER_COLORS = ("#c0392b", "#1f6fb2", "#1d7a46", "#8e44ad", "#b35900", "#00757f", "#a3195b", "#5b5b9d")

NOTICE_COLORS = {"info": "#e4eefb", "request": "#fff1cc", "problem": "#fde3df"}

ERRORS = {
    "FILE_EXISTS": "A file with that name exists already.",
    "BAD_NAME": "That file name can't be used. Use a plain name such as util.py.",
    "TOO_MANY_FILES": "This session can't have more files.",
    "DOC_FULL": "The file is too long now, so your last change was undone.",
    "NOT_ALLOWED": "You can't do that with your current role.",
    "NO_REQUEST": "That request was answered already.",
    "UNKNOWN_USER": "That person is no longer here.",
}
ROLES = {"OWNER": "owner", "EDITOR": "can edit", "VIEWER": "read only"}


class JoinScreen(ttk.Frame):
    def __init__(self, parent, host, port, name, on_join):
        super().__init__(parent, padding=32)
        self._on_join = on_join
        form = ttk.Frame(self)
        form.place(relx=0.5, rely=0.45, anchor="center")
        ttk.Label(form, text="Join a session", font=("TkDefaultFont", 16)).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 16))

        self._fields = {}
        for row, (key, label, value) in enumerate(
                [("name", "Your name", name), ("host", "Server address", host),
                 ("port", "Port", port)], start=1):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=4)
            entry = ttk.Entry(form, width=30)
            entry.insert(0, value or "")
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            entry.bind("<Return>", lambda event: self.submit())
            self._fields[key] = entry
        ttk.Label(form, text="The server shows its address when it starts.",
                  foreground="#5f6670").grid(row=4, column=1, sticky="w")
        self._button = ttk.Button(form, text="Join", command=self.submit)
        self._button.grid(row=5, column=1, sticky="w", pady=(16, 8))
        self._problem = ttk.Label(form, foreground="#b3261e", wraplength=340, justify="left")
        self._problem.grid(row=6, column=0, columnspan=2, sticky="w")
        empty = [entry for entry in self._fields.values() if not entry.get()]
        (empty[0] if empty else self._button).focus_set()

    def submit(self):
        if str(self._button["state"]) == "disabled":
            return
        name, host, port = (self._fields[key].get().strip() for key in ("name", "host", "port"))
        if not name or not host:
            self.show_problem("Enter your name and the server address.")
        elif not port.isdigit() or not 0 < int(port) < 65536:
            self.show_problem("The port must be a number from 1 to 65535.")
        else:
            self._button.configure(text="Joining...", state="disabled")
            self._problem.configure(text="")
            self._on_join(name, host, int(port))

    def show_problem(self, text):
        self._button.configure(text="Join", state="normal")
        self._problem.configure(text=text)


class MainScreen(ttk.Frame):
    def __init__(self, parent, client, on_rejoin, debug_faults=False):
        super().__init__(parent)
        self.client = client
        self.editors = {}                 # file -> Editor
        self.current = None               # the file that is shown
        self._wanted = None               # the file to show as soon as it is loaded
        self._imports = {}                # file -> text to put into it once it exists
        self._requests = []               # names of viewers who want to edit
        self._asked = False               # we are a viewer and have asked
        self._message = None              # (text, kind) shown for a short time
        self._message_timer = None
        self._on_rejoin = on_rejoin
        self._code = code_font(self)

        self._build(debug_faults)
        self._show_files()
        self._show_people()
        self._show_mode()
        self._show_notice()
        if client.files:
            self.show_file("main.py" if "main.py" in client.files else client.files[0])
        self._status_timer = self.after(STATUS_MS, self._update_status)
        self.bind("<Destroy>", self._on_destroy)

    def _build(self, debug_faults):
        self._build_menu(debug_faults)
        self._notice = tk.Frame(self)
        self._notice.pack(side="top", fill="x")

        status = ttk.Frame(self, padding=(10, 3))
        status.pack(side="bottom", fill="x")
        self._status = ttk.Label(status)
        self._status.pack(side="left")
        self._where = ttk.Label(status)
        self._where.pack(side="right")

        self._log_panel = LogPanel(self, self._code.actual("family"))   # shown by the View menu

        panes = ttk.PanedWindow(self, orient="horizontal")
        panes.pack(fill="both", expand=True)
        self._panes = panes

        left = ttk.Frame(panes, padding=(10, 8, 4, 8))
        ttk.Label(left, text="Files", font=("TkDefaultFont", 10, "bold")).pack(anchor="w")
        self._file_list = ttk.Treeview(left, show="tree", selectmode="browse", height=5)
        self._file_list.column("#0", width=150)
        self._file_list.pack(fill="both", expand=True, pady=6)
        self._file_list.bind("<<TreeviewSelect>>", self._on_file_selected)
        self._new_button = ttk.Button(left, text="New file...", command=self.new_file)
        self._new_button.pack(fill="x")

        self._stack = ttk.Frame(panes)    # all open editors, one is packed
        self._opening = ttk.Label(self._stack, text="Opening...", padding=20)

        right = ttk.Frame(panes, padding=(4, 8, 10, 8))
        ttk.Label(right, text="People", font=("TkDefaultFont", 10, "bold")).pack(anchor="w")
        self._people = ttk.Frame(right)
        self._people.pack(fill="x", pady=(6, 4))
        self._person_menu = tk.Menu(self, tearoff=False)
        self._mode_value = tk.BooleanVar(self)
        self._mode_box = ttk.Checkbutton(right, text="New people can edit",
                                         variable=self._mode_value, command=self._on_mode_changed)
        self._mode_label = ttk.Label(right, foreground="#5f6670")
        self._chat_title = ttk.Label(right, text="Chat", font=("TkDefaultFont", 10, "bold"))
        self._chat_title.pack(anchor="w", pady=(12, 0))
        write = ttk.Frame(right)
        write.pack(side="bottom", fill="x")
        ttk.Button(write, text="Send", width=6, command=self._send_chat).pack(side="right", padx=(6, 0))
        self._chat_entry = ttk.Entry(write)
        self._chat_entry.pack(side="left", fill="x", expand=True)
        self._chat_entry.bind("<Return>", lambda event: self._send_chat())
        self._chat = tk.Text(right, width=30, height=6, wrap="word", state="disabled", relief="flat",
                             font="TkDefaultFont", background="#ffffff", padx=6, pady=4,
                             highlightthickness=1, highlightbackground="#d5d9df")
        self._chat.pack(fill="both", expand=True, pady=6)

        panes.add(left, weight=0)
        panes.add(self._stack, weight=1)
        panes.add(right, weight=0)

    def _build_menu(self, debug_faults):
        menu = tk.Menu(self, tearoff=False)
        files = tk.Menu(menu, tearoff=False)
        files.add_command(label="New file...", command=self.new_file)
        files.add_command(label="Add a file from this computer...", command=self.add_file)
        files.add_command(label="Save a copy...", accelerator="Ctrl+S", command=self.save_copy)
        menu.add_cascade(label="File", menu=files)
        edit = tk.Menu(menu, tearoff=False)
        edit.add_command(label="Undo", accelerator="Ctrl+Z", command=lambda: self._in_editor("undo"))
        edit.add_command(label="Redo", accelerator="Ctrl+Y", command=lambda: self._in_editor("redo"))
        menu.add_cascade(label="Edit", menu=edit)
        view = tk.Menu(menu, tearoff=False)
        self._log_shown = tk.BooleanVar(self, False)
        view.add_checkbutton(label="Show network log", variable=self._log_shown,
                             command=self._on_log_toggled)
        menu.add_cascade(label="View", menu=view)
        if debug_faults:
            faults = tk.Menu(menu, tearoff=False)
            for kind in FAULTS:
                faults.add_command(label=kind, command=lambda k=kind: self.client.inject_fault(k))
            menu.add_cascade(label="Faults (demo)", menu=faults)
        window = self.winfo_toplevel()
        window.configure(menu=menu)
        window.bind("<Control-s>", lambda event: self.save_copy())

    def _on_log_toggled(self):
        if self._log_shown.get():
            self._log_panel.pack(side="bottom", fill="x", before=self._panes)
            self._log_panel.show_end()
        else:
            self._log_panel.pack_forget()

    def _in_editor(self, method):
        if self.current in self.editors:
            getattr(self.editors[self.current], method)()

    # ---- events from the network core ----

    def handle(self, kind, data):
        if kind == "log":
            self._log_panel.add(data["line"])
            return
        if kind == "text_changed":
            self._on_text_changed(data["file"])
        elif kind == "cursor":
            if data["file"] in self.editors:
                self.editors[data["file"]].pull()     # the position belongs to the newest text
                self.editors[data["file"]].show_cursor(data["user"], data["pos"])
        elif kind == "users":
            self._show_people()
            names = [user["user"] for user in data["users"]]
            for editor in self.editors.values():
                editor.keep_cursors_of(names)
        elif kind == "files":
            self._on_files(data["files"])
        elif kind == "role":
            self._on_role(data["user"], data["role"])
        elif kind == "mode":
            self._show_mode()
        elif kind == "edit_request":
            if data["user"] not in self._requests:
                self._requests.append(data["user"])
        elif kind == "edit_denied":
            self._asked = False
            self.show_message("The owner said no to your request for now.")
        elif kind == "chat":
            self._add_chat(data["user"], data["text"])
        elif kind == "edits_dropped":
            self.show_message(f"Some of your latest changes in {data['file']} could not be saved "
                              "and were removed.", "problem")
        elif kind == "error":
            if data["code"] in ("FILE_EXISTS", "BAD_NAME", "TOO_MANY_FILES", "NOT_ALLOWED"):
                self._imports.clear()     # the new file was refused
            if data["code"] == "UNKNOWN_FILE" and self._wanted:
                self._wanted = None
            self.show_message(ERRORS.get(data["code"], data["detail"]), "problem")
        self._show_notice()

    def _on_text_changed(self, file):
        if file in self.editors:
            self.editors[file].pull()
        elif self.client.is_open(file):
            editor = Editor(self._stack, self.client, file, self.color_of, self._on_refused, self._code)
            self.editors[file] = editor
            new_text = self._imports.pop(file, "")
            if new_text and not editor.content:    # never into a file somebody else made
                editor.text.insert("1.0", new_text)
                editor.text.mark_set("insert", "1.0")
            if self._wanted == file:
                self.show_file(file)

    def _on_role(self, user, role):
        if role != "VIEWER" and user in self._requests:
            self._requests.remove(user)
        if user == self.client.name:
            self._asked = self._asked and role == "VIEWER"
            for editor in self.editors.values():
                editor.show_role()
        self._show_people()
        self._show_mode()

    def color_of(self, name):
        for user in self.client.users():
            if user["user"] == name:
                return USER_COLORS[(int(user["clientId"][1:]) - 1) % len(USER_COLORS)]
        return "#5f6670"

    # ---- files ----

    def _on_files(self, files):
        self._show_files()
        for file in self._imports:
            if file in files and file not in self.editors:
                self._select(file)
        gone = [file for file in self.editors if file not in files]
        if gone:                          # the server was restarted
            self.show_message(f"{', '.join(gone)} no longer exists on the server. "
                              "You can still save a copy.", "problem")

    def _show_files(self):
        shown = self._file_list.get_children()
        names = sorted(set(self.client.files) | set(self.editors))
        if list(shown) != names:
            self._file_list.delete(*shown)
            for name in names:
                self._file_list.insert("", "end", iid=name, text=name)
            if self.current in names:
                self._file_list.selection_set(self.current)

    def _on_file_selected(self, event):
        selected = self._file_list.selection()
        if selected and selected[0] != self.current:
            self.show_file(selected[0])

    def _select(self, file):
        """Also shows the file, through _on_file_selected."""
        if self._file_list.exists(file):
            self._file_list.selection_set(file)

    def show_file(self, file):
        if self.current in self.editors:
            self.editors[self.current].pack_forget()
        self.current = self._wanted = file
        self._select(file)
        if file in self.editors:
            self._opening.pack_forget()
            self.editors[file].pack(fill="both", expand=True)
            self.editors[file].text.focus_set()
        else:
            self._opening.pack()
            self.client.open_file(file)

    def new_file(self):
        name = simpledialog.askstring("New file", "File name, for example util.py:", parent=self)
        if name and name.strip():
            self._create(name.strip(), "")

    def add_file(self):
        path = filedialog.askopenfilename(parent=self, title="Add a file to the session")
        if not path:
            return
        try:
            text = pathlib.Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            messagebox.showerror("Add a file", f"This file can't be read as text.\n\n{exc}", parent=self)
            return
        if len(text) > protocol.MAX_DOCUMENT:
            messagebox.showerror("Add a file", "This file is too long. A shared file can have "
                                 f"{protocol.MAX_DOCUMENT:,} characters.", parent=self)
            return
        self._create(pathlib.Path(path).name, text)

    def _create(self, name, text):
        if self.client.role == "VIEWER":
            self._on_refused()
        elif name.lower() in (file.lower() for file in self.client.files):
            self.show_message(ERRORS["FILE_EXISTS"], "problem")
        else:
            try:
                protocol.check_file_name(name)
            except protocol.ProtocolError:
                self.show_message(ERRORS["BAD_NAME"], "problem")
                return
            self._imports[name] = text    # shown and filled when the server has created it
            self.client.create_file(name)

    def save_copy(self):
        editor = self.editors.get(self.current)
        if editor is None:
            return
        path = filedialog.asksaveasfilename(parent=self, title="Save a copy on this computer",
                                            initialfile=self.current)
        if not path:
            return
        try:
            pathlib.Path(path).write_text(editor.content, encoding="utf-8")
        except OSError as exc:
            messagebox.showerror("Save a copy", f"The file can't be saved.\n\n{exc}", parent=self)
            return
        self.show_message(f"Saved a copy as {pathlib.Path(path).name}.")

    # ---- people ----

    def _show_people(self):
        for child in self._people.winfo_children():
            child.destroy()
        self._people.columnconfigure(1, weight=1)
        users = sorted(self.client.users(), key=lambda user: int(user["clientId"][1:]))
        for row, user in enumerate(users):
            name, role = user["user"], user["role"]
            dot = tk.Frame(self._people, width=10, height=10, background=self.color_of(name))
            dot.grid(row=row, column=0, padx=(0, 7))
            you = " (you)" if name == self.client.name else ""
            ttk.Label(self._people, text=name + you).grid(row=row, column=1, sticky="ew", pady=3)
            if self.client.role == "OWNER" and role != "OWNER":
                if role == "VIEWER":
                    text, command = "Allow editing", self.client.grant
                else:
                    text, command = "Stop editing", self.client.revoke
                ttk.Button(self._people, text=text, command=lambda c=command, n=name: c(n)).grid(
                    row=row, column=2, sticky="e")
            else:
                ttk.Label(self._people, text=ROLES[role], foreground="#5f6670").grid(
                    row=row, column=2, sticky="e")
            if self.client.role == "OWNER" and name != self.client.name:
                for widget in self._people.grid_slaves(row=row):
                    widget.bind("<Button-3>", lambda event, n=name, r=role:
                                self._on_person_right_click(event, n, r))

    def _on_person_right_click(self, event, name, role):
        """Only bound for the owner, and not for the owner's own row."""
        menu = self._person_menu
        menu.delete(0, "end")
        menu.add_command(label="Allow editing", command=lambda: self.client.grant(name),
                         state="normal" if role == "VIEWER" else "disabled")
        menu.add_command(label="Make read-only", command=lambda: self.client.revoke(name),
                         state="normal" if role == "EDITOR" else "disabled")
        menu.tk_popup(event.x_root, event.y_root)

    def _show_mode(self):
        is_open = self.client.mode == "open"
        self._mode_value.set(is_open)
        self._mode_label.configure(text="New people can edit" if is_open else "New people can only read")
        shown, hidden = self._mode_box, self._mode_label
        if self.client.role != "OWNER":
            shown, hidden = hidden, shown
        hidden.pack_forget()
        shown.pack(anchor="w", before=self._chat_title)

    def _on_mode_changed(self):
        wanted = "open" if self._mode_value.get() else "restricted"
        self._show_mode()                 # it changes when the server has confirmed it
        self.client.set_mode(wanted)

    def _answer(self, name, allowed):
        self._requests.remove(name)
        (self.client.grant if allowed else self.client.deny)(name)
        self._show_notice()

    def _ask(self):
        self._asked = True
        self.client.request_edit()
        self._show_notice()

    def _on_refused(self):
        """A viewer tried to type."""
        self.bell()

    # ---- chat ----

    def _send_chat(self):
        text = self._chat_entry.get().strip()
        if text:
            self.client.send_chat(text[:protocol.MAX_TEXT])
            self._chat_entry.delete(0, "end")

    def _add_chat(self, name, text):
        color = self.color_of(name)
        self._chat.tag_configure(color, foreground=color)
        self._chat.configure(state="normal")
        self._chat.insert("end", "\n" if self._chat.index("end-1c") != "1.0" else "")
        self._chat.insert("end", f"{name}: ", color)
        self._chat.insert("end", text)
        self._chat.configure(state="disabled")
        self._chat.see("end")

    # ---- notice bar and status line ----

    def show_message(self, text, kind="info"):
        self._message = (text, kind)
        if self._message_timer:
            self.after_cancel(self._message_timer)
        self._message_timer = self.after(MESSAGE_MS, self._end_message)
        self._show_notice()

    def _end_message(self):
        self._message = self._message_timer = None
        self._show_notice()

    def _show_notice(self):
        """The bar shows one thing, the most important one."""
        here = [user["user"] for user in self.client.users()]
        requests = [name for name in self._requests if name in here] \
            if self.client.role == "OWNER" else []
        buttons = []
        if self.client.state == "lost":
            text, kind = "The server didn't take you back. Save a copy of your work, then join again.", "problem"
            buttons = [("Join again", self._on_rejoin)]
        elif self.client.state == "reconnecting":
            text, kind = "Connection lost. Trying to reconnect. You can keep typing, it is sent later.", "problem"
        elif requests:
            name = requests[0]
            text, kind = f"{name} wants to edit.", "request"
            buttons = [("Allow", lambda: self._answer(name, True)),
                       ("Not now", lambda: self._answer(name, False))]
        elif self._message:
            text, kind = self._message
        elif self.client.role == "VIEWER" and self._asked:
            text, kind = "You asked to edit. Waiting for the owner.", "info"
        elif self.client.role == "VIEWER":
            text, kind = "You can read along, but not edit.", "info"
            buttons = [("Ask to edit", self._ask)]
        else:
            text, kind = "", "info"

        wanted = (text, kind)
        if getattr(self, "_shown_notice", None) == wanted:
            return                        # don't replace a button that is being clicked
        self._shown_notice = wanted
        for child in self._notice.winfo_children():
            child.destroy()
        color = NOTICE_COLORS[kind]
        self._notice.configure(background=color, height=1)
        if text:
            tk.Label(self._notice, text=text, background=color, foreground="#1f2328",
                     padx=12, pady=7).pack(side="left")
            for label, command in buttons:
                ttk.Button(self._notice, text=label, command=command).pack(side="left", padx=(0, 6))

    def _update_status(self):
        self._status_timer = self.after(STATUS_MS, self._update_status)
        client, editor = self.client, self.editors.get(self.current)
        try:
            settled = editor is None or client.is_settled(self.current)
        except ValueError:                # the file is gone
            settled = False
        try:
            version = f"v{client.get_version(self.current)}"
        except ValueError:                # not loaded yet
            version = "v-"
        rtt = "-" if client.rtt_ms is None else f"{client.rtt_ms:.0f} ms"
        if not client.connected:
            state = "Offline"
        elif settled:
            state = "Everything is on the server"
        else:
            state = "Sending your changes..."
        self._status.configure(text="   |   ".join([
            state, f"{client.name} at {client.host}:{client.port}", version, client.role, f"rtt {rtt}"]))
        if editor:
            line, column = editor.line_and_column()
            self._where.configure(text=f"Line {line}, column {column}")

    def _on_destroy(self, event):
        if event.widget is self:
            self.after_cancel(self._status_timer)
            if self._message_timer:
                self.after_cancel(self._message_timer)
            self.winfo_toplevel().unbind("<Control-s>")
            # Python tells Tk when a font or variable object is freed. Free them now:
            # the garbage collector may do it later in a network thread, which would
            # then have to wait for this thread.
            self._code = self._mode_value = self._log_shown = None


class App:
    def __init__(self, root, host=None, port=5050, name=None, quiet_hb=False, debug_faults=False,
                 logger=None):
        self.root = root
        self.client = None
        self.screen = None
        self._quiet_hb = quiet_hb
        self._debug_faults = debug_faults
        self._logger = logger
        self._joining = None              # the client of the last attempt to join
        self._events = queue.Queue()      # filled by network threads, emptied by _poll
        self._defaults = (host, port, name)
        root.title("Collaborative editor")
        root.geometry("1160x700")
        root.minsize(760, 420)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.show_join()
        self._poll_timer = root.after(POLL_MS, self._poll)

    def _show(self, screen):
        if self.screen:
            self.screen.destroy()
        self.screen = screen
        screen.pack(fill="both", expand=True)

    def show_join(self):
        """Also used to join again after the connection was lost for good."""
        if self.client:
            threading.Thread(target=self.client.close, daemon=True).start()
            self.client = None
        self.root.configure(menu="")
        host, port, name = self._defaults
        self._show(JoinScreen(self.root, host, str(port), name, self.join))

    def join(self, name, host, port):
        """Connect in the background, so the window doesn't freeze meanwhile."""
        self._defaults = (host, port, name)
        logger = self._logger or Logger(f"CLIENT {name}", quiet_hb=self._quiet_hb)
        client = CollabClient(host, port, name,
                              lambda kind, data: self._events.put((client, kind, data)),
                              logger=logger, debug_faults=self._debug_faults)

        # The network threads log too, so their lines take the same way as the events.
        logger.on_line = lambda line: self._events.put((client, "log", {"line": line}))

        def connect():
            try:
                client.connect()
                self._events.put((client, "joined", {}))
            except ConnectionError as exc:
                self._events.put((client, "join_failed", {"detail": str(exc)}))
        self._joining = client
        self._early = []                  # its events that come before "joined"
        threading.Thread(target=connect, daemon=True).start()

    def _poll(self):
        self._poll_timer = self.root.after(POLL_MS, self._poll)
        while True:
            try:
                client, kind, data = self._events.get_nowait()
            except queue.Empty:
                return
            if kind == "joined":
                self.client = client
                self.root.title(f"{client.name} - Collaborative editor")
                self._show(MainScreen(self.root, client, self.show_join, self._debug_faults))
                for event in self._early:
                    self.screen.handle(*event)
            elif kind == "join_failed":
                if isinstance(self.screen, JoinScreen):
                    self.screen.show_problem(self._explain(data["detail"]))
            elif client is self.client:
                self.screen.handle(kind, data)
            elif client is self._joining:
                self._early.append((kind, data))

    @staticmethod
    def _explain(detail):
        if "NAME_TAKEN" in detail and "reserved" in detail:
            return "This name is reserved for someone who may be reconnecting. Wait a minute " \
                   "or use another name."
        if "NAME_TAKEN" in detail:
            return "Someone else is using this name. Choose another one."
        if "BAD_NAME" in detail:
            return "This name can't be used. It can have up to 32 characters."
        return "The server can't be reached. Check the address, and that both laptops are on the " \
               f"same Wi-Fi.\n\n({detail})"

    def close(self):
        self.root.withdraw()              # close() may take a moment to send the last edits
        self.root.after_cancel(self._poll_timer)
        if self.client:
            self.client.close()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description="Collaborative editor")
    parser.add_argument("--host", help="server's LAN IP (the server prints it)")
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--name")
    parser.add_argument("--quiet-hb", action="store_true", help="don't log every PONG")
    parser.add_argument("--debug-faults", action="store_true", help="for the demo: a menu with faults")
    args = parser.parse_args()

    if sys.platform == "win32":
        try:                              # sharp text on screens with 125% or 150% scaling
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    root = tk.Tk()
    app = App(root, args.host, args.port, args.name, args.quiet_hb, args.debug_faults)
    if args.host and args.name:
        app.screen.submit()
    root.mainloop()
    return 0


if __name__ == "__main__":
    exit_code = main()
    gc.collect()             # the window must be freed by the thread that made it
    close_console()
    sys.exit(exit_code)
