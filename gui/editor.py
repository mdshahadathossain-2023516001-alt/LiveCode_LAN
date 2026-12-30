"""One open file: line numbers, text, and the cursors of the other users.

Every change to the text goes through _on_edit(), whether it comes from a key,
the clipboard or an input method. It gives the change to the network core first
and shows it only if the core accepted it, so the window and the core can't
drift apart. Changes made by others come in through pull().

Positions: the core counts characters from the start of the file, Tk uses
"line.column" and, on Windows, counts an emoji as two columns.
"""

import time
import tkinter as tk
from tkinter import font, ttk

from client.client_net import CollabClient
from common import ot
from gui import highlight
from gui.undo import UndoHistory

BACKGROUND = "#ffffff"
GUTTER = "#f4f5f7"
GUTTER_TEXT = "#8a919c"
CURRENT_LINE = "#f3f7fd"
READ_ONLY = "#e3e6ea"        # background for viewers
CURSOR_DELAY = 100           # ms between two cursor messages
FLASH_SECONDS = 0.8          # how long text from someone else is highlighted
FADE_SECONDS = 0.4           # and how long it then takes to disappear
NAME_SECONDS = 3             # how long a name stays next to a cursor that moved
HIGHLIGHT_LIMIT = 100_000    # in longer files, colour from the first visible line on


def code_font(root):
    families = set(font.families(root))
    for family in ("Cascadia Mono", "Consolas", "DejaVu Sans Mono", "Menlo"):
        if family in families:
            return font.Font(root=root, family=family, size=11)
    return font.nametofont("TkFixedFont", root=root)


class Editor(ttk.Frame):
    def __init__(self, parent, client: CollabClient, file, color_of, on_refused, code):
        super().__init__(parent)
        self.client = client
        self.file = file
        self.content = ""                 # what the widget shows
        self._color_of = color_of         # user name -> color
        self._on_refused = on_refused     # called when a viewer tries to type
        self._undo = UndoHistory()
        self._same_step = False           # more edits of the same key press are one undo step
        self._half_emoji = ""
        self._cursors = {}                # user -> (mark, line widget, name widget, time it moved)
        self._flash_count = 0
        self._flashes = []                # (tag, color, time) of highlighted new text
        self._timers = {}                 # method name -> id of a waiting after() call
        self._sent_cursor = None
        self._drawn_rows = None           # what the line numbers show now

        self._gutter = tk.Canvas(self, width=44, background=GUTTER, highlightthickness=0)
        self.text = tk.Text(
            self, wrap="none", undo=False, font=code, background=BACKGROUND, foreground="#1f2328",
            insertbackground="#1f2328", insertwidth=2, selectbackground="#b6d4fb",
            selectforeground="#1f2328", inactiveselectbackground="#d9e6f7", borderwidth=0,
            highlightthickness=0, padx=8, pady=6, tabs=(code.measure("    "),))
        vertical = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        horizontal = ttk.Scrollbar(self, orient="horizontal", command=self.text.xview)
        self._read_only_label = tk.Label(self, text="Read only", background="#5f6670",
                                         foreground="white", pady=2)
        self._gutter.grid(row=1, column=0, sticky="ns")
        self.text.grid(row=1, column=1, sticky="nsew")
        vertical.grid(row=1, column=2, sticky="ns")
        horizontal.grid(row=2, column=1, sticky="ew")
        self.rowconfigure(1, weight=1)
        self.columnconfigure(1, weight=1)

        def scrolled(bar, first, last):
            bar.set(first, last)
            self._later("_redraw", 0)
            self._later("_highlight", 60)
        self.text.configure(yscrollcommand=lambda a, b: scrolled(vertical, a, b),
                            xscrollcommand=lambda a, b: scrolled(horizontal, a, b))

        self._digits = code.measure("0")
        self._code = str(code)
        self._name_font = font.Font(root=self, family=font.nametofont("TkDefaultFont").actual("family"),
                                    size=8)
        self.text.tag_configure("current_line", background=CURRENT_LINE)
        for kind, color in highlight.COLORS.items():
            self.text.tag_configure(kind, foreground=color)
        self.text.tag_raise("sel")

        self._emoji_columns = self._measure_emoji()
        self._intercept_edits()
        self.text.bind("<<CursorMoved>>", self._on_cursor_moved)
        self.text.bind("<Configure>", lambda event: self._later("_redraw", 0))
        self.text.bind("<Return>", self._on_return)
        self.text.bind("<Tab>", self._on_tab)
        self.text.bind("<<Undo>>", lambda event: self.undo())
        self.text.bind("<<Redo>>", lambda event: self.redo())
        self.bind("<Destroy>", self._on_destroy)

        self._replace_all(client.attach_view(file))
        self.show_role()

    def show_role(self):
        """Viewers get a grey page with a label. (_user_edit() refuses their edits.)"""
        read_only = self.client.role == "VIEWER"
        self.text.configure(background=READ_ONLY if read_only else BACKGROUND)
        self.text.tag_configure("current_line", background=READ_ONLY if read_only else CURRENT_LINE)
        if read_only:
            self._read_only_label.grid(row=0, column=0, columnspan=3, sticky="ew")
        else:
            self._read_only_label.grid_remove()

    # ---- changes made by the user ----

    def _intercept_edits(self):
        """Put our own command in front of the Tk widget's. It passes everything
        on, except for commands that change the text: those go to _on_edit()."""
        path = str(self.text)
        self._widget = path + "_original"
        self.tk.call("rename", path, self._widget)
        on_edit = self.register(self._on_edit)
        self.tk.eval(f"""
            proc {{{path}}} {{args}} {{
                switch -- [lindex $args 0] {{
                    insert - delete - replace {{ return [{on_edit} {{*}}$args] }}
                }}
                set result [{{{self._widget}}} {{*}}$args]
                if {{[lrange $args 0 2] eq "mark set insert"}} {{
                    event generate {{{path}}} <<CursorMoved>> -when tail
                }}
                return $result
            }}
        """)

    def _on_edit(self, command, *args):
        """insert INDEX TEXT | delete FROM ?TO? | replace FROM TO TEXT"""
        args = [str(arg) for arg in args]
        try:
            if command == "insert":
                self._user_insert(self._position(args[0]), "".join(args[1::2]))
                return ""
            start = self._position(args[0])
            if command == "delete" and len(args) == 1:
                end = max(start + 1, self._position(args[0] + " + 1 chars"))
            else:
                end = self._position(args[1])
            self._user_edit(ot.Delete(start, min(end, len(self.content)) - start, self.client.name))
            if command == "replace":
                self._user_insert(start, "".join(args[2::2]))
        except tk.TclError:
            pass                          # for example "delete sel.first" without a selection
        return ""

    def _user_insert(self, pos, text):
        text = self._half_emoji + text.replace("\r\n", "\n").replace("\r", "\n")
        self._half_emoji = ""
        if text and "\ud800" <= text[-1] <= "\udbff":
            # Windows can deliver an emoji as two key presses. Wait for the second half.
            text, self._half_emoji = text[:-1], text[-1]
        text = text.encode("utf-16", "surrogatepass").decode("utf-16", "ignore")  # join the halves
        if text:
            self._user_edit(ot.Insert(pos, text, self.client.name))

    def _user_edit(self, op, from_history=False):
        """Core first, then the window. Returns False if the edit was refused."""
        if isinstance(op, ot.Delete) and op.length < 1:
            return False
        try:
            if isinstance(op, ot.Insert):
                self.client.insert(self.file, op.pos, op.text)
            else:
                self.client.delete(self.file, op.pos, op.length)
        except PermissionError:
            self._on_refused()
            return False
        except ValueError:                # reloaded or gone in this very moment
            self.bell()
            self._later("pull", 0)
            return False
        if not from_history:
            self._undo.record(op, self.content, self._same_step)
            self._same_step = True
            self._later("_end_step", 0)
        self._show(op)
        return True

    def _end_step(self):
        self._same_step = False

    def undo(self):
        return self._apply_history(self._undo.undo(self.content))

    def redo(self):
        return self._apply_history(self._undo.redo(self.content))

    def _apply_history(self, ops):
        for op in ops:
            if not self._user_edit(op, from_history=True):
                self._undo.clear()        # it no longer fits the text
                break
            end = op.pos + len(op.text) if isinstance(op, ot.Insert) else op.pos
            self.text.mark_set("insert", self._index(end))
        self.text.see("insert")
        return "break"

    def _on_return(self, event):
        """New lines start with the indentation of the current one."""
        line = self.text.get("insert linestart", "insert")
        indent = line[:len(line) - len(line.lstrip(" \t"))]
        if self.file.endswith(".py") and line.rstrip().endswith(":"):
            indent += "    "
        self._replace_selection("\n" + indent)
        return "break"

    def _on_tab(self, event):
        column = len(self.text.get("insert linestart", "insert"))
        self._replace_selection(" " * (4 - column % 4))
        return "break"

    def _replace_selection(self, text):
        if self.text.tag_ranges("sel"):
            self.text.delete("sel.first", "sel.last")
        self.text.insert("insert", text)
        self.text.see("insert")

    # ---- changes made by others ----

    def pull(self):
        """Show what has arrived from the network."""
        try:
            text, ops = self.client.take_unseen(self.file)
        except ValueError:
            return                        # the file is gone, keep showing the last text
        if text is not None:
            self._replace_all(text)
            return
        # Text that others insert exactly at our cursor goes behind it. Otherwise
        # two people typing at the same spot would mix their letters.
        self.text.mark_gravity("insert", "left")
        for op in ops:
            self._undo.remote(op)
            self._show(op)
            end = op.pos + len(op.text) if isinstance(op, ot.Insert) else op.pos
            if isinstance(op, ot.Insert) and op.user != self.client.name:
                self._flash(op.pos, end, self._color_of(op.user))
            self.show_cursor(op.user, end)
        self.text.mark_gravity("insert", "right")

    def _flash(self, start, end, color):
        """Highlight text that someone else has just inserted, in their color."""
        tag = f"flash{self._flash_count}"
        self._flash_count += 1
        self.text.tag_add(tag, self._index(start), self._index(end))
        self.text.tag_configure(tag, background=self._tint(color, 0.35))
        self.text.tag_raise("sel")
        self._flashes.append((tag, color, time.monotonic()))
        self._later("_fade", 50)

    def _fade(self):
        """Runs every 50 ms as long as something is highlighted."""
        still_shown = []
        for tag, color, started in self._flashes:
            age = time.monotonic() - started - FLASH_SECONDS
            if age >= FADE_SECONDS:
                self.text.tag_delete(tag)
                continue
            if age > 0:
                self.text.tag_configure(tag, background=self._tint(color, 0.35 * (1 - age / FADE_SECONDS)))
            still_shown.append((tag, color, started))
        self._flashes = still_shown
        if still_shown:
            self._later("_fade", 50)

    def _tint(self, color, share):
        """Mix `share` of a color into the background of the page."""
        pairs = zip(self.winfo_rgb(color), self.winfo_rgb(self.text.cget("background")))
        return "#" + "".join(f"{int(a * share + b * (1 - share)) >> 8:02x}" for a, b in pairs)

    def _replace_all(self, text):
        line = self.text.index("insert")
        self.tk.call(self._widget, "delete", "1.0", "end")
        self.tk.call(self._widget, "insert", "1.0", text)
        self.text.mark_set("insert", line)
        self.content = text
        self._undo.clear()
        self._changed()

    # ---- the widget ----

    def _show(self, op):
        """Apply an op to the widget."""
        start = self._index(op.pos)
        if isinstance(op, ot.Insert):
            self.tk.call(self._widget, "insert", start, op.text)
        else:
            self.tk.call(self._widget, "delete", start, self._index(op.end))
        self.content = ot.apply(self.content, op)
        self._changed()

    def _changed(self):
        self._later("_redraw", 0)
        self._later("_highlight", 60)
        self._later("_send_cursor", CURSOR_DELAY)

    def _measure_emoji(self):
        """2 where Tk stores an emoji as two halves (Windows), otherwise 1."""
        self.text.insert("1.0", "\U0001f600")
        columns = int(self.text.index("end - 1 chars").split(".")[1])
        self.text.delete("1.0", "end")
        return max(columns, 1)

    def _position(self, index):
        """Tk index -> character position."""
        return min(len(self.text.get("1.0", index)), len(self.content))

    def _index(self, pos):
        """Character position -> Tk index."""
        line_start = self.content.rfind("\n", 0, pos) + 1
        column = pos - line_start
        if self._emoji_columns == 2:
            column += sum(char > "\uffff" for char in self.content[line_start:pos])
        return f"{self.content.count(chr(10), 0, pos) + 1}.{column}"

    def line_and_column(self):
        line, _ = self.text.index("insert").split(".")
        return int(line), len(self.text.get("insert linestart", "insert")) + 1

    def _later(self, method, delay):
        """Run a method soon. Several calls before that count as one."""
        if method not in self._timers:
            def run():
                del self._timers[method]
                getattr(self, method)()
            self._timers[method] = self.after(delay, run) if delay else self.after_idle(run)

    def _on_destroy(self, event):
        if event.widget is self:
            for timer in self._timers.values():
                self.after_cancel(timer)
            self._timers.clear()
            self._name_font = None        # see MainScreen._on_destroy

    # ---- cursors ----

    def _on_cursor_moved(self, event):
        self._later("_redraw", 0)
        self._later("_send_cursor", CURSOR_DELAY)

    def _send_cursor(self):
        try:
            settled = self.client.is_settled(self.file)
        except ValueError:
            return
        if not self.client.connected:
            return
        if not settled:                   # others don't have our last edits yet
            self._later("_send_cursor", CURSOR_DELAY)
            return
        pos = self._position("insert")
        if pos != self._sent_cursor:
            self._sent_cursor = pos
            self.client.move_cursor(self.file, pos)

    def show_cursor(self, user, pos):
        """Someone else's cursor is here now."""
        if user == self.client.name:
            return
        if user not in self._cursors:
            color = self._color_of(user)
            line = tk.Frame(self.text, background=color, width=2)
            name = tk.Label(self.text, text=user, background=color, foreground="white",
                            font=self._name_font, padx=3, pady=0, borderwidth=0)
            self._cursors[user] = [f"cursor{len(self._cursors)}-{user}", line, name, 0]
        cursor = self._cursors[user]
        self.text.mark_set(cursor[0], self._index(min(pos, len(self.content))))
        cursor[3] = time.monotonic()
        self._later("_redraw", 0)
        self._later("_hide_names", NAME_SECONDS * 1000 + 50)

    def keep_cursors_of(self, users):
        """Remove the cursors of users who have left."""
        for user in set(self._cursors) - set(users):
            mark, line, name, _ = self._cursors.pop(user)
            self.text.mark_unset(mark)
            line.destroy()
            name.destroy()

    def _hide_names(self):
        self._redraw()
        if any(time.monotonic() - moved < NAME_SECONDS for *_, moved in self._cursors.values()):
            self._later("_hide_names", 500)

    # ---- drawing ----

    def _redraw(self):
        """Line numbers, current line and the other users' cursors."""
        self.text.tag_remove("current_line", "1.0", "end")
        self.text.tag_add("current_line", "insert linestart", "insert lineend + 1 chars")

        lines = self.content.count("\n") + 1
        width = self._digits * max(3, len(str(lines))) + 18
        if int(self._gutter.cget("width")) != width:
            self._gutter.configure(width=width)
        rows = []                         # (line number, y) of the visible lines
        number = int(self.text.index("@0,0").split(".")[0])
        while number <= lines and (box := self.text.dlineinfo(f"{number}.0")):
            rows.append((number, box[1]))
            number += 1
        if (width, rows) != self._drawn_rows:
            self._drawn_rows = (width, rows)
            self._gutter.delete("all")
            for number, y in rows:
                self._gutter.create_text(width - 9, y, text=number, anchor="ne", font=self._code,
                                         fill=GUTTER_TEXT)

        for mark, line, name, moved in self._cursors.values():
            box = self.text.bbox(mark)
            if box is None:               # scrolled out of sight
                line.place_forget()
                name.place_forget()
                continue
            x, y, _, height = box
            # "outside": bbox() includes the text margins already
            line.place(x=x - 1, y=y, width=2, height=height, bordermode="outside")
            if time.monotonic() - moved < NAME_SECONDS:
                above = y - name.winfo_reqheight()
                name.place(x=x - 1, y=above if above >= 0 else y + height, bordermode="outside")
                name.lift()
            else:
                name.place_forget()

    def _highlight(self):
        """Colour the visible lines."""
        if not self.file.endswith(".py"):
            return
        first = self._position("@0,0 linestart")
        last = self._position(f"@0,{self.text.winfo_height()} lineend")
        # A long string can start above the first visible line, so begin at the top.
        start = 0 if last <= HIGHLIGHT_LIMIT else first
        for kind in highlight.COLORS:
            self.text.tag_remove(kind, self._index(first), self._index(last))
        for kind, begin, end in highlight.tokens(self.content[start:last]):
            if start + end > first:
                self.text.tag_add(kind, self._index(max(start + begin, first)), self._index(start + end))
